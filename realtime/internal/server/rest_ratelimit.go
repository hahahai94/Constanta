package server

import (
	"context"
	"errors"
	"log"
	"strings"
	"sync"
	"time"

	"github.com/redis/go-redis/v9"
)

type rateWindow struct {
	count   int
	expires time.Time
}

// rateLimiter — счётчик фиксированного окна, повторяющий семантику
// users.ratelimit.hit (cache.add + cache.incr + TTL). При наличии
// RateLimitRedisURL счётчики живут в Redis в формате django-redis
// (pickle protocol 5), поэтому лимиты общие для всех инстансов Go и Django.
type rateLimiter struct {
	mu        sync.Mutex
	windows   map[string]rateWindow
	lastSweep time.Time
	redis     *redis.Client
	prefix    string
}

func newRateLimiter() *rateLimiter {
	return &rateLimiter{windows: map[string]rateWindow{}}
}

func newRateLimiterWithConfig(cfg Config, logger *log.Logger) *rateLimiter {
	limiter := newRateLimiter()
	raw := strings.TrimSpace(cfg.RateLimitRedisURL)
	if raw == "" {
		return limiter
	}
	opts, err := redis.ParseURL(raw)
	if err != nil {
		if logger != nil {
			logger.Printf("rest: rate limit redis disabled (bad url): %v", err)
		}
		return limiter
	}
	limiter.redis = redis.NewClient(opts)
	limiter.prefix = cfg.RateLimitKeyPrefix
	if limiter.prefix == "" {
		limiter.prefix = ":1:ratelimit:"
	}
	return limiter
}

func (l *rateLimiter) current(key string, now time.Time) int {
	if l.redis != nil {
		ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
		defer cancel()
		raw, err := l.redis.Get(ctx, l.prefix+key).Bytes()
		if err != nil {
			if !errors.Is(err, redis.Nil) {
				return 0
			}
			return 0
		}
		value, ok := decodeDjangoPickleInt(raw)
		if !ok || value < 0 {
			return 0
		}
		return int(value)
	}
	if now.IsZero() {
		now = time.Now().UTC()
	}
	l.mu.Lock()
	defer l.mu.Unlock()
	w, ok := l.windows[key]
	if !ok || !now.Before(w.expires) {
		return 0
	}
	return w.count
}

func (l *rateLimiter) peek(key string, limit int, now time.Time) bool {
	if limit <= 0 {
		return true
	}
	return l.current(key, now) < limit
}

func (l *rateLimiter) clear(key string) {
	if l.redis != nil {
		ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
		defer cancel()
		_ = l.redis.Del(ctx, l.prefix+key).Err()
		return
	}
	l.mu.Lock()
	delete(l.windows, key)
	l.mu.Unlock()
}

func (l *rateLimiter) allow(key string, limit int, period time.Duration, now time.Time) bool {
	if limit <= 0 {
		return true
	}
	if l.redis != nil {
		return l.redisAllow(key, limit, period)
	}
	if now.IsZero() {
		now = time.Now().UTC()
	}
	l.mu.Lock()
	defer l.mu.Unlock()
	if l.lastSweep.IsZero() || now.Sub(l.lastSweep) >= time.Minute {
		for k, w := range l.windows {
			if !now.Before(w.expires) {
				delete(l.windows, k)
			}
		}
		l.lastSweep = now
	}
	w, ok := l.windows[key]
	if !ok || !now.Before(w.expires) {
		l.windows[key] = rateWindow{count: 1, expires: now.Add(period)}
		return true
	}
	w.count++
	l.windows[key] = w
	return w.count <= limit
}

func (l *rateLimiter) redisAllow(key string, limit int, period time.Duration) bool {
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	rkey := l.prefix + key
	newCount := int64(0)
	for attempt := 0; attempt < 10; attempt++ {
		err := l.redis.Watch(ctx, func(tx *redis.Tx) error {
			raw, err := tx.Get(ctx, rkey).Bytes()
			if errors.Is(err, redis.Nil) {
				ok, setErr := tx.SetNX(ctx, rkey, encodeDjangoPickleInt(1), period).Result()
				if setErr != nil {
					return setErr
				}
				if !ok {
					return redis.TxFailedErr
				}
				newCount = 1
				return nil
			}
			if err != nil {
				return err
			}
			count, ok := decodeDjangoPickleInt(raw)
			if !ok {
				return errors.New("rate limiter: unexpected django cache value")
			}
			ttl, err := tx.PTTL(ctx, rkey).Result()
			if err != nil {
				return err
			}
			if ttl <= 0 {
				ttl = period
			}
			count++
			newCount = count
			_, pipeErr := tx.TxPipelined(ctx, func(pipe redis.Pipeliner) error {
				pipe.Set(ctx, rkey, encodeDjangoPickleInt(count), ttl)
				return nil
			})
			return pipeErr
		})
		if err == nil {
			return newCount <= int64(limit)
		}
		if errors.Is(err, redis.TxFailedErr) {
			continue
		}
		// При недоступности общего Redis не блокируем трафик: локальный
		// резерв не даёт молча делить окно между инстансами, но сохраняет
		// доступность сервиса.
		return true
	}
	return true
}

// restRateLimitRule возвращает ключ и параметры лимита, совпадающие с
// api_endpoint(view, limit=..., period=..., rate_key=...) в Django.
func restRateLimitRule(route nativeRoute, base string) (string, int, time.Duration, bool) {
	openAPI := base == "/openapi/v1"
	switch route {
	case routeMe:
		if openAPI {
			return "openapi_me", 120, time.Minute, true
		}
		return "me", 120, time.Minute, true
	case routeUsers:
		if openAPI {
			return "openapi_users", 60, time.Minute, true
		}
		return "users", 60, time.Minute, true
	case routeConversations:
		if openAPI {
			return "openapi_conversations", 120, time.Minute, true
		}
		return "conversations", 120, time.Minute, true
	case routeMessagesCreate:
		if openAPI {
			return "openapi_messages_create", 60, time.Minute, true
		}
		return "api_send_message", 60, time.Minute, true
	case routeMessagesSync:
		if openAPI {
			return "openapi_messages_sync", 300, time.Minute, true
		}
		return "messages_sync", 300, time.Minute, true
	case routeMessagesHistory:
		if openAPI {
			return "openapi_messages_history", 120, time.Minute, true
		}
		return "messages_history", 120, time.Minute, true
	case routeMessageDelete:
		if openAPI {
			return "openapi_message_detail", 60, time.Minute, true
		}
		return "api_delete_message", 60, time.Minute, true
	case routeNotificationsPoll:
		if openAPI {
			return "openapi_notifications_poll", 120, time.Minute, true
		}
		return "api_notifications_poll", 120, time.Minute, true
	case routeNotificationsReadAll:
		if openAPI {
			return "openapi_notifications_read_all", 30, time.Minute, true
		}
		return "api_notifications_read_all", 30, time.Minute, true
	case routeAuthLogout:
		return "api_logout", 60, time.Minute, true
	case routeDevices:
		return "api_devices", 60, time.Minute, true
	case routeDeviceDelete:
		return "api_devices", 30, time.Minute, true
	case routeBots, routeBotDetail:
		return "api_bots", 60, time.Minute, true
	case routeBotRotateKey:
		return "api_bot_rotate_key", 10, time.Minute, true
	case routeAttachments:
		if openAPI {
			return "openapi_attachment_detail", 120, time.Minute, true
		}
		return "attachment_detail", 120, time.Minute, true
	case routeGroups:
		return "api_groups_list", 60, time.Minute, true
	case routeGroupDetail:
		return "api_group_detail", 60, time.Minute, true
	case routeGroupAvatar:
		return "api_group_avatar", 10, time.Minute, true
	case routeGroupMembers:
		return "api_group_members", 120, time.Minute, true
	case routeGroupMembersAdd, routeGroupMemberDetail:
		return "api_group_members_manage", 30, time.Minute, true
	case routeChannels:
		return "api_channels_list", 60, time.Minute, true
	case routeChannelDetail:
		return "api_channel_detail", 60, time.Minute, true
	case routeChannelAvatar:
		return "api_channel_avatar", 10, time.Minute, true
	case routeChannelJoin, routeChannelJoinByInvite:
		return "api_channel_join", 30, time.Minute, true
	case routeChannelLeave:
		return "api_channel_leave", 30, time.Minute, true
	case routeChannelInviteRegenerate:
		return "api_channel_invite", 10, time.Minute, true
	case routeChannelMembers:
		return "api_channel_members", 120, time.Minute, true
	case routeChannelPosts:
		if openAPI {
			return "openapi_channel_posts_create", 30, time.Minute, true
		}
		return "api_channel_post", 30, time.Minute, true
	default:
		return "", 0, 0, false
	}
}

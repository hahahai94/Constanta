package server

import (
	"sync"
	"time"
)

type rateWindow struct {
	count   int
	expires time.Time
}

// rateLimiter — локальный счётчик фиксированного окна, повторяющий
// семантику users.ratelimit.hit (cache.add + cache.incr + TTL).
type rateLimiter struct {
	mu        sync.Mutex
	windows   map[string]rateWindow
	lastSweep time.Time
}

func newRateLimiter() *rateLimiter {
	return &rateLimiter{windows: map[string]rateWindow{}}
}

func (l *rateLimiter) allow(key string, limit int, period time.Duration, now time.Time) bool {
	if limit <= 0 {
		return true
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
	default:
		return "", 0, 0, false
	}
}

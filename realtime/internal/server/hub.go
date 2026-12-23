package server

import (
	"context"
	"encoding/json"
	"log"
	"strconv"
	"sync"
	"time"

	"github.com/redis/go-redis/v9"
)

const EventsChannel = "constanta:events"

// Hub хранит активные соединения /ws/v1/ и доставляет им события из Redis
// pub/sub (constanta:events), проверяя подписки и права.
type Hub struct {
	cfg   Config
	store *Store
	auth  *Authenticator
	redis *redis.Client
	log   *log.Logger

	mu      sync.RWMutex
	conns   map[*Conn]struct{}
	byUser  map[string]map[*Conn]struct{}
	byToken map[string]map[*Conn]struct{}
	byConv  map[string]map[*Conn]struct{}
}

func NewHub(cfg Config, store *Store, auth *Authenticator, logger *log.Logger) *Hub {
	hub := &Hub{
		cfg:     cfg,
		store:   store,
		auth:    auth,
		log:     logger,
		conns:   map[*Conn]struct{}{},
		byUser:  map[string]map[*Conn]struct{}{},
		byToken: map[string]map[*Conn]struct{}{},
		byConv:  map[string]map[*Conn]struct{}{},
	}
	if cfg.RedisURL != "" {
		var opts *redis.Options
		if parsed, err := redis.ParseURL(cfg.RedisURL); err == nil {
			opts = parsed
		} else {
			opts = &redis.Options{Addr: cfg.RedisURL}
		}
		opts.DialTimeout = 2 * time.Second
		opts.ReadTimeout = 0
		opts.WriteTimeout = 2 * time.Second
		opts.PoolSize = 8
		hub.redis = redis.NewClient(opts)
	}
	return hub
}

func (h *Hub) Redis() *redis.Client { return h.redis }

func (h *Hub) Close() {
	if h.redis != nil {
		_ = h.redis.Close()
	}
}

func addToIndex(index map[string]map[*Conn]struct{}, key string, conn *Conn) {
	set := index[key]
	if set == nil {
		set = map[*Conn]struct{}{}
		index[key] = set
	}
	set[conn] = struct{}{}
}

func removeFromIndex(index map[string]map[*Conn]struct{}, key string, conn *Conn) {
	set := index[key]
	if set == nil {
		return
	}
	delete(set, conn)
	if len(set) == 0 {
		delete(index, key)
	}
}

func (h *Hub) register(conn *Conn) {
	h.mu.Lock()
	defer h.mu.Unlock()
	h.conns[conn] = struct{}{}
	addToIndex(h.byUser, int64Key(conn.ident.UserID), conn)
	if conn.ident.TokenHash != "" {
		addToIndex(h.byToken, conn.ident.TokenHash, conn)
	}
}

func (h *Hub) unregister(conn *Conn) {
	// Снимок подписок берём до h.mu: порядок блокировок всегда
	// conn.subMu -> h.mu.
	keys := conn.subscriptionKeys()
	h.mu.Lock()
	defer h.mu.Unlock()
	delete(h.conns, conn)
	removeFromIndex(h.byUser, int64Key(conn.ident.UserID), conn)
	if conn.ident.TokenHash != "" {
		removeFromIndex(h.byToken, conn.ident.TokenHash, conn)
	}
	for _, key := range keys {
		removeFromIndex(h.byConv, key, conn)
	}
}

func int64Key(id int64) string {
	return strconv.FormatInt(id, 10)
}

func (h *Hub) indexAddConv(key string, conn *Conn) {
	h.mu.Lock()
	addToIndex(h.byConv, key, conn)
	h.mu.Unlock()
}

func (h *Hub) indexRemoveConv(key string, conn *Conn) {
	h.mu.Lock()
	removeFromIndex(h.byConv, key, conn)
	h.mu.Unlock()
}

func (h *Hub) snapshotByUser(userID int64) []*Conn {
	h.mu.RLock()
	defer h.mu.RUnlock()
	set := h.byUser[int64Key(userID)]
	out := make([]*Conn, 0, len(set))
	for conn := range set {
		out = append(out, conn)
	}
	return out
}

func (h *Hub) snapshotByToken(tokenHash string) []*Conn {
	h.mu.RLock()
	defer h.mu.RUnlock()
	set := h.byToken[tokenHash]
	out := make([]*Conn, 0, len(set))
	for conn := range set {
		out = append(out, conn)
	}
	return out
}

func (h *Hub) snapshotByConversation(key string) []*Conn {
	h.mu.RLock()
	defer h.mu.RUnlock()
	set := h.byConv[key]
	out := make([]*Conn, 0, len(set))
	for conn := range set {
		out = append(out, conn)
	}
	return out
}

func (h *Hub) snapshotAll() []*Conn {
	h.mu.RLock()
	defer h.mu.RUnlock()
	out := make([]*Conn, 0, len(h.conns))
	for conn := range h.conns {
		out = append(out, conn)
	}
	return out
}

// CloseAll закрывает все соединения (например, при остановке сервера).
func (h *Hub) CloseAll(code int, reason string) {
	for _, conn := range h.snapshotAll() {
		conn.closeWith(code, reason)
	}
}

// RunRedisSubscriber слушает constanta:events и раздаёт записи соединениям.
func (h *Hub) RunRedisSubscriber(ctx context.Context) {
	if h.redis == nil {
		return
	}
	for {
		if ctx.Err() != nil {
			return
		}
		pubsub := h.redis.Subscribe(ctx, EventsChannel)
		if _, err := pubsub.Receive(ctx); err != nil {
			if ctx.Err() == nil {
				h.log.Printf("redis subscribe error: %v", err)
			}
			_ = pubsub.Close()
			select {
			case <-ctx.Done():
				return
			case <-time.After(time.Second):
			}
			continue
		}
		ch := pubsub.Channel()
		for msg := range ch {
			var record Record
			if err := json.Unmarshal([]byte(msg.Payload), &record); err != nil {
				h.log.Printf("invalid redis event payload: %v", err)
				continue
			}
			h.dispatchRecord(&record)
		}
		_ = pubsub.Close()
		select {
		case <-ctx.Done():
			return
		case <-time.After(time.Second):
		}
	}
}

// publishEvent публикует запись в Redis; при недоступности Redis доставляет
// её локально, чтобы сокеты продолжали работать в single-instance режиме.
func (h *Hub) publishEvent(record *Record) {
	payload, err := json.Marshal(record)
	if err != nil {
		h.log.Printf("marshal event record: %v", err)
		return
	}
	if h.redis != nil {
		ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
		err = h.redis.Publish(ctx, EventsChannel, payload).Err()
		cancel()
		if err == nil {
			return
		}
		h.log.Printf("redis publish failed, delivering locally: %v", err)
	}
	h.dispatchRecord(record)
}

func (h *Hub) dispatchRecord(record *Record) {
	if record == nil {
		return
	}
	if record.Control != nil {
		h.handleControl(*record.Control)
		return
	}
	if len(record.Event) == 0 {
		return
	}
	meta, err := parseEventMeta(record.Event)
	if err != nil {
		h.log.Printf("invalid event envelope: %v", err)
		return
	}
	switch record.Audience {
	case "conversation":
		h.dispatchConversation(record, meta)
	case "user":
		h.dispatchUser(record, meta)
	default:
		h.log.Printf("unknown audience %q for event %s", record.Audience, meta.Type)
	}
}

func excludedSet(record *Record) map[int64]struct{} {
	if len(record.ExcludeUserIDs) == 0 && record.ExcludeUserID == 0 {
		return nil
	}
	set := make(map[int64]struct{}, len(record.ExcludeUserIDs)+1)
	for _, id := range record.ExcludeUserIDs {
		set[id] = struct{}{}
	}
	if record.ExcludeUserID != 0 {
		set[record.ExcludeUserID] = struct{}{}
	}
	return set
}

func (h *Hub) dispatchConversation(record *Record, meta eventMeta) {
	key := meta.Data.ConversationKey
	if key == "" || meta.Type == "typing" && key == "" {
		return
	}
	excluded := excludedSet(record)
	for _, conn := range h.snapshotByConversation(key) {
		if conn.isClosed() {
			continue
		}
		if excluded != nil {
			if _, skip := excluded[conn.ident.UserID]; skip {
				continue
			}
		}
		if !conn.hasSubscription(key) {
			continue
		}
		if meta.Type == "typing" {
			// Членство могло измениться после подписки: проверяем доступ
			// к чату на момент события.
			conv, derr := parseConversationKey(key)
			if derr != nil {
				continue
			}
			ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
			_, _, aerr := h.store.CheckConversationAccess(ctx, conn.ident.UserID, conv.CanonicalKey)
			cancel()
			if aerr != nil {
				continue
			}
		}
		if meta.Type == "message.created" {
			conn.markConversationRead(key)
		}
		conn.trySendEvent(record.Event)
	}
}

func (h *Hub) dispatchUser(record *Record, meta eventMeta) {
	target := record.TargetUserID
	if target <= 0 {
		return
	}
	deliverAll := meta.Type == "notification.created" ||
		meta.Type == "notification.updated" ||
		meta.Type == "read"
	key := meta.Data.ConversationKey
	for _, conn := range h.snapshotByUser(target) {
		if conn.isClosed() {
			continue
		}
		if !deliverAll {
			if key == "" || !conn.hasSubscription(key) {
				continue
			}
		}
		if meta.Type == "message.created" && key != "" {
			conn.markConversationRead(key)
		}
		conn.trySendEvent(record.Event)
	}
}

func (h *Hub) handleControl(control Control) {
	if control.Action != "disconnect" {
		return
	}
	code := control.Code
	if code == 0 {
		code = 4401
	}
	var targets []*Conn
	if control.TokenHash != "" {
		targets = h.snapshotByToken(control.TokenHash)
	} else if control.UserID != 0 {
		targets = h.snapshotByUser(control.UserID)
	}
	for _, conn := range targets {
		conn.closeWith(code, control.Reason)
	}
}

// fetchLog возвращает журнал resume (новые записи первыми).
func (h *Hub) fetchLog(ctx context.Context, userID int64, conversationKey string) ([]logEntry, error) {
	if h.redis == nil {
		return nil, redisUnavailableError{}
	}
	rows, err := h.redis.LRange(ctx, logKey(userID, conversationKey), 0, -1).Result()
	if err != nil {
		return nil, err
	}
	entries := make([]logEntry, 0, len(rows))
	for _, row := range rows {
		var entry logEntry
		if err := json.Unmarshal([]byte(row), &entry); err != nil {
			continue
		}
		if len(entry.Event) == 0 {
			continue
		}
		if meta, err := parseEventMeta(entry.Event); err == nil {
			entry.meta = meta
		}
		entries = append(entries, entry)
	}
	return entries, nil
}

type redisUnavailableError struct{}

func (redisUnavailableError) Error() string { return "redis недоступен" }

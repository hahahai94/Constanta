package server

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"net"
	"strings"
	"sync"
	"sync/atomic"
	"time"
	"unicode/utf8"

	"github.com/google/uuid"
	"github.com/gorilla/websocket"
)

const (
	outText = iota
	outClose
)

type outbound struct {
	kind    int
	payload []byte
	code    int
	reason  string
}

// Conn — одно WebSocket-соединение /ws/v1/.
type Conn struct {
	id     string
	ws     *websocket.Conn
	hub    *Hub
	store  *Store
	cfg    Config
	logger *log.Logger
	ident  *AuthIdentity

	send      chan outbound
	done      chan struct{}
	writeDone chan struct{}

	closeOnce   sync.Once
	closed      atomic.Bool
	closeQueued atomic.Bool

	subMu      sync.Mutex
	subs       map[string]struct{}
	lastTyping time.Time
	typingMu   sync.Mutex

	readMu    sync.Mutex
	readMarks map[string]time.Time

	rateMu    sync.Mutex
	rateTimes []time.Time
}

func newConn(id string, ws *websocket.Conn, hub *Hub, ident *AuthIdentity, logger *log.Logger) *Conn {
	return &Conn{
		id:        id,
		ws:        ws,
		hub:       hub,
		store:     hub.store,
		cfg:       hub.cfg,
		logger:    logger,
		ident:     ident,
		send:      make(chan outbound, hub.cfg.SendQueueSize),
		done:      make(chan struct{}),
		writeDone: make(chan struct{}),
		subs:      map[string]struct{}{},
		readMarks: map[string]time.Time{},
	}
}

func (c *Conn) isClosed() bool { return c.closed.Load() }

func (c *Conn) hasSubscription(key string) bool {
	c.subMu.Lock()
	defer c.subMu.Unlock()
	_, ok := c.subs[key]
	return ok
}

func (c *Conn) subscriptionKeys() []string {
	c.subMu.Lock()
	defer c.subMu.Unlock()
	keys := make([]string, 0, len(c.subs))
	for key := range c.subs {
		keys = append(keys, key)
	}
	return keys
}

func (c *Conn) trySendEvent(payload []byte) {
	if c.isClosed() {
		return
	}
	select {
	case c.send <- outbound{kind: outText, payload: payload}:
	default:
		c.closeWith(4429, "slow_consumer")
	}
}

func (c *Conn) sendEnvelope(envelope Envelope) {
	payload, err := json.Marshal(envelope)
	if err != nil {
		c.logger.Printf("marshal envelope %s: %v", envelope.Type, err)
		return
	}
	c.trySendEvent(payload)
}

func (c *Conn) sendError(requestID, code, message string, details map[string]any) {
	if details == nil {
		details = map[string]any{}
	}
	data := map[string]any{
		"code":    code,
		"message": message,
		"details": details,
	}
	if requestID != "" {
		data["request_id"] = requestID
	}
	c.sendEnvelope(newEnvelope("error:"+uuid.NewString(), "error", data))
}

func (c *Conn) sendAck(requestID, command string, ok bool, result map[string]any) {
	data := map[string]any{
		"command": command,
		"ok":      ok,
	}
	if requestID != "" {
		data["request_id"] = requestID
	}
	for key, value := range result {
		data[key] = value
	}
	ackID := "ack:" + uuid.NewString()
	if requestID != "" {
		ackID = "ack:" + requestID
	}
	c.sendEnvelope(newEnvelope(ackID, "ack", data))
}

func (c *Conn) closeWith(code int, reason string) {
	if code == 0 {
		code = 1000
	}
	if len(reason) > 120 {
		reason = reason[:120]
	}
	c.closeOnce.Do(func() {
		c.closed.Store(true)
		c.closeQueued.Store(true)
		out := outbound{kind: outClose, code: code, reason: reason}
		select {
		case c.send <- out:
			time.AfterFunc(2*time.Second, func() {
				if c.ws != nil {
					_ = c.ws.Close()
				}
			})
		default:
			// Очередь переполнена (медленный потребитель): закрываем
			// управляющим кадром напрямую (WriteControl безопасен
			// параллельно с записью данных).
			if c.ws == nil {
				return
			}
			_ = c.ws.WriteControl(
				websocket.CloseMessage,
				websocket.FormatCloseMessage(code, reason),
				time.Now().Add(time.Second),
			)
			time.AfterFunc(200*time.Millisecond, func() { _ = c.ws.Close() })
		}
	})
}

func (c *Conn) start() {
	connectionID := c.id
	ready := newEnvelope("session:"+uuid.NewString(), "session.ready", map[string]any{
		"user_id":           c.ident.UserID,
		"is_bot":            c.ident.IsBot,
		"connection_id":     connectionID,
		"heartbeat_seconds": int(c.cfg.Heartbeat / time.Second),
		"max_subscriptions": c.cfg.MaxSubscriptions,
	})
	if payload, err := json.Marshal(ready); err == nil {
		c.send <- outbound{kind: outText, payload: payload}
	}
	c.hub.register(c)

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	go c.writeLoop()
	go c.revalidateLoop(ctx)

	c.readLoop()

	c.closed.Store(true)
	if c.closeQueued.Load() {
		select {
		case <-c.writeDone:
		case <-time.After(500 * time.Millisecond):
		}
	}
	close(c.done)
	_ = c.ws.Close()
	c.hub.unregister(c)
}

func (c *Conn) writeLoop() {
	defer close(c.writeDone)
	ticker := time.NewTicker(c.cfg.Heartbeat)
	defer ticker.Stop()
	for {
		select {
		case out := <-c.send:
			if out.kind == outClose {
				_ = c.ws.WriteControl(
					websocket.CloseMessage,
					websocket.FormatCloseMessage(out.code, out.reason),
					time.Now().Add(2*time.Second),
				)
				return
			}
			_ = c.ws.SetWriteDeadline(time.Now().Add(10 * time.Second))
			if err := c.ws.WriteMessage(websocket.TextMessage, out.payload); err != nil {
				_ = c.ws.Close()
				return
			}
		case <-ticker.C:
			if err := c.ws.WriteControl(
				websocket.PingMessage,
				[]byte("constanta.v1"),
				time.Now().Add(5*time.Second),
			); err != nil {
				_ = c.ws.Close()
				return
			}
		case <-c.done:
			return
		}
	}
}

func (c *Conn) revalidateLoop(ctx context.Context) {
	ticker := time.NewTicker(c.cfg.RevalidateInterval)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
			rctx, cancel := context.WithTimeout(ctx, 5*time.Second)
			err := c.hub.auth.Revalidate(rctx, c.ident)
			cancel()
			if err != nil {
				c.closeWith(authCloseCode(err), err.Code)
				return
			}
		}
	}
}

func (c *Conn) readLoop() {
	c.ws.SetReadLimit(c.cfg.MaxFrameBytes * 16)
	_ = c.ws.SetReadDeadline(time.Now().Add(c.cfg.PongTimeout))
	c.ws.SetPongHandler(func(string) error {
		return c.ws.SetReadDeadline(time.Now().Add(c.cfg.PongTimeout))
	})
	for {
		mt, data, err := c.ws.ReadMessage()
		if err != nil {
			if c.closed.Load() {
				return
			}
			var ne net.Error
			if errors.As(err, &ne) && ne.Timeout() {
				c.closeWith(4408, "ping_timeout")
				return
			}
			if errors.Is(err, websocket.ErrReadLimit) {
				c.closeWith(4409, "message_too_big")
				return
			}
			return
		}
		if c.closed.Load() {
			return
		}
		if mt != websocket.TextMessage {
			c.sendError("", "invalid_command", "Ожидался текстовый JSON-кадр", nil)
			continue
		}
		if int64(len(data)) > c.cfg.MaxFrameBytes {
			c.sendError("", "message_too_big", "Кадр превышает допустимый размер",
				map[string]any{"limit_bytes": c.cfg.MaxFrameBytes})
			c.closeWith(4409, "message_too_big")
			return
		}
		c.handleFrame(data)
	}
}

func (c *Conn) allowCommand(now time.Time) (allowed bool, hardClose bool) {
	c.rateMu.Lock()
	defer c.rateMu.Unlock()
	cutoff := now.Add(-time.Second)
	kept := c.rateTimes[:0]
	for _, ts := range c.rateTimes {
		if ts.After(cutoff) {
			kept = append(kept, ts)
		}
	}
	kept = append(kept, now)
	c.rateTimes = kept
	count := len(kept)
	if count > c.cfg.RateLimitHardClose {
		return false, true
	}
	if count > c.cfg.MaxCommandsPerSec {
		return false, false
	}
	return true, false
}

func peekRequestID(data []byte) string {
	var raw map[string]json.RawMessage
	if json.Unmarshal(data, &raw) != nil {
		return ""
	}
	value, ok := raw["request_id"]
	if !ok || string(value) == "null" {
		return ""
	}
	var reqID string
	if json.Unmarshal(value, &reqID) != nil {
		return ""
	}
	if utf8.RuneCountInString(reqID) > 64 {
		return ""
	}
	return reqID
}

func (c *Conn) handleFrame(data []byte) {
	allowed, hardClose := c.allowCommand(time.Now())
	if !allowed {
		reqID := peekRequestID(data)
		c.sendError(reqID, "rate_limited", "Слишком много команд в секунду",
			map[string]any{
				"limit":          c.cfg.MaxCommandsPerSec,
				"window_seconds": 1,
			})
		if hardClose {
			c.closeWith(4429, "rate_limited")
		}
		return
	}

	var raw map[string]json.RawMessage
	if err := json.Unmarshal(data, &raw); err != nil || raw == nil {
		c.sendError("", "invalid_json", "Некорректный JSON-кадр", nil)
		return
	}
	cmdType, present, err := decodeString(raw, "type")
	if err != nil || !present || strings.TrimSpace(cmdType) == "" {
		c.sendError("", "invalid_command", "Не указан тип команды", nil)
		return
	}
	cmdType = strings.TrimSpace(cmdType)

	reqID, hasReqID, err := decodeString(raw, "request_id")
	if err != nil {
		c.sendError("", "invalid_command", "request_id должен быть строкой", nil)
		return
	}
	if hasReqID && utf8.RuneCountInString(reqID) > 64 {
		c.sendError("", "invalid_command", "request_id длиннее 64 символов", nil)
		return
	}
	if !hasReqID {
		reqID = ""
	}

	switch cmdType {
	case "ping":
		c.trySendEvent([]byte(`{"type":"pong"}`))
	case "subscribe":
		c.handleSubscribe(raw, reqID)
	case "unsubscribe":
		c.handleUnsubscribe(raw, reqID)
	case "read":
		c.handleRead(raw, reqID)
	case "typing":
		c.handleTyping(raw, reqID)
	default:
		c.sendError(reqID, "invalid_command",
			fmt.Sprintf("Неизвестная команда: %s", cmdType), nil)
	}
}

func decodeString(raw map[string]json.RawMessage, key string) (string, bool, error) {
	value, ok := raw[key]
	if !ok || string(value) == "null" {
		return "", false, nil
	}
	var out string
	if err := json.Unmarshal(value, &out); err != nil {
		return "", true, err
	}
	return out, true, nil
}

func decodeStringList(raw map[string]json.RawMessage, key string) ([]string, bool, error) {
	value, ok := raw[key]
	if !ok || string(value) == "null" {
		return nil, false, nil
	}
	var out []string
	if err := json.Unmarshal(value, &out); err != nil {
		return nil, true, err
	}
	return out, true, nil
}

func decodeBool(raw map[string]json.RawMessage, key string, fallback bool) (bool, error) {
	value, ok := raw[key]
	if !ok || string(value) == "null" {
		return fallback, nil
	}
	var out bool
	if err := json.Unmarshal(value, &out); err != nil {
		return fallback, err
	}
	return out, nil
}

// computeReplay возвращает события для досылки в порядке возрастания
// курсора. entries — журнал, где новые записи первыми.
func computeReplay(entries []logEntry, after, afterEventID string) ([][]byte, bool, error) {
	if afterEventID != "" {
		for idx := range entries {
			if entries[idx].meta.EventID == afterEventID {
				newer := entries[:idx]
				out := make([][]byte, 0, len(newer))
				for i := len(newer) - 1; i >= 0; i-- {
					out = append(out, newer[i].Event)
				}
				return out, false, nil
			}
		}
		return nil, true, nil
	}
	if after == "" {
		return nil, false, nil
	}
	if !cursorValid(after) {
		return nil, false, fmt.Errorf("invalid_cursor")
	}
	if len(entries) == 0 {
		// Журнала нет (истёк/потерян): нельзя утверждать, что пропусков
		// не было — клиент обязан сделать HTTP resync.
		return nil, true, nil
	}
	collected := make([][]byte, 0)
	for _, entry := range entries {
		if entry.Cursor == "" {
			continue
		}
		later, err := cursorAfter(entry.Cursor, after)
		if err != nil {
			return nil, true, nil
		}
		if !later {
			break
		}
		collected = append(collected, entry.Event)
	}
	if len(collected) == len(entries) && len(entries) > 0 {
		// Курсор старше самой старой записи журнала: часть событий
		// могла быть вытеснена.
		return nil, true, nil
	}
	// collected — от новых к старым; разворачиваем в порядок доставки.
	out := make([][]byte, 0, len(collected))
	for i := len(collected) - 1; i >= 0; i-- {
		out = append(out, collected[i])
	}
	return out, false, nil
}

func (c *Conn) handleSubscribe(raw map[string]json.RawMessage, reqID string) {
	keys, present, err := decodeStringList(raw, "conversation_keys")
	if err != nil || !present || len(keys) == 0 {
		c.sendError(reqID, "invalid_command",
			"conversation_keys должен быть непустым списком строк", nil)
		return
	}
	after, _, err := decodeString(raw, "after")
	if err != nil {
		c.sendError(reqID, "invalid_command", "after должен быть строкой курсора", nil)
		return
	}
	afterEventID, _, err := decodeString(raw, "after_event_id")
	if err != nil {
		c.sendError(reqID, "invalid_command", "after_event_id должен быть строкой", nil)
		return
	}
	if after != "" && !cursorValid(after) {
		c.sendError(reqID, "invalid_cursor", "Некорректный курсор в after", nil)
		return
	}

	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()

	c.subMu.Lock()
	results := make([]map[string]any, 0, len(keys))
	allOK := true
	replayAll := make([][]byte, 0)

	for _, rawKey := range keys {
		result, replay, ok := c.prepareSubscription(ctx, rawKey, after, afterEventID)
		results = append(results, result)
		if !ok {
			allOK = false
			continue
		}
		replayAll = append(replayAll, replay...)
	}

	c.sendAck(reqID, "subscribe", allOK, map[string]any{
		"subscriptions": results,
	})
	for _, payload := range replayAll {
		c.trySendEvent(payload)
	}
	c.subMu.Unlock()
}

func (c *Conn) prepareSubscription(ctx context.Context, rawKey, after, afterEventID string) (map[string]any, [][]byte, bool) {
	fail := func(code, message string) (map[string]any, [][]byte, bool) {
		return map[string]any{
			"conversation_key": rawKey,
			"ok":               false,
			"error": map[string]any{
				"code":    code,
				"message": message,
			},
		}, nil, false
	}
	conv, parseErr := parseConversationKey(rawKey)
	if parseErr != nil {
		return fail(parseErr.Code, parseErr.Message)
	}
	canonical := conv.CanonicalKey
	_, _, accessErr := c.store.CheckConversationAccess(ctx, c.ident.UserID, canonical)
	if accessErr != nil {
		return fail(accessErr.Code, accessErr.Message)
	}
	_, exists := c.subs[canonical]
	if !exists && len(c.subs) >= c.cfg.MaxSubscriptions {
		return fail("too_many_subscriptions",
			fmt.Sprintf("Достигнут лимит подписок (%d)", c.cfg.MaxSubscriptions))
	}

	replay := [][]byte{}
	resync := false
	if after != "" || afterEventID != "" {
		entries, err := c.hub.fetchLog(ctx, c.ident.UserID, canonical)
		if err != nil {
			// Журнал недоступен: не присылаем пропуски, клиент обязан
			// сделать HTTP sync по своему курсору.
			resync = true
		} else {
			events, needsResync, replayErr := computeReplay(entries, after, afterEventID)
			if replayErr != nil {
				return fail("invalid_cursor", "Некорректный курсор")
			}
			replay = events
			resync = needsResync
		}
	}

	if !exists {
		c.subs[canonical] = struct{}{}
		c.hub.indexAddConv(canonical, c)
	}

	latest := ""
	if cur, err := c.store.LatestMessageCursorFor(ctx, c.ident.UserID, conv); err == nil {
		latest = cur
	}
	result := map[string]any{
		"conversation_key": canonical,
		"ok":               true,
		"cursor":           latest,
		"replayed":         len(replay),
		"resync_required":  resync,
	}
	return result, replay, true
}

func (c *Conn) handleUnsubscribe(raw map[string]json.RawMessage, reqID string) {
	keys, present, err := decodeStringList(raw, "conversation_keys")
	if err != nil || !present || len(keys) == 0 {
		c.sendError(reqID, "invalid_command",
			"conversation_keys должен быть непустым списком строк", nil)
		return
	}
	unsubscribed := make([]string, 0, len(keys))
	c.subMu.Lock()
	for _, rawKey := range keys {
		conv, parseErr := parseConversationKey(rawKey)
		if parseErr != nil {
			continue
		}
		canonical := conv.CanonicalKey
		if _, exists := c.subs[canonical]; !exists {
			continue
		}
		delete(c.subs, canonical)
		c.hub.indexRemoveConv(canonical, c)
		unsubscribed = append(unsubscribed, canonical)
	}
	c.subMu.Unlock()
	c.sendAck(reqID, "unsubscribe", true, map[string]any{
		"unsubscribed": unsubscribed,
	})
}

func (c *Conn) handleRead(raw map[string]json.RawMessage, reqID string) {
	rawKey, present, err := decodeString(raw, "conversation_key")
	if err != nil || !present || strings.TrimSpace(rawKey) == "" {
		c.sendError(reqID, "invalid_command",
			"Не указан conversation_key", nil)
		return
	}
	cursor, _, err := decodeString(raw, "cursor")
	if err != nil {
		c.sendError(reqID, "invalid_command", "cursor должен быть строкой", nil)
		return
	}
	if cursor != "" && !cursorValid(cursor) {
		c.sendError(reqID, "invalid_cursor", "Некорректный курсор", nil)
		return
	}
	conv, parseErr := parseConversationKey(rawKey)
	if parseErr != nil {
		c.sendError(reqID, parseErr.Code, parseErr.Message, map[string]any{
			"conversation_key": rawKey,
		})
		return
	}
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	if _, _, accessErr := c.store.CheckConversationAccess(ctx, c.ident.UserID, conv.CanonicalKey); accessErr != nil {
		c.sendError(reqID, accessErr.Code, accessErr.Message, map[string]any{
			"conversation_key": rawKey,
		})
		return
	}
	if cursor == "" {
		if latest, lerr := c.store.LatestMessageCursorFor(ctx, c.ident.UserID, conv); lerr == nil {
			cursor = latest
		}
	}
	if err := c.store.MarkConversationRead(ctx, c.ident.UserID, conv); err != nil {
		c.logger.Printf("mark read %d %s: %v", c.ident.UserID, conv.CanonicalKey, err)
		c.sendError(reqID, "internal_error", "Не удалось отметить чат прочитанным", nil)
		return
	}
	readAt := isoUTC(time.Now())
	eventID := fmt.Sprintf("read:%s:%d:%s", conv.CanonicalKey, c.ident.UserID, cursor)
	envelope := newEnvelope(eventID, "read", map[string]any{
		"conversation_key": conv.CanonicalKey,
		"user_id":          c.ident.UserID,
		"cursor":           cursor,
		"read_at":          readAt,
	})
	c.sendAck(reqID, "read", true, map[string]any{
		"conversation_key": conv.CanonicalKey,
		"cursor":           cursor,
		"read_at":          readAt,
	})
	payload, err := json.Marshal(envelope)
	if err != nil {
		return
	}
	c.hub.publishEvent(&Record{
		TargetUserID: c.ident.UserID,
		Audience:     "user",
		Event:        payload,
	})
}

func (c *Conn) handleTyping(raw map[string]json.RawMessage, reqID string) {
	rawKey, present, err := decodeString(raw, "conversation_key")
	if err != nil || !present || strings.TrimSpace(rawKey) == "" {
		c.sendError(reqID, "invalid_command", "Не указан conversation_key", nil)
		return
	}
	active, err := decodeBool(raw, "active", true)
	if err != nil {
		c.sendError(reqID, "invalid_command", "active должен быть булевым", nil)
		return
	}
	conv, parseErr := parseConversationKey(rawKey)
	if parseErr != nil {
		c.sendError(reqID, parseErr.Code, parseErr.Message, nil)
		return
	}
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	_, role, aerr := c.store.CheckConversationAccess(ctx, c.ident.UserID, conv.CanonicalKey)
	if aerr != nil {
		c.sendError(reqID, aerr.Code, aerr.Message, map[string]any{
			"conversation_key": rawKey,
		})
		return
	}
	if conv.Kind == "channel" {
		c.sendError(reqID, "forbidden",
			"Индикатор набора недоступен в канале", map[string]any{
				"conversation_key": conv.CanonicalKey,
			})
		return
	}
	if conv.Kind == "group" && role == "muted" {
		c.sendError(reqID, "forbidden",
			"Индикатор набора недоступен для этой роли", map[string]any{
				"conversation_key": conv.CanonicalKey,
			})
		return
	}

	now := time.Now()
	c.typingMu.Lock()
	throttled := active && now.Sub(c.lastTyping) < time.Second
	if !throttled && active {
		c.lastTyping = now
	}
	c.typingMu.Unlock()
	if throttled {
		if reqID != "" {
			c.sendAck(reqID, "typing", true, map[string]any{"throttled": true})
		}
		return
	}

	displayName := c.ident.DisplayName
	if displayName == "" {
		displayName = c.ident.Username
	}

	if conv.Kind == "direct" {
		recipients, rerr := c.store.ConversationRecipients(ctx, conv, c.ident.UserID)
		if rerr != nil || len(recipients) == 0 {
			return
		}
		recipientKey := fmt.Sprintf("direct:%d", c.ident.UserID)
		for _, recipient := range recipients {
			envelope := newEnvelope("typing:"+uuid.NewString(), "typing", map[string]any{
				"conversation_key": recipientKey,
				"user_id":          c.ident.UserID,
				"display_name":     displayName,
				"active":           active,
			})
			if payload, merr := json.Marshal(envelope); merr == nil {
				c.hub.publishEvent(&Record{
					TargetUserID: recipient,
					Audience:     "user",
					Event:        payload,
				})
			}
		}
	} else {
		envelope := newEnvelope("typing:"+uuid.NewString(), "typing", map[string]any{
			"conversation_key": conv.CanonicalKey,
			"user_id":          c.ident.UserID,
			"display_name":     displayName,
			"active":           active,
		})
		if payload, merr := json.Marshal(envelope); merr == nil {
			c.hub.publishEvent(&Record{
				Audience:      "conversation",
				Event:         payload,
				ExcludeUserID: c.ident.UserID,
			})
		}
	}

	if reqID != "" {
		c.sendAck(reqID, "typing", true, nil)
	}
}

// markConversationRead отмечает чат прочитанным при доставке
// message.created на активный сокет (не чаще раза в 3 секунды на чат).
func (c *Conn) markConversationRead(key string) {
	now := time.Now()
	c.readMu.Lock()
	if last, ok := c.readMarks[key]; ok && now.Sub(last) < 3*time.Second {
		c.readMu.Unlock()
		return
	}
	c.readMarks[key] = now
	c.readMu.Unlock()

	conv, err := parseConversationKey(key)
	if err != nil {
		return
	}
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	if err := c.hub.store.MarkConversationRead(ctx, c.ident.UserID, conv); err != nil {
		c.logger.Printf("mark conversation read user=%d key=%s: %v",
			c.ident.UserID, key, err)
	}
}

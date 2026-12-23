package server

import (
	"encoding/json"
	"io"
	"log"
	"testing"
	"time"
)

func newTestHub() *Hub {
	return &Hub{
		cfg: Config{
			MaxSubscriptions:   50,
			SendQueueSize:      16,
			MaxCommandsPerSec:  20,
			RateLimitHardClose: 50,
		},
		log:     log.New(io.Discard, "", 0),
		conns:   map[*Conn]struct{}{},
		byUser:  map[string]map[*Conn]struct{}{},
		byToken: map[string]map[*Conn]struct{}{},
		byConv:  map[string]map[*Conn]struct{}{},
	}
}

func newTestConn(hub *Hub, id string, userID int64, tokenHash string) *Conn {
	conn := newConn(id, nil, hub, &AuthIdentity{
		UserID:    userID,
		Username:  "user",
		TokenHash: tokenHash,
		Kind:      "device",
	}, hub.log)
	hub.register(conn)
	return conn
}

func addTestSubscription(hub *Hub, conn *Conn, key string) {
	conn.subs[key] = struct{}{}
	hub.indexAddConv(key, conn)
}

func eventRecord(audience string, eventID, eventType, convKey string) *Record {
	event, _ := json.Marshal(map[string]any{
		"event_id": eventID,
		"type":     eventType,
		"ts":       "2026-12-20T10:00:00Z",
		"data": map[string]any{
			"conversation_key": convKey,
		},
	})
	return &Record{Audience: audience, Event: event}
}

func recvOutbound(t *testing.T, conn *Conn) outbound {
	t.Helper()
	select {
	case out := <-conn.send:
		return out
	case <-time.After(time.Second):
		t.Fatalf("conn %s: no outbound frame", conn.id)
		return outbound{}
	}
}

func assertNoOutbound(t *testing.T, conn *Conn) {
	t.Helper()
	select {
	case out := <-conn.send:
		t.Fatalf("conn %s: unexpected outbound frame: %+v", conn.id, out)
	case <-time.After(30 * time.Millisecond):
	}
}

func TestHubDispatchUser(t *testing.T) {
	hub := newTestHub()
	connA1 := newTestConn(hub, "a1", 1, "h1")
	connA2 := newTestConn(hub, "a2", 1, "h2")
	connB := newTestConn(hub, "b1", 2, "h3")
	addTestSubscription(hub, connA1, "direct:2")

	// notification.created доставляется всем сокетам пользователя, даже
	// без подписки на чат.
	notify := eventRecord("user", "notification:1:t", "notification.created", "")
	notify.TargetUserID = 1
	hub.dispatchRecord(notify)
	for _, conn := range []*Conn{connA1, connA2} {
		out := recvOutbound(t, conn)
		if out.kind != outText {
			t.Fatalf("%s: expected text frame", conn.id)
		}
		meta, err := parseEventMeta(out.payload)
		if err != nil || meta.EventID != "notification:1:t" ||
			meta.Type != "notification.created" {
			t.Fatalf("%s: bad frame %s (%v)", conn.id, out.payload, err)
		}
	}
	assertNoOutbound(t, connB)

	// События с conversation_key без deliverAll требуют подписки.
	other := eventRecord("user", "msg:1:updated:1", "message.updated", "direct:2")
	other.TargetUserID = 1
	hub.dispatchRecord(other)
	out := recvOutbound(t, connA1)
	if meta, _ := parseEventMeta(out.payload); meta.EventID != "msg:1:updated:1" {
		t.Fatalf("unexpected frame: %s", out.payload)
	}
	assertNoOutbound(t, connA2)

	// Событие без подходящего ключа не доставляется.
	noKey := eventRecord("user", "msg:2:updated:1", "message.updated", "")
	noKey.TargetUserID = 1
	hub.dispatchRecord(noKey)
	assertNoOutbound(t, connA1)
	assertNoOutbound(t, connA2)

	// Чужому пользователю не доставляется.
	otherUser := eventRecord("user", "notification:2:t", "notification.created", "")
	otherUser.TargetUserID = 1
	hub.dispatchRecord(otherUser)
	recvOutbound(t, connA1)
	recvOutbound(t, connA2)
	assertNoOutbound(t, connB)

	// read доставляется всем сокетам пользователя.
	read := eventRecord("user", "read:direct:2:1:x", "read", "direct:2")
	read.TargetUserID = 1
	hub.dispatchRecord(read)
	recvOutbound(t, connA1)
	recvOutbound(t, connA2)
	assertNoOutbound(t, connB)
}

func TestHubDispatchConversation(t *testing.T) {
	hub := newTestHub()
	connA := newTestConn(hub, "a", 1, "h1")
	connB := newTestConn(hub, "b", 2, "h2")
	connC := newTestConn(hub, "c", 3, "h3")
	connNoSub := newTestConn(hub, "d", 2, "h4")
	for _, conn := range []*Conn{connA, connB, connC} {
		addTestSubscription(hub, conn, "direct:2")
	}
	record := eventRecord("conversation", "msg:9:deleted", "message.deleted", "direct:2")
	record.ExcludeUserIDs = []int64{1}
	hub.dispatchRecord(record)

	for _, conn := range []*Conn{connB, connC} {
		out := recvOutbound(t, conn)
		meta, err := parseEventMeta(out.payload)
		if err != nil || meta.EventID != "msg:9:deleted" {
			t.Fatalf("%s: unexpected frame %s (%v)", conn.id, out.payload, err)
		}
	}
	assertNoOutbound(t, connA)
	assertNoOutbound(t, connNoSub)

	// Исключение одного user_id (ExcludeUserID) тоже работает.
	excludeOne := eventRecord("conversation", "evt:1", "message.updated", "direct:2")
	excludeOne.ExcludeUserID = 2
	hub.dispatchRecord(excludeOne)
	recvOutbound(t, connA)
	recvOutbound(t, connC)
	assertNoOutbound(t, connB)
	assertNoOutbound(t, connNoSub)

	// Неподписанный сокет не получает события чата.
	unsubscribed := eventRecord("conversation", "evt:2", "message.updated", "group:"+testUUID1)
	addTestSubscription(hub, connA, "group:"+testUUID1)
	hub.dispatchRecord(unsubscribed)
	recvOutbound(t, connA)
	assertNoOutbound(t, connB)
}

func TestHubControlDisconnect(t *testing.T) {
	hub := newTestHub()
	connA1 := newTestConn(hub, "a1", 1, "hash-a1")
	connA2 := newTestConn(hub, "a2", 1, "hash-a2")
	connB := newTestConn(hub, "b", 2, "hash-b")

	hub.dispatchRecord(&Record{Control: &Control{
		Action:    "disconnect",
		TokenHash: "hash-a1",
		Code:      4401,
		Reason:    "token_revoked",
	}})
	if !connA1.isClosed() {
		t.Fatal("connA1 must be closed")
	}
	if connA2.isClosed() || connB.isClosed() {
		t.Fatal("other conns must stay open")
	}
	out := recvOutbound(t, connA1)
	if out.kind != outClose || out.code != 4401 || out.reason != "token_revoked" {
		t.Fatalf("unexpected close frame: %+v", out)
	}
	assertNoOutbound(t, connA2)
	assertNoOutbound(t, connB)

	// Отключение по user_id (например, ключ бота отозван/повёрнут).
	hub.dispatchRecord(&Record{Control: &Control{
		Action: "disconnect",
		UserID: 2,
		Code:   4403,
		Reason: "bot_disabled",
	}})
	if !connB.isClosed() || connA2.isClosed() {
		t.Fatal("user_id control targeted wrong conns")
	}
	out = recvOutbound(t, connB)
	if out.kind != outClose || out.code != 4403 || out.reason != "bot_disabled" {
		t.Fatalf("unexpected close frame: %+v", out)
	}
	// Неизвестное действие игнорируется.
	hub.dispatchRecord(&Record{Control: &Control{Action: "noop", UserID: 1}})
	if connA2.isClosed() {
		t.Fatal("unknown control must be ignored")
	}
}

func TestHubPublishFallbackAndUnregister(t *testing.T) {
	hub := newTestHub()
	connA := newTestConn(hub, "a", 1, "h1")
	connB := newTestConn(hub, "b", 2, "h2")
	addTestSubscription(hub, connA, "group:"+testUUID1)
	addTestSubscription(hub, connB, "group:"+testUUID1)

	// Без Redis publishEvent доставляет событие локально.
	record := eventRecord("conversation", "msg:5:deleted", "message.deleted",
		"group:"+testUUID1)
	hub.publishEvent(record)
	for _, conn := range []*Conn{connA, connB} {
		out := recvOutbound(t, conn)
		if meta, _ := parseEventMeta(out.payload); meta.EventID != "msg:5:deleted" {
			t.Fatalf("%s: unexpected frame %s", conn.id, out.payload)
		}
	}

	hub.dispatchRecord(nil)
	hub.dispatchRecord(&Record{Audience: "unknown",
		Event: []byte(`{"event_id":"x","type":"y","data":{}`)})

	hub.unregister(connA)
	if len(hub.conns) != 1 {
		t.Fatalf("conns after unregister: %d", len(hub.conns))
	}
	if len(hub.byConv["group:"+testUUID1]) != 1 {
		t.Fatalf("byConv not cleaned: %v", hub.byConv)
	}
	if len(hub.byToken["h1"]) != 0 {
		t.Fatalf("byToken not cleaned: %v", hub.byToken)
	}
	if len(hub.byUser["1"]) != 0 {
		t.Fatalf("byUser not cleaned: %v", hub.byUser)
	}
	hub.unregister(connB)
	if len(hub.conns) != 0 || len(hub.byConv) != 0 || len(hub.byUser) != 0 {
		t.Fatal("hub indexes not empty after unregistering all conns")
	}
}

func TestHubUnsubscribeAndSubscriptionKeys(t *testing.T) {
	hub := newTestHub()
	conn := newTestConn(hub, "c", 1, "h")
	addTestSubscription(hub, conn, "direct:2")
	addTestSubscription(hub, conn, "group:"+testUUID1)
	if !conn.hasSubscription("direct:2") || len(conn.subscriptionKeys()) != 2 {
		t.Fatalf("subscriptions: %v", conn.subscriptionKeys())
	}
	hub.indexRemoveConv("direct:2", conn)
	delete(conn.subs, "direct:2")
	if conn.hasSubscription("direct:2") || len(hub.byConv["direct:2"]) != 0 {
		t.Fatal("unsubscribe did not remove indexes")
	}
}

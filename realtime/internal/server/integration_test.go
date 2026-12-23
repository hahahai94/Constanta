package server

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/google/uuid"
	"github.com/gorilla/websocket"
)

func startWSServer(t *testing.T, store *Store, mutate func(*Config)) (*httptest.Server, *Service) {
	t.Helper()
	cfg := Config{
		MaxSubscriptions:   50,
		MaxFrameBytes:      64 * 1024,
		Heartbeat:          25 * time.Second,
		PongTimeout:        60 * time.Second,
		RevalidateInterval: 10 * time.Second,
		MaxCommandsPerSec:  20,
		RateLimitHardClose: 50,
		SendQueueSize:      64,
	}
	if mutate != nil {
		mutate(&cfg)
	}
	logger := log.New(io.Discard, "", 0)
	svc := NewService(cfg, store, logger)
	srv := httptest.NewServer(svc.Handler())
	t.Cleanup(func() {
		svc.Hub().CloseAll(1001, "test_cleanup")
		svc.Hub().Close()
		srv.Close()
	})
	return srv, svc
}

func wsURLFor(srv *httptest.Server) string {
	return "ws" + strings.TrimPrefix(srv.URL, "http") + "/ws/v1/"
}

type dialOpts struct {
	token       string
	header      http.Header
	subprotocol []string
	origin      string
}

func dialRaw(t *testing.T, srv *httptest.Server, opts dialOpts) (*websocket.Conn, *http.Response, error) {
	t.Helper()
	dialer := websocket.Dialer{
		HandshakeTimeout: 5 * time.Second,
		Subprotocols:     opts.subprotocol,
	}
	header := http.Header{}
	if opts.token != "" {
		header.Set("Authorization", "Bearer "+opts.token)
	}
	for key, values := range opts.header {
		for _, value := range values {
			header.Add(key, value)
		}
	}
	if opts.origin != "" {
		header.Set("Origin", opts.origin)
	}
	conn, resp, err := dialer.Dial(wsURLFor(srv), header)
	if err == nil {
		t.Cleanup(func() { _ = conn.Close() })
	}
	return conn, resp, err
}

func mustDial(t *testing.T, srv *httptest.Server, opts dialOpts) (*websocket.Conn, map[string]any) {
	t.Helper()
	conn, resp, err := dialRaw(t, srv, opts)
	if err != nil {
		body := ""
		status := 0
		if resp != nil {
			status = resp.StatusCode
			raw, _ := io.ReadAll(resp.Body)
			_ = resp.Body.Close()
			body = string(raw)
		}
		t.Fatalf("dial failed: %v (status=%d body=%s)", err, status, body)
	}
	ready := readEnvelope(t, conn, 2*time.Second)
	if ready["type"] != "session.ready" {
		t.Fatalf("expected session.ready, got %v", ready)
	}
	return conn, ready
}

func readJSONMap(t *testing.T, conn *websocket.Conn, timeout time.Duration) map[string]any {
	t.Helper()
	_ = conn.SetReadDeadline(time.Now().Add(timeout))
	mt, data, err := conn.ReadMessage()
	if err != nil {
		t.Fatalf("read frame: %v", err)
	}
	if mt != websocket.TextMessage {
		t.Fatalf("expected text frame, got type %d: %s", mt, data)
	}
	var out map[string]any
	if err := json.Unmarshal(data, &out); err != nil {
		t.Fatalf("invalid JSON frame %q: %v", data, err)
	}
	return out
}

func validateEnvelope(t *testing.T, frame map[string]any) {
	t.Helper()
	for _, field := range []string{"event_id", "type", "ts", "data"} {
		if _, ok := frame[field]; !ok {
			t.Fatalf("envelope missing %q: %v", field, frame)
		}
	}
	if eventID, _ := frame["event_id"].(string); eventID == "" {
		t.Fatalf("empty event_id: %v", frame)
	}
	if typ, _ := frame["type"].(string); typ == "" {
		t.Fatalf("empty type: %v", frame)
	}
	ts, _ := frame["ts"].(string)
	if _, err := time.Parse(time.RFC3339Nano, ts); err != nil {
		t.Fatalf("bad ts %q: %v", ts, err)
	}
	if _, ok := frame["data"].(map[string]any); !ok {
		t.Fatalf("data is not object: %v", frame)
	}
}

func readEnvelope(t *testing.T, conn *websocket.Conn, timeout time.Duration) map[string]any {
	t.Helper()
	frame := readJSONMap(t, conn, timeout)
	validateEnvelope(t, frame)
	return frame
}

func readType(t *testing.T, conn *websocket.Conn, want string, timeout time.Duration) map[string]any {
	t.Helper()
	deadline := time.Now().Add(timeout)
	for {
		remaining := time.Until(deadline)
		if remaining <= 0 {
			t.Fatalf("timeout waiting for %s", want)
		}
		frame := readEnvelope(t, conn, remaining)
		if frame["type"] == want {
			return frame
		}
	}
}

func sendJSON(t *testing.T, conn *websocket.Conn, payload any) {
	t.Helper()
	raw, err := json.Marshal(payload)
	if err != nil {
		t.Fatal(err)
	}
	if err := conn.WriteMessage(websocket.TextMessage, raw); err != nil {
		t.Fatalf("write frame: %v", err)
	}
}

func expectClose(t *testing.T, conn *websocket.Conn, code int, reason string, timeout time.Duration) {
	t.Helper()
	_ = conn.SetReadDeadline(time.Now().Add(timeout))
	for {
		_, _, err := conn.ReadMessage()
		if err == nil {
			continue
		}
		var closeErr *websocket.CloseError
		if !errors.As(err, &closeErr) {
			t.Fatalf("expected close %d, got error %v", code, err)
		}
		if closeErr.Code != code {
			t.Fatalf("close code = %d (%s), want %d", closeErr.Code, closeErr.Text, code)
		}
		if reason != "" && closeErr.Text != reason {
			t.Fatalf("close reason = %q, want %q", closeErr.Text, reason)
		}
		return
	}
}

func expectNoFrame(t *testing.T, conn *websocket.Conn, timeout time.Duration) {
	t.Helper()
	_ = conn.SetReadDeadline(time.Now().Add(timeout))
	_, data, err := conn.ReadMessage()
	if err == nil {
		t.Fatalf("unexpected frame: %s", data)
	}
	var netErr net.Error
	if !errors.As(err, &netErr) || !netErr.Timeout() {
		// Закрытие тоже означает отсутствие события.
		var closeErr *websocket.CloseError
		if !errors.As(err, &closeErr) {
			t.Fatalf("expected timeout, got %v", err)
		}
	}
}

func TestWSAuthAndProtocol(t *testing.T) {
	store := openTestStore(t)
	srv, _ := startWSServer(t, store, nil)

	resp, err := http.Get(srv.URL + "/ws/v1/")
	if err != nil {
		t.Fatal(err)
	}
	if resp.StatusCode != 401 {
		t.Fatalf("no auth status = %d", resp.StatusCode)
	}
	if got := resp.Header.Get("WWW-Authenticate"); got != "Bearer" {
		t.Fatalf("WWW-Authenticate = %q", got)
	}
	var errBody map[string]any
	if err := json.NewDecoder(resp.Body).Decode(&errBody); err != nil {
		t.Fatal(err)
	}
	_ = resp.Body.Close()
	errObj, _ := errBody["error"].(map[string]any)
	if errObj["code"] != "unauthorized" {
		t.Fatalf("no auth body: %v", errBody)
	}

	// Неверный токен до апгрейда → 401 JSON invalid_token.
	req, _ := http.NewRequest(http.MethodGet, srv.URL+"/ws/v1/", nil)
	req.Header.Set("Authorization", "Bearer ctd_not-a-token")
	resp, err = http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	errBody = nil
	_ = json.NewDecoder(resp.Body).Decode(&errBody)
	_ = resp.Body.Close()
	if resp.StatusCode != 401 || errBody["error"].(map[string]any)["code"] != "invalid_token" {
		t.Fatalf("bad token: status=%d body=%v", resp.StatusCode, errBody)
	}

	// Отозванный токен → 401 token_revoked.
	req, _ = http.NewRequest(http.MethodGet, srv.URL+"/ws/v1/", nil)
	req.Header.Set("Authorization", "Bearer ctd_revoked")
	resp, err = http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	errBody = nil
	_ = json.NewDecoder(resp.Body).Decode(&errBody)
	_ = resp.Body.Close()
	if resp.StatusCode != 401 || errBody["error"].(map[string]any)["code"] != "token_revoked" {
		t.Fatalf("revoked token: status=%d body=%v", resp.StatusCode, errBody)
	}

	// Апгрейд без заголовков → 426 JSON.
	req, _ = http.NewRequest(http.MethodGet, srv.URL+"/ws/v1/", nil)
	req.Header.Set("Authorization", "Bearer ctd_alice")
	resp, err = http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	_ = resp.Body.Close()
	if resp.StatusCode != http.StatusUpgradeRequired {
		t.Fatalf("non-upgrade status = %d", resp.StatusCode)
	}

	// Неподдерживаемый метод → 405.
	resp, err = http.Post(srv.URL+"/ws/v1/", "application/json", nil)
	if err != nil {
		t.Fatal(err)
	}
	_ = resp.Body.Close()
	if resp.StatusCode != http.StatusMethodNotAllowed {
		t.Fatalf("POST status = %d", resp.StatusCode)
	}

	// Healthz.
	resp, err = http.Get(srv.URL + "/healthz")
	if err != nil {
		t.Fatal(err)
	}
	_ = resp.Body.Close()
	if resp.StatusCode != 200 {
		t.Fatalf("healthz = %d", resp.StatusCode)
	}
	resp, err = http.Get(srv.URL + "/no-such-path")
	if err != nil {
		t.Fatal(err)
	}
	_ = resp.Body.Close()
	if resp.StatusCode != 404 {
		t.Fatalf("404 path status = %d", resp.StatusCode)
	}

	// Подключение через субпротокол constanta.v1 + bearer.<token>.
	conn, resp, err := dialRaw(t, srv, dialOpts{
		subprotocol: []string{"constanta.v1", "bearer.ctd_alice"},
	})
	if err != nil {
		body, _ := io.ReadAll(resp.Body)
		t.Fatalf("dial subprotocol: %v %s", err, body)
	}
	if conn.Subprotocol() != "constanta.v1" {
		t.Fatalf("negotiated subprotocol = %q", conn.Subprotocol())
	}
	ready := readEnvelope(t, conn, time.Second)
	if ready["type"] != "session.ready" {
		t.Fatalf("first frame = %v", ready)
	}
	if !strings.HasPrefix(ready["event_id"].(string), "session:") {
		t.Fatalf("session.ready event_id = %v", ready["event_id"])
	}
	data := ready["data"].(map[string]any)
	if data["user_id"] != float64(1) || data["is_bot"] != false ||
		data["heartbeat_seconds"] != float64(25) ||
		data["max_subscriptions"] != float64(50) {
		t.Fatalf("session.ready data = %v", data)
	}
	if _, err := uuid.Parse(data["connection_id"].(string)); err != nil {
		t.Fatalf("connection_id: %v", err)
	}

	// ping → pong без конверта.
	sendJSON(t, conn, map[string]any{"type": "ping"})
	pong := readJSONMap(t, conn, time.Second)
	if pong["type"] != "pong" || len(pong) != 1 {
		t.Fatalf("pong = %v", pong)
	}

	// Некорректный JSON → error invalid_json (сокет открыт).
	if err := conn.WriteMessage(websocket.TextMessage, []byte("{bad")); err != nil {
		t.Fatal(err)
	}
	frame := readEnvelope(t, conn, time.Second)
	if frame["type"] != "error" ||
		frame["data"].(map[string]any)["code"] != "invalid_json" {
		t.Fatalf("invalid_json: %v", frame)
	}
	if !strings.HasPrefix(frame["event_id"].(string), "error:") {
		t.Fatalf("error event_id: %v", frame["event_id"])
	}

	// Неизвестная команда с request_id → error invalid_command с request_id.
	sendJSON(t, conn, map[string]any{"type": "bogus", "request_id": "r-1"})
	frame = readEnvelope(t, conn, time.Second)
	data = frame["data"].(map[string]any)
	if frame["type"] != "error" || data["code"] != "invalid_command" ||
		data["request_id"] != "r-1" {
		t.Fatalf("invalid_command: %v", frame)
	}

	// Нет type / request_id не строка.
	sendJSON(t, conn, map[string]any{"request_id": "r2"})
	frame = readEnvelope(t, conn, time.Second)
	if frame["data"].(map[string]any)["code"] != "invalid_command" {
		t.Fatalf("missing type: %v", frame)
	}
	sendJSON(t, conn, map[string]any{"type": "ping", "request_id": 5})
	frame = readEnvelope(t, conn, time.Second)
	if frame["data"].(map[string]any)["code"] != "invalid_command" {
		t.Fatalf("non-string request_id: %v", frame)
	}
	longID := strings.Repeat("x", 65)
	sendJSON(t, conn, map[string]any{"type": "ping", "request_id": longID})
	frame = readEnvelope(t, conn, time.Second)
	if frame["data"].(map[string]any)["code"] != "invalid_command" {
		t.Fatalf("long request_id: %v", frame)
	}

	// Бинарный кадр → error invalid_command, сокет остаётся рабочим.
	if err := conn.WriteMessage(websocket.BinaryMessage, []byte{1, 2, 3}); err != nil {
		t.Fatal(err)
	}
	frame = readEnvelope(t, conn, time.Second)
	if frame["data"].(map[string]any)["code"] != "invalid_command" {
		t.Fatalf("binary frame: %v", frame)
	}
	sendJSON(t, conn, map[string]any{"type": "ping"})
	if pong := readJSONMap(t, conn, time.Second); pong["type"] != "pong" {
		t.Fatalf("ping after binary: %v", pong)
	}
}

func TestWSSubscribeUnsubscribeAndAccess(t *testing.T) {
	store := openTestStore(t)
	srv, svc := startWSServer(t, store, nil)
	conn, _ := mustDial(t, srv, dialOpts{token: "ctd_alice"})

	keys := []string{
		"direct:2",
		"direct:3",
		"direct:999",
		"group:" + testUUID1,
		"group:" + testUUID2,
		"group:missing",
		"bogus:1",
		"channel:" + testUUID1,
		"channel:" + testUUID2,
	}
	sendJSON(t, conn, map[string]any{
		"type": "subscribe", "request_id": "s1", "conversation_keys": keys,
	})
	ack := readEnvelope(t, conn, time.Second)
	if ack["type"] != "ack" || ack["event_id"] != "ack:s1" {
		t.Fatalf("subscribe ack: %v", ack)
	}
	data := ack["data"].(map[string]any)
	if data["request_id"] != "s1" || data["command"] != "subscribe" || data["ok"] != false {
		t.Fatalf("ack data: %v", data)
	}
	subs := data["subscriptions"].([]any)
	if len(subs) != len(keys) {
		t.Fatalf("subscriptions len = %d", len(subs))
	}
	byKey := map[string]map[string]any{}
	for _, raw := range subs {
		item := raw.(map[string]any)
		byKey[item["conversation_key"].(string)] = item
	}
	wantOK := map[string]bool{
		"direct:2":             true,
		"direct:3":             false,
		"direct:999":           false,
		"group:" + testUUID1:   true,
		"group:" + testUUID2:   false,
		"group:missing":        false,
		"bogus:1":              false,
		"channel:" + testUUID1: false,
		"channel:" + testUUID2: true,
	}
	wantErrCode := map[string]string{
		"direct:3":             "not_found",
		"direct:999":           "not_found",
		"group:" + testUUID2:   "forbidden",
		"group:missing":        "invalid_conversation_key",
		"bogus:1":              "invalid_conversation_key",
		"channel:" + testUUID1: "forbidden",
	}
	for key, ok := range wantOK {
		item, exists := byKey[key]
		if !exists {
			t.Fatalf("missing result for %s: %v", key, subs)
		}
		if item["ok"] != ok {
			t.Fatalf("%s: ok=%v want %v (%v)", key, item["ok"], ok, item)
		}
		if ok {
			if item["replayed"] != float64(0) || item["resync_required"] != false {
				t.Fatalf("%s: result = %v", key, item)
			}
			if _, has := item["cursor"].(string); !has {
				t.Fatalf("%s: cursor missing: %v", key, item)
			}
			if _, has := item["error"]; has {
				t.Fatalf("%s: unexpected error: %v", key, item)
			}
		} else {
			errMap, _ := item["error"].(map[string]any)
			if errMap["code"] != wantErrCode[key] || errMap["message"] == "" {
				t.Fatalf("%s: error = %v, want code %s", key, errMap, wantErrCode[key])
			}
		}
	}
	if byKey["direct:2"]["cursor"] != "2026-12-20T08:33:46.911786+00:00|"+testUUID1 {
		t.Fatalf("direct cursor = %v", byKey["direct:2"]["cursor"])
	}
	if byKey["group:"+testUUID1]["cursor"] != "2026-12-20T08:35:00+00:00|"+testUUID2 {
		t.Fatalf("group cursor = %v", byKey["group:"+testUUID1]["cursor"])
	}
	if byKey["channel:"+testUUID2]["cursor"] != "" {
		t.Fatalf("empty channel cursor = %v", byKey["channel:"+testUUID2]["cursor"])
	}

	// Некорректные команды subscribe.
	sendJSON(t, conn, map[string]any{
		"type": "subscribe", "request_id": "bad1", "conversation_keys": []string{},
	})
	frame := readEnvelope(t, conn, time.Second)
	if frame["data"].(map[string]any)["code"] != "invalid_command" ||
		frame["data"].(map[string]any)["request_id"] != "bad1" {
		t.Fatalf("empty keys: %v", frame)
	}
	sendJSON(t, conn, map[string]any{
		"type": "subscribe", "request_id": "bad2",
		"conversation_keys": []string{"direct:2"}, "after": "garbage",
	})
	frame = readEnvelope(t, conn, time.Second)
	if frame["data"].(map[string]any)["code"] != "invalid_cursor" {
		t.Fatalf("invalid after: %v", frame)
	}
	sendJSON(t, conn, map[string]any{
		"type": "subscribe", "request_id": "bad3",
		"conversation_keys": []string{"direct:2"}, "after": 42,
	})
	frame = readEnvelope(t, conn, time.Second)
	if frame["data"].(map[string]any)["code"] != "invalid_command" {
		t.Fatalf("non-string after: %v", frame)
	}

	// Подписка с after без Redis-журнала → resync_required=true.
	cursor := "2026-12-20T08:33:46.911786+00:00|" + testUUID1
	sendJSON(t, conn, map[string]any{
		"type": "subscribe", "request_id": "resync",
		"conversation_keys": []string{"direct:2"}, "after": cursor,
	})
	ack = readEnvelope(t, conn, time.Second)
	item := ack["data"].(map[string]any)["subscriptions"].([]any)[0].(map[string]any)
	if item["ok"] != true || item["resync_required"] != true || item["replayed"] != float64(0) {
		t.Fatalf("resync ack: %v", ack)
	}

	// Отписка.
	sendJSON(t, conn, map[string]any{
		"type": "unsubscribe", "request_id": "u1",
		"conversation_keys": []string{
			"direct:2", "group:" + testUUID1, " direct:2 ", "group:" + testUUID2,
		},
	})
	ack = readEnvelope(t, conn, time.Second)
	data = ack["data"].(map[string]any)
	if ack["event_id"] != "ack:u1" || data["command"] != "unsubscribe" ||
		data["ok"] != true {
		t.Fatalf("unsubscribe ack: %v", ack)
	}
	unsub := data["unsubscribed"].([]any)
	if len(unsub) != 2 {
		t.Fatalf("unsubscribed = %v", unsub)
	}
	// Неподписанный чат не получает событий.
	event, _ := json.Marshal(map[string]any{
		"event_id": "evt:1", "type": "message.updated", "ts": "2026-12-20T10:00:00Z",
		"data": map[string]any{"conversation_key": "direct:2"},
	})
	svc.Hub().publishEvent(&Record{Audience: "conversation", Event: event})
	// Повторная подписка возвращает подписку и события снова доходят.
	sendJSON(t, conn, map[string]any{
		"type": "subscribe", "request_id": "s2",
		"conversation_keys": []string{"direct:2"},
	})
	ack = readEnvelope(t, conn, time.Second)
	item = ack["data"].(map[string]any)["subscriptions"].([]any)[0].(map[string]any)
	if item["ok"] != true {
		t.Fatalf("resubscribe: %v", ack)
	}
	svc.Hub().publishEvent(&Record{Audience: "conversation", Event: event})
	frame = readEnvelope(t, conn, time.Second)
	if frame["type"] != "message.updated" || frame["event_id"] != "evt:1" {
		t.Fatalf("delivered after resubscribe: %v", frame)
	}
	svc.Hub().publishEvent(&Record{Audience: "conversation", Event: event})
	frame = readEnvelope(t, conn, time.Second)
	if frame["event_id"] != "evt:1" {
		t.Fatalf("second publish: %v", frame)
	}

	// unsubscribe без ключей → invalid_command.
	sendJSON(t, conn, map[string]any{"type": "unsubscribe", "request_id": "u2"})
	frame = readEnvelope(t, conn, time.Second)
	if frame["data"].(map[string]any)["code"] != "invalid_command" {
		t.Fatalf("empty unsubscribe: %v", frame)
	}
}

func TestWSTypingReadAndEvents(t *testing.T) {
	store := openTestStore(t)
	srv, svc := startWSServer(t, store, nil)

	alice, _ := mustDial(t, srv, dialOpts{token: "ctd_alice"})
	bob, _ := mustDial(t, srv, dialOpts{token: "ctd_bob"})
	probe, _ := mustDial(t, srv, dialOpts{token: "ctd_bob"})

	subscribe := func(conn *websocket.Conn, reqID string, keys ...string) {
		t.Helper()
		sendJSON(t, conn, map[string]any{
			"type": "subscribe", "request_id": reqID, "conversation_keys": keys,
		})
		ack := readEnvelope(t, conn, time.Second)
		if ack["type"] != "ack" || ack["event_id"] != "ack:"+reqID {
			t.Fatalf("subscribe %s: %v", reqID, ack)
		}
		for _, raw := range ack["data"].(map[string]any)["subscriptions"].([]any) {
			item := raw.(map[string]any)
			if item["ok"] != true {
				t.Fatalf("subscribe %s failed: %v", reqID, item)
			}
		}
	}
	subscribe(alice, "sa", "direct:2", "channel:"+testUUID2)
	subscribe(bob, "sb", "direct:1")
	subscribe(probe, "sp", "direct:1")

	// typing direct: ack инициатору, событие собеседнику (в его системе
	// координат conversation_key = direct:<отправитель>).
	sendJSON(t, alice, map[string]any{
		"type": "typing", "conversation_key": "direct:2",
		"active": true, "request_id": "t1",
	})
	ack := readEnvelope(t, alice, time.Second)
	if ack["type"] != "ack" || ack["event_id"] != "ack:t1" ||
		ack["data"].(map[string]any)["command"] != "typing" ||
		ack["data"].(map[string]any)["ok"] != true {
		t.Fatalf("typing ack: %v", ack)
	}
	if _, throttled := ack["data"].(map[string]any)["throttled"]; throttled {
		t.Fatalf("first typing must not be throttled: %v", ack)
	}
	for _, conn := range []*websocket.Conn{bob, probe} {
		ev := readEnvelope(t, conn, time.Second)
		if ev["type"] != "typing" ||
			!strings.HasPrefix(ev["event_id"].(string), "typing:") {
			t.Fatalf("typing event: %v", ev)
		}
		data := ev["data"].(map[string]any)
		if data["conversation_key"] != "direct:1" || data["user_id"] != float64(1) ||
			data["display_name"] != "AliceNick" || data["active"] != true {
			t.Fatalf("typing data: %v", data)
		}
	}

	// Повторный активный typing в пределах секунды троттлится: ack с
	// throttled=true, события нет.
	sendJSON(t, alice, map[string]any{
		"type": "typing", "conversation_key": "direct:2",
		"active": true, "request_id": "t2",
	})
	ack = readEnvelope(t, alice, time.Second)
	data := ack["data"].(map[string]any)
	if ack["event_id"] != "ack:t2" || data["throttled"] != true || data["ok"] != true {
		t.Fatalf("throttled ack: %v", ack)
	}
	expectNoFrame(t, probe, 150*time.Millisecond)
	_ = probe.Close()

	// Через секунду снова доставляется.
	time.Sleep(1100 * time.Millisecond)
	sendJSON(t, alice, map[string]any{
		"type": "typing", "conversation_key": "direct:2",
		"active": true, "request_id": "t3",
	})
	ack = readEnvelope(t, alice, time.Second)
	if _, throttled := ack["data"].(map[string]any)["throttled"]; throttled {
		t.Fatalf("typing after window throttled: %v", ack)
	}
	ev := readEnvelope(t, bob, time.Second)
	if ev["type"] != "typing" || ev["data"].(map[string]any)["active"] != true {
		t.Fatalf("typing after window: %v", ev)
	}

	// active=false не троттлится.
	sendJSON(t, alice, map[string]any{
		"type": "typing", "conversation_key": "direct:2",
		"active": false, "request_id": "t4",
	})
	ack = readEnvelope(t, alice, time.Second)
	if ack["event_id"] != "ack:t4" {
		t.Fatalf("typing false ack: %v", ack)
	}
	ev = readEnvelope(t, bob, time.Second)
	if ev["type"] != "typing" || ev["data"].(map[string]any)["active"] != false {
		t.Fatalf("typing false event: %v", ev)
	}

	// В канале typing запрещён.
	sendJSON(t, alice, map[string]any{
		"type": "typing", "conversation_key": "channel:" + testUUID2,
		"active": true, "request_id": "tc",
	})
	ev = readEnvelope(t, alice, time.Second)
	data = ev["data"].(map[string]any)
	if ev["type"] != "error" || data["code"] != "forbidden" ||
		data["request_id"] != "tc" {
		t.Fatalf("channel typing: %v", ev)
	}

	// muted-участник группы не может слать typing.
	muted, _ := mustDial(t, srv, dialOpts{token: "ctd_dave"})
	subscribe(muted, "sm", "group:"+testUUID1)
	sendJSON(t, muted, map[string]any{
		"type": "typing", "conversation_key": "group:" + testUUID1,
		"active": true, "request_id": "tm",
	})
	ev = readEnvelope(t, muted, time.Second)
	if ev["type"] != "error" || ev["data"].(map[string]any)["code"] != "forbidden" {
		t.Fatalf("muted typing: %v", ev)
	}
	sendJSON(t, muted, map[string]any{
		"type": "typing", "conversation_key": "direct:999",
		"active": true, "request_id": "tmissing",
	})
	ev = readEnvelope(t, muted, time.Second)
	if ev["type"] != "error" || ev["data"].(map[string]any)["code"] != "not_found" {
		t.Fatalf("missing peer typing: %v", ev)
	}

	// read: ack инициатору + событие всем сокетам пользователя.
	sendJSON(t, alice, map[string]any{
		"type": "read", "conversation_key": "direct:2", "request_id": "r1",
	})
	ack = readEnvelope(t, alice, time.Second)
	data = ack["data"].(map[string]any)
	latest := "2026-12-20T08:33:46.911786+00:00|" + testUUID1
	if ack["event_id"] != "ack:r1" || data["command"] != "read" ||
		data["ok"] != true || data["cursor"] != latest ||
		data["read_at"] == "" || data["read_at"] == nil {
		t.Fatalf("read ack: %v", ack)
	}
	ev = readEnvelope(t, alice, time.Second)
	data = ev["data"].(map[string]any)
	if ev["type"] != "read" ||
		ev["event_id"] != "read:direct:2:1:"+latest ||
		data["conversation_key"] != "direct:2" ||
		data["user_id"] != float64(1) || data["cursor"] != latest {
		t.Fatalf("read event: %v", ev)
	}

	// Ошибки read.
	sendJSON(t, alice, map[string]any{"type": "read", "request_id": "r2"})
	ev = readEnvelope(t, alice, time.Second)
	if ev["data"].(map[string]any)["code"] != "invalid_command" {
		t.Fatalf("read without key: %v", ev)
	}
	sendJSON(t, alice, map[string]any{
		"type": "read", "conversation_key": "direct:2",
		"cursor": "garbage", "request_id": "r3",
	})
	ev = readEnvelope(t, alice, time.Second)
	if ev["data"].(map[string]any)["code"] != "invalid_cursor" {
		t.Fatalf("read bad cursor: %v", ev)
	}
	sendJSON(t, alice, map[string]any{
		"type": "read", "conversation_key": "direct:999", "request_id": "r4",
	})
	ev = readEnvelope(t, alice, time.Second)
	data = ev["data"].(map[string]any)
	details, _ := data["details"].(map[string]any)
	if data["code"] != "not_found" || details["conversation_key"] != "direct:999" {
		t.Fatalf("read missing peer: %v", ev)
	}

	// message.deleted доставляется подписчику (с exclude_user_ids).
	deleted, _ := json.Marshal(map[string]any{
		"event_id": "msg:" + testUUID3 + ":deleted",
		"type":     "message.deleted",
		"ts":       "2026-12-20T10:00:00Z",
		"data": map[string]any{
			"conversation_key": "direct:2",
			"message_id":       testUUID3,
		},
	})
	svc.Hub().publishEvent(&Record{
		Audience: "conversation", Event: deleted, ExcludeUserID: 2,
	})
	ev = readEnvelope(t, alice, time.Second)
	if ev["type"] != "message.deleted" ||
		ev["data"].(map[string]any)["message_id"] != testUUID3 {
		t.Fatalf("message.deleted: %v", ev)
	}

	// notification.created доставляется адресно, даже без подписки на чат.
	notice, _ := json.Marshal(map[string]any{
		"event_id": "notification:n1:t",
		"type":     "notification.created",
		"ts":       "2026-12-20T10:00:00Z",
		"data": map[string]any{
			"id": "n1", "type": "message", "conversation_key": "direct:1",
			"title": "Новое сообщение",
		},
	})
	svc.Hub().publishEvent(&Record{
		TargetUserID: 2, Audience: "user", Event: notice,
	})
	ev = readEnvelope(t, bob, time.Second)
	if ev["type"] != "notification.created" || ev["event_id"] != "notification:n1:t" {
		t.Fatalf("notification.created: %v", ev)
	}

	// Доставка message.created помечает чат прочитанным в БД.
	created, _ := json.Marshal(map[string]any{
		"event_id": "msg:" + testUUID3 + ":created",
		"type":     "message.created",
		"ts":       "2026-12-20T10:00:00Z",
		"data": map[string]any{
			"conversation_key": "direct:1",
			"message_id":       testUUID3,
		},
	})
	svc.Hub().publishEvent(&Record{
		TargetUserID: 2, Audience: "user", Event: created,
	})
	ev = readEnvelope(t, bob, time.Second)
	if ev["type"] != "message.created" {
		t.Fatalf("message.created: %v", ev)
	}
	var isRead int
	if err := store.db.QueryRow(
		`SELECT is_read FROM notifications WHERE id = 'n1'`).Scan(&isRead); err != nil {
		t.Fatal(err)
	}
	if isRead != 1 {
		t.Fatalf("notification not marked read on delivery: %d", isRead)
	}
}

func TestWSLimitsAndOversize(t *testing.T) {
	store := openTestStore(t)
	srv, _ := startWSServer(t, store, func(cfg *Config) {
		cfg.MaxCommandsPerSec = 2
		cfg.RateLimitHardClose = 4
		cfg.MaxFrameBytes = 256
	})
	conn, _ := mustDial(t, srv, dialOpts{token: "ctd_alice"})
	for i := 0; i < 2; i++ {
		sendJSON(t, conn, map[string]any{"type": "ping"})
		if pong := readJSONMap(t, conn, time.Second); pong["type"] != "pong" {
			t.Fatalf("pong %d: %v", i, pong)
		}
	}
	for _, reqID := range []string{"p3", "p4"} {
		sendJSON(t, conn, map[string]any{"type": "ping", "request_id": reqID})
		frame := readEnvelope(t, conn, time.Second)
		data := frame["data"].(map[string]any)
		if frame["type"] != "error" || data["code"] != "rate_limited" ||
			data["request_id"] != reqID {
			t.Fatalf("rate limit %s: %v", reqID, frame)
		}
		details, _ := data["details"].(map[string]any)
		if details["limit"] != float64(2) || details["window_seconds"] != float64(1) {
			t.Fatalf("rate limit details: %v", details)
		}
	}
	sendJSON(t, conn, map[string]any{"type": "ping", "request_id": "p5"})
	frame := readEnvelope(t, conn, time.Second)
	if frame["data"].(map[string]any)["code"] != "rate_limited" {
		t.Fatalf("hard close error: %v", frame)
	}
	expectClose(t, conn, 4429, "rate_limited", time.Second)
	_ = conn.Close()

	// Кадр больше MaxFrameBytes → error message_too_big + close 4409.
	big, _ := mustDial(t, srv, dialOpts{token: "ctd_alice"})
	oversized := `{"type":"ping","pad":"` + strings.Repeat("x", 300) + `"}`
	if err := big.WriteMessage(websocket.TextMessage, []byte(oversized)); err != nil {
		t.Fatal(err)
	}
	frame = readEnvelope(t, big, time.Second)
	data := frame["data"].(map[string]any)
	if frame["type"] != "error" || data["code"] != "message_too_big" {
		t.Fatalf("oversize error: %v", frame)
	}
	details, _ := data["details"].(map[string]any)
	if details["limit_bytes"] != float64(256) {
		t.Fatalf("oversize details: %v", details)
	}
	expectClose(t, big, 4409, "message_too_big", time.Second)
}

func TestWSCookieAuthAndOrigin(t *testing.T) {
	var fakeDjango *httptest.Server
	fakeDjango = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		if r.URL.Path != "/internal/ws-auth/" ||
			r.Header.Get("X-Internal-Token") != "test-secret" {
			w.WriteHeader(http.StatusForbidden)
			_, _ = w.Write([]byte(`{"error":{"code":"forbidden","message":"bad internal"}}`))
			return
		}
		var body struct {
			SessionID string `json:"sessionid"`
		}
		_ = json.NewDecoder(r.Body).Decode(&body)
		switch body.SessionID {
		case "good-session":
			_, _ = w.Write([]byte(`{"user_id":1,"display_name":"Alice","is_bot":false}`))
		case "bot-session":
			_, _ = w.Write([]byte(`{"user_id":5,"display_name":"Bot","is_bot":true}`))
		default:
			w.WriteHeader(http.StatusUnauthorized)
			_, _ = w.Write([]byte(`{"error":{"code":"unauthorized","message":"bad session"}}`))
		}
	}))
	t.Cleanup(fakeDjango.Close)

	store := openTestStore(t)
	srv, _ := startWSServer(t, store, func(cfg *Config) {
		cfg.DjangoInternalURL = fakeDjango.URL
		cfg.InternalSecret = "test-secret"
	})
	host := strings.TrimPrefix(srv.URL, "http://")
	origin := "http://" + host

	// Cookie + same-origin → подключение.
	header := http.Header{}
	header.Set("Cookie", "sessionid=good-session")
	conn, resp, err := dialRaw(t, srv, dialOpts{header: header, origin: origin})
	if err != nil {
		body := ""
		if resp != nil {
			raw, _ := io.ReadAll(resp.Body)
			body = string(raw)
		}
		t.Fatalf("cookie dial: %v %s", err, body)
	}
	ready := readEnvelope(t, conn, time.Second)
	if ready["type"] != "session.ready" ||
		ready["data"].(map[string]any)["user_id"] != float64(1) {
		t.Fatalf("cookie ready: %v", ready)
	}
	_ = conn.Close()

	// Cookie + чужой Origin → 403 до апгрейда.
	conn, resp, err = dialRaw(t, srv, dialOpts{header: header, origin: "http://evil.example"})
	if err == nil {
		t.Fatal("cross-origin cookie dial must fail")
	}
	if resp == nil || resp.StatusCode != 403 {
		t.Fatalf("cross-origin status: %v", resp)
	}
	var body map[string]any
	_ = json.NewDecoder(resp.Body).Decode(&body)
	_ = resp.Body.Close()
	if body["error"].(map[string]any)["code"] != "forbidden" {
		t.Fatalf("cross-origin body: %v", body)
	}

	// Неверная cookie → 401 до апгрейда.
	badHeader := http.Header{}
	badHeader.Set("Cookie", "sessionid=bad-session")
	conn, resp, err = dialRaw(t, srv, dialOpts{header: badHeader, origin: origin})
	if err == nil {
		t.Fatal("bad session dial must fail")
	}
	if resp == nil || resp.StatusCode != 401 {
		t.Fatalf("bad session status: %v", resp)
	}
	_ = resp.Body.Close()

	// Сессия бота отклоняется.
	botHeader := http.Header{}
	botHeader.Set("Cookie", "sessionid=bot-session")
	conn, resp, err = dialRaw(t, srv, dialOpts{header: botHeader, origin: origin})
	if err == nil {
		t.Fatal("bot session must be rejected")
	}
	if resp == nil || resp.StatusCode != 401 {
		t.Fatalf("bot session status: %v", resp)
	}
	_ = resp.Body.Close()

	// Токенная авторизация с чужим Origin разрешена (без allowlist).
	conn, _, err = dialRaw(t, srv, dialOpts{
		token: "ctd_alice", origin: "http://evil.example",
	})
	if err != nil {
		t.Fatalf("token dial with origin: %v", err)
	}
	_ = conn.Close()
}

func TestWSBotAndControlDisconnect(t *testing.T) {
	store := openTestStore(t)
	srv, svc := startWSServer(t, store, nil)

	bot, ready := mustDial(t, srv, dialOpts{token: "ct_botkey"})
	data := ready["data"].(map[string]any)
	if data["is_bot"] != true || data["user_id"] != float64(5) {
		t.Fatalf("bot ready: %v", ready)
	}

	bob, _ := mustDial(t, srv, dialOpts{token: "ctd_bob"})
	svc.Hub().publishEvent(&Record{Control: &Control{
		Action:    "disconnect",
		TokenHash: hashToken("ctd_bob"),
		Code:      4401,
		Reason:    "token_revoked",
	}})
	expectClose(t, bob, 4401, "token_revoked", time.Second)

	// Соединение бота не затронуто отключением чужого токена.
	sendJSON(t, bot, map[string]any{"type": "ping"})
	if pong := readJSONMap(t, bot, time.Second); pong["type"] != "pong" {
		t.Fatalf("bot ping: %v", pong)
	}

	// Отключение по user_id (ротация/удаление бота).
	svc.Hub().publishEvent(&Record{Control: &Control{
		Action: "disconnect",
		UserID: 5,
		Code:   4401,
		Reason: "bot_key_rotated",
	}})
	expectClose(t, bot, 4401, "bot_key_rotated", time.Second)
}

func TestWSConfigLoad(t *testing.T) {
	t.Setenv("WS_ADDR", "")
	t.Setenv("WS_ENV_FILE", "nonexistent-file.env")
	t.Setenv("WS_MAX_SUBSCRIPTIONS", "7")
	t.Setenv("WS_MAX_FRAME_BYTES", "1024")
	t.Setenv("WS_MAX_COMMANDS_PER_SECOND", "3")
	t.Setenv("WS_RATE_LIMIT_HARD_CLOSE", "1")
	t.Setenv("WS_ALLOWED_ORIGINS", "https://a.example, https://b.example ")
	cfg, err := LoadConfig()
	if err != nil {
		t.Fatal(err)
	}
	if cfg.Addr != "127.0.0.1:8081" || cfg.MaxSubscriptions != 7 ||
		cfg.MaxFrameBytes != 1024 || cfg.ReadLimitBytes != 1024*16 ||
		cfg.MaxCommandsPerSec != 3 || cfg.RateLimitHardClose != 6 ||
		len(cfg.AllowedOrigins) != 2 || cfg.AllowedOrigins[1] != "https://b.example" {
		t.Fatalf("config: %+v", cfg)
	}
	if cfg.RedisURL == "" || cfg.DjangoInternalURL == "" {
		t.Fatalf("defaults: %+v", cfg)
	}
	_ = fmt.Sprint(cfg)
}

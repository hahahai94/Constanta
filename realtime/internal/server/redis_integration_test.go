package server

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"log"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"testing"
	"time"
)

// TestRESTSendPublishesToRedisAndWSReceives exercises the live REST -> Redis
// pub/sub -> WS delivery path and the control-channel disconnect command.
func TestRESTSendPublishesToRedisAndWSReceives(t *testing.T) {
	url := strings.TrimSpace(os.Getenv("TEST_WS_REDIS_URL"))
	if url == "" {
		url = "redis://127.0.0.1:6379/11"
	}

	store := prepareRESTTestStore(t)
	cfg := Config{
		MediaRoot:          t.TempDir(),
		MaxMessageLength:   2000,
		MaxUploadBytes:     10 * 1024 * 1024,
		WSEventsEnabled:    true,
		WSEventLogMax:      50,
		WSEventLogTTL:      60,
		RedisURL:           url,
		MaxSubscriptions:   50,
		MaxFrameBytes:      64 * 1024,
		Heartbeat:          25 * time.Second,
		PongTimeout:        60 * time.Second,
		RevalidateInterval: 10 * time.Second,
		MaxCommandsPerSec:  20,
		RateLimitHardClose: 50,
		SendQueueSize:      64,
	}
	logger := log.New(io.Discard, "", 0)
	svc := NewService(cfg, store, logger)
	t.Cleanup(func() {
		svc.Hub().CloseAll(1001, "test_cleanup")
		svc.Hub().Close()
	})

	rdb := svc.Hub().Redis()
	if rdb == nil {
		t.Fatal("hub redis client is nil")
	}
	ctx := context.Background()
	if err := rdb.Ping(ctx).Err(); err != nil {
		t.Skipf("redis %s unavailable: %v", url, err)
	}
	t.Cleanup(func() {
		_ = rdb.Del(ctx,
			logKey(1, "direct:2"), logKey(2, "direct:1"),
			logKey(1, "direct:1"), logKey(2, "direct:2"),
		).Err()
	})

	subCtx, cancel := context.WithCancel(ctx)
	subDone := make(chan struct{})
	go func() {
		svc.Hub().RunRedisSubscriber(subCtx)
		close(subDone)
	}()
	t.Cleanup(func() {
		cancel()
		select {
		case <-subDone:
		case <-time.After(2 * time.Second):
		}
	})

	deadline := time.Now().Add(3 * time.Second)
	for {
		counts, err := rdb.PubSubNumSub(ctx, EventsChannel).Result()
		if err == nil && counts[EventsChannel] >= 1 {
			break
		}
		if time.Now().After(deadline) {
			t.Fatalf("redis subscriber did not attach to %s: counts=%v err=%v", EventsChannel, counts, err)
		}
		time.Sleep(25 * time.Millisecond)
	}

	srv := httptest.NewServer(svc.Handler())
	t.Cleanup(srv.Close)

	bob, _ := mustDial(t, srv, dialOpts{token: tokenBob})
	sendJSON(t, bob, map[string]any{
		"type":              "subscribe",
		"request_id":        "redis-sub",
		"conversation_keys": []string{"direct:1"},
	})
	ack := readEnvelope(t, bob, 2*time.Second)
	if ack["type"] != "ack" || ack["event_id"] != "ack:redis-sub" {
		t.Fatalf("subscribe ack: %v", ack)
	}
	subs := ack["data"].(map[string]any)["subscriptions"].([]any)
	if len(subs) != 1 || subs[0].(map[string]any)["ok"] != true {
		t.Fatalf("subscribe result: %v", ack)
	}

	body, _ := json.Marshal(map[string]any{
		"conversation_key": "direct:2",
		"content":          "redis hello",
		"client_key":       "redis-ws-route-1",
	})
	req, err := http.NewRequest(http.MethodPost, srv.URL+"/api/v1/messages/", bytes.NewReader(body))
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set("Authorization", "Bearer "+tokenAlice)
	req.Header.Set("Content-Type", "application/json")
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("POST /messages/: %v", err)
	}
	respBody := restCheckResponse(t, resp)
	if resp.StatusCode != http.StatusCreated {
		t.Fatalf("POST /messages/: status=%d body=%v", resp.StatusCode, respBody)
	}
	messageID, _ := respBody["message_id"].(string)
	if messageID == "" {
		t.Fatalf("missing message_id: %v", respBody)
	}

	created := readType(t, bob, "message.created", 3*time.Second)
	data := created["data"].(map[string]any)
	if data["conversation_key"] != "direct:1" {
		t.Fatalf("conversation_key = %v", data["conversation_key"])
	}
	if data["message_id"] != messageID {
		t.Fatalf("message_id = %v, want %s", data["message_id"], messageID)
	}
	msg := data["message"].(map[string]any)
	if msg["content"] != "redis hello" {
		t.Fatalf("content = %v", msg["content"])
	}

	control, err := json.Marshal(Record{Control: &Control{
		Action:    "disconnect",
		TokenHash: hashToken(tokenBob),
		Code:      4401,
		Reason:    "token_revoked",
	}})
	if err != nil {
		t.Fatal(err)
	}
	if err := rdb.Publish(ctx, EventsChannel, control).Err(); err != nil {
		t.Fatalf("publish control: %v", err)
	}
	expectClose(t, bob, 4401, "token_revoked", 3*time.Second)
}

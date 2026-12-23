package server

import (
	"bytes"
	"encoding/json"
	"image"
	"image/color"
	"image/png"
	"io"
	"log"
	"mime/multipart"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
	"time"
)

const (
	tokenAlice = "ctd_alice"
	tokenBob   = "ctd_bob"
	tokenDave  = "ctd_dave"
)

type restTestEnv struct {
	store     *Store
	server    *httptest.Server
	mediaRoot string
}

func newRESTTestEnv(t *testing.T) *restTestEnv {
	t.Helper()
	store := prepareRESTTestStore(t)
	mediaRoot := t.TempDir()
	cfg := Config{
		MediaRoot:        mediaRoot,
		MaxMessageLength: 2000,
		MaxUploadBytes:   10 * 1024 * 1024,
		WSEventsEnabled:  false,
	}
	handler := newRestHandler(cfg, store, nil, log.New(io.Discard, "", 0))
	srv := httptest.NewServer(handler)
	t.Cleanup(srv.Close)
	return &restTestEnv{store: store, server: srv, mediaRoot: mediaRoot}
}

// prepareRESTTestStore creates the schema/data expected by REST handlers.
func prepareRESTTestStore(t *testing.T) *Store {
	t.Helper()
	store := openTestStore(t)
	exec := func(query string, args ...any) {
		t.Helper()
		if _, err := store.db.Exec(query, args...); err != nil {
			t.Fatalf("exec %q: %v", query, err)
		}
	}
	for _, stmt := range []string{
		`ALTER TABLE users ADD COLUMN avatar TEXT NULL`,
		`ALTER TABLE users ADD COLUMN bio TEXT NULL`,
		`ALTER TABLE users ADD COLUMN last_seen TEXT NULL`,
		`ALTER TABLE users ADD COLUMN date_joined TEXT NOT NULL DEFAULT '2026-12-20 08:00:00'`,
		`ALTER TABLE users ADD COLUMN bot_owner_id INTEGER NULL`,
		`ALTER TABLE users ADD COLUMN first_name TEXT NOT NULL DEFAULT ''`,
		`ALTER TABLE users ADD COLUMN last_name TEXT NOT NULL DEFAULT ''`,
		`ALTER TABLE users ADD COLUMN email TEXT NOT NULL DEFAULT ''`,
		`ALTER TABLE users ADD COLUMN is_staff INTEGER NOT NULL DEFAULT 0`,
		`ALTER TABLE users ADD COLUMN is_superuser INTEGER NOT NULL DEFAULT 0`,
		`ALTER TABLE users ADD COLUMN last_login TEXT NULL`,
		`ALTER TABLE users ADD COLUMN ban_reason TEXT NOT NULL DEFAULT 'Нарушение правил'`,
		`ALTER TABLE users ADD COLUMN banned_by_id INTEGER NULL`,
		`UPDATE users SET password = 'pbkdf2_sha256$260000$salt123$Cb4c4R0WYL7AlL1ZHklpAZ3i92a+PINHHeASy+1hjWs='
			WHERE id = 1`,
		`CREATE TABLE direct_conversations (
			id INTEGER PRIMARY KEY AUTOINCREMENT,
			last_at TEXT NOT NULL,
			last_message_id TEXT NOT NULL,
			user_high_id INTEGER NOT NULL,
			user_low_id INTEGER NOT NULL,
			UNIQUE (user_low_id, user_high_id)
		)`,
		`CREATE TABLE message_client_requests (
			id INTEGER PRIMARY KEY AUTOINCREMENT,
			client_key TEXT NOT NULL,
			created_at TEXT NOT NULL,
			message_id TEXT NOT NULL,
			user_id INTEGER NOT NULL,
			UNIQUE (user_id, client_key)
		)`,
		`DELETE FROM messages`,
		`DELETE FROM notifications`,
		`UPDATE device_tokens
			SET scopes = '["profile:read","devices:manage","bots:manage","messages:read","messages:write","notifications:read","groups:read","groups:manage","channels:read","channels:manage"]'
			WHERE id IN ('d1', 'd5', 'd6')`,
	} {
		exec(stmt)
	}
	return store
}

func restCheckResponse(t *testing.T, resp *http.Response) map[string]any {
	t.Helper()
	defer resp.Body.Close()
	if got := resp.Header.Get("Cache-Control"); got != "no-store" {
		t.Fatalf("Cache-Control = %q, want no-store", got)
	}
	if ct := resp.Header.Get("Content-Type"); !strings.HasPrefix(ct, "application/json") {
		t.Fatalf("Content-Type = %q, want application/json", ct)
	}
	raw, err := io.ReadAll(resp.Body)
	if err != nil {
		t.Fatalf("read body: %v", err)
	}
	var body map[string]any
	if err := json.Unmarshal(raw, &body); err != nil {
		t.Fatalf("decode response %q: %v", raw, err)
	}
	return body
}

func (e *restTestEnv) doJSON(t *testing.T, method, path, token string, payload any) (int, map[string]any) {
	t.Helper()
	var reader io.Reader
	if payload != nil {
		raw, err := json.Marshal(payload)
		if err != nil {
			t.Fatalf("marshal payload: %v", err)
		}
		reader = bytes.NewReader(raw)
	}
	req, err := http.NewRequest(method, e.server.URL+path, reader)
	if err != nil {
		t.Fatalf("new request: %v", err)
	}
	if payload != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	if token != "" {
		req.Header.Set("Authorization", "Bearer "+token)
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("%s %s: %v", method, path, err)
	}
	body := restCheckResponse(t, resp)
	return resp.StatusCode, body
}

func (e *restTestEnv) doMultipart(t *testing.T, path, token string, fields map[string]string, fileField, filename string, data []byte) (int, map[string]any) {
	t.Helper()
	var buf bytes.Buffer
	writer := multipart.NewWriter(&buf)
	for key, value := range fields {
		if err := writer.WriteField(key, value); err != nil {
			t.Fatalf("write field %s: %v", key, err)
		}
	}
	if fileField != "" {
		part, err := writer.CreateFormFile(fileField, filename)
		if err != nil {
			t.Fatalf("create file part: %v", err)
		}
		if _, err := part.Write(data); err != nil {
			t.Fatalf("write file part: %v", err)
		}
	}
	if err := writer.Close(); err != nil {
		t.Fatalf("close multipart writer: %v", err)
	}
	req, err := http.NewRequest(http.MethodPost, e.server.URL+path, &buf)
	if err != nil {
		t.Fatalf("new request: %v", err)
	}
	req.Header.Set("Content-Type", writer.FormDataContentType())
	if token != "" {
		req.Header.Set("Authorization", "Bearer "+token)
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("POST %s: %v", path, err)
	}
	body := restCheckResponse(t, resp)
	return resp.StatusCode, body
}

func wantStatus(t *testing.T, got, want int, body map[string]any) {
	t.Helper()
	if got != want {
		t.Fatalf("status = %d, want %d (body=%v)", got, want, body)
	}
}

func errorCode(t *testing.T, body map[string]any) string {
	t.Helper()
	errObj, ok := body["error"].(map[string]any)
	if !ok {
		t.Fatalf("missing error object: %v", body)
	}
	if _, ok := errObj["details"]; !ok {
		t.Fatalf("error.details missing: %v", errObj)
	}
	code, _ := errObj["code"].(string)
	if code == "" {
		t.Fatalf("error.code empty: %v", errObj)
	}
	return code
}

func messageIDFromResponse(t *testing.T, body map[string]any) string {
	t.Helper()
	id, _ := body["message_id"].(string)
	if id == "" {
		t.Fatalf("message_id missing: %v", body)
	}
	return id
}

func TestRESTSendDirectReplayAndConflict(t *testing.T) {
	env := newRESTTestEnv(t)
	status, body := env.doJSON(t, http.MethodPost, "/api/v1/messages/", tokenAlice, map[string]any{
		"conversation_key": "direct:2",
		"content":          "hello bob",
		"client_key":       "client-key-0001",
	})
	wantStatus(t, status, http.StatusCreated, body)
	if replayed, _ := body["replayed"].(bool); replayed {
		t.Fatalf("first send marked replayed: %v", body)
	}
	msgID := messageIDFromResponse(t, body)
	if body["conversation_key"] != "direct:2" {
		t.Fatalf("conversation_key = %v", body["conversation_key"])
	}
	if cursor, _ := body["cursor"].(string); cursor == "" {
		t.Fatalf("cursor missing: %v", body)
	}
	if body["event_id"] != "msg:"+msgID+":created" {
		t.Fatalf("event_id = %v", body["event_id"])
	}
	msg, _ := body["message"].(map[string]any)
	if msg["content"] != "hello bob" {
		t.Fatalf("message content = %v", msg["content"])
	}
	sender, _ := msg["sender"].(map[string]any)
	if sender["username"] != "alice" {
		t.Fatalf("sender = %v", sender)
	}

	msgHex := uuidHex(msgID)
	var storedHex string
	if err := env.store.db.QueryRow(`SELECT id FROM messages`).Scan(&storedHex); err != nil {
		t.Fatalf("load message: %v", err)
	}
	if storedHex != msgHex {
		t.Fatalf("stored id = %q, want %q", storedHex, msgHex)
	}
	var lowID, highID int64
	var lastMessageID string
	if err := env.store.db.QueryRow(`SELECT user_low_id, user_high_id, last_message_id FROM direct_conversations`).
		Scan(&lowID, &highID, &lastMessageID); err != nil {
		t.Fatalf("load direct index: %v", err)
	}
	if lowID != 1 || highID != 2 || !uuidHexEqual(lastMessageID, msgHex) {
		t.Fatalf("direct index = (%d,%d,%q), want (1,2,%q)", lowID, highID, lastMessageID, msgHex)
	}

	var noteType, noteKey, related string
	var unreadCount int64
	if err := env.store.db.QueryRow(`SELECT notification_type, conversation_key, unread_count, related_message_id
		FROM notifications WHERE user_id = 2`).Scan(&noteType, &noteKey, &unreadCount, &related); err != nil {
		t.Fatalf("load notification: %v", err)
	}
	if noteType != "message" || noteKey != "direct:1" || unreadCount != 1 || !uuidHexEqual(related, msgHex) {
		t.Fatalf("notification = (%q,%q,%d,%q)", noteType, noteKey, unreadCount, related)
	}

	// Повтор с тем же client_key возвращает сохранённое сообщение.
	status, replayBody := env.doJSON(t, http.MethodPost, "/api/v1/messages/", tokenAlice, map[string]any{
		"conversation_key": "direct:2",
		"content":          "hello bob",
		"client_key":       "client-key-0001",
	})
	wantStatus(t, status, http.StatusOK, replayBody)
	if replayed, _ := replayBody["replayed"].(bool); !replayed {
		t.Fatalf("replay not marked replayed: %v", replayBody)
	}
	if messageIDFromResponse(t, replayBody) != msgID {
		t.Fatalf("replay message_id changed: %v", replayBody)
	}
	var messageCount, notificationCount int
	if err := env.store.db.QueryRow(`SELECT COUNT(*) FROM messages`).Scan(&messageCount); err != nil {
		t.Fatal(err)
	}
	if err := env.store.db.QueryRow(`SELECT COUNT(*) FROM notifications`).Scan(&notificationCount); err != nil {
		t.Fatal(err)
	}
	if messageCount != 1 || notificationCount != 1 {
		t.Fatalf("replay duplicated rows: messages=%d notifications=%d", messageCount, notificationCount)
	}

	// Тот же client_key в другом чате — конфликт.
	status, conflictBody := env.doJSON(t, http.MethodPost, "/api/v1/messages/", tokenAlice, map[string]any{
		"conversation_key": "group:" + testUUID1,
		"content":          "other chat",
		"client_key":       "client-key-0001",
	})
	wantStatus(t, status, http.StatusConflict, conflictBody)
	if code := errorCode(t, conflictBody); code != "client_key_conflict" {
		t.Fatalf("code = %q, want client_key_conflict", code)
	}

	status, invalidKey := env.doJSON(t, http.MethodPost, "/api/v1/messages/", tokenAlice, map[string]any{
		"conversation_key": "direct:2",
		"content":          "short key",
		"client_key":       "short",
	})
	wantStatus(t, status, http.StatusBadRequest, invalidKey)
	if code := errorCode(t, invalidKey); code != "invalid_client_key" {
		t.Fatalf("code = %q, want invalid_client_key", code)
	}

	status, emptyBody := env.doJSON(t, http.MethodPost, "/api/v1/messages/", tokenAlice, map[string]any{
		"conversation_key": "direct:2",
		"content":          "   ",
	})
	wantStatus(t, status, http.StatusBadRequest, emptyBody)
	if code := errorCode(t, emptyBody); code != "empty_message" {
		t.Fatalf("code = %q, want empty_message", code)
	}

	tooLong := strings.Repeat("я", 2001)
	status, longBody := env.doJSON(t, http.MethodPost, "/api/v1/messages/", tokenAlice, map[string]any{
		"conversation_key": "direct:2",
		"content":          tooLong,
	})
	wantStatus(t, status, http.StatusBadRequest, longBody)
	if code := errorCode(t, longBody); code != "message_too_long" {
		t.Fatalf("code = %q, want message_too_long", code)
	}
}

func TestRESTSendGroupMentionsAndPermissions(t *testing.T) {
	env := newRESTTestEnv(t)
	groupKey := "group:" + testUUID1
	status, body := env.doJSON(t, http.MethodPost, "/api/v1/messages/", tokenAlice, map[string]any{
		"conversation_key": groupKey,
		"content":          "@all attention @bob",
		"client_key":       "group-key-0001",
	})
	wantStatus(t, status, http.StatusCreated, body)
	msgID := messageIDFromResponse(t, body)
	msgHex := uuidHex(msgID)

	msg, _ := body["message"].(map[string]any)
	mentions := []int64{}
	rawMentions, _ := msg["mentions"].([]any)
	for _, item := range rawMentions {
		f, ok := item.(float64)
		if !ok {
			t.Fatalf("mention not numeric: %v", item)
		}
		mentions = append(mentions, int64(f))
	}
	wantMentions := []int64{1, 2, 3, 4}
	if !reflect.DeepEqual(mentions, wantMentions) {
		t.Fatalf("mentions = %v, want %v", mentions, wantMentions)
	}

	var storedMentions string
	if err := env.store.db.QueryRow(`SELECT mentions FROM messages WHERE id = ?`, msgHex).Scan(&storedMentions); err != nil {
		t.Fatalf("load mentions: %v", err)
	}
	if storedMentions != "[1,2,3,4]" {
		t.Fatalf("stored mentions = %q", storedMentions)
	}

	var mentionCount, messageCount int
	if err := env.store.db.QueryRow(`SELECT COUNT(*) FROM notifications
		WHERE notification_type = 'mention' AND related_message_id = ?`, msgHex).Scan(&mentionCount); err != nil {
		t.Fatal(err)
	}
	if err := env.store.db.QueryRow(`SELECT COUNT(*) FROM notifications
		WHERE notification_type = 'message' AND related_message_id = ?`, msgHex).Scan(&messageCount); err != nil {
		t.Fatal(err)
	}
	if mentionCount != 3 || messageCount != 3 {
		t.Fatalf("mention notifications=%d message notifications=%d, want 3/3", mentionCount, messageCount)
	}
	var noteTitle, noteText, noteURL, noteKey string
	if err := env.store.db.QueryRow(`SELECT title, message, url, conversation_key FROM notifications
		WHERE user_id = 2 AND notification_type = 'mention'`).
		Scan(&noteTitle, &noteText, &noteURL, &noteKey); err != nil {
		t.Fatalf("load mention notification: %v", err)
	}
	if noteTitle != "Упоминание" {
		t.Fatalf("mention title = %q", noteTitle)
	}
	if !strings.Contains(noteText, "alice упомянул вас: @all attention @bob") {
		t.Fatalf("mention text = %q", noteText)
	}
	if noteURL != "/group/"+testUUID1+"/" || noteKey != groupKey {
		t.Fatalf("mention url/key = (%q,%q)", noteURL, noteKey)
	}

	// Заглушённый участник не может писать в группу.
	status, mutedBody := env.doJSON(t, http.MethodPost, "/api/v1/messages/", tokenDave, map[string]any{
		"conversation_key": groupKey,
		"content":          "muted write",
		"client_key":       "group-key-muted",
	})
	wantStatus(t, status, http.StatusForbidden, mutedBody)
	if code := errorCode(t, mutedBody); code != "forbidden" {
		t.Fatalf("code = %q, want forbidden", code)
	}

	// Админ без права delete_messages не может удалить чужое сообщение.
	status, deniedBody := env.doJSON(t, http.MethodDelete, "/api/v1/messages/"+msgID+"/", tokenBob, nil)
	wantStatus(t, status, http.StatusForbidden, deniedBody)
	if code := errorCode(t, deniedBody); code != "forbidden" {
		t.Fatalf("code = %q, want forbidden", code)
	}

	// Автор удаляет своё сообщение; уведомления корректируются.
	status, delBody := env.doJSON(t, http.MethodDelete, "/api/v1/messages/"+msgID+"/", tokenAlice, nil)
	wantStatus(t, status, http.StatusOK, delBody)
	if deleted, _ := delBody["deleted"].(bool); !deleted {
		t.Fatalf("delete response = %v", delBody)
	}
	if delBody["message_id"] != msgID {
		t.Fatalf("delete message_id = %v", delBody["message_id"])
	}
	var isDeleted int
	if err := env.store.db.QueryRow(`SELECT is_deleted FROM messages WHERE id = ?`, msgHex).Scan(&isDeleted); err != nil {
		t.Fatal(err)
	}
	if isDeleted != 1 {
		t.Fatalf("message not marked deleted: %d", isDeleted)
	}
}

func TestRESTDirectDeleteAdjustsNotificationsAndIndex(t *testing.T) {
	env := newRESTTestEnv(t)
	send := func(content, clientKey string) string {
		t.Helper()
		status, body := env.doJSON(t, http.MethodPost, "/api/v1/messages/", tokenAlice, map[string]any{
			"conversation_key": "direct:2",
			"content":          content,
			"client_key":       clientKey,
		})
		wantStatus(t, status, http.StatusCreated, body)
		return messageIDFromResponse(t, body)
	}
	firstID := send("first", "direct-key-0001")
	secondID := send("second", "direct-key-0002")

	var lastMessageID string
	if err := env.store.db.QueryRow(`SELECT last_message_id FROM direct_conversations
		WHERE user_low_id = 1 AND user_high_id = 2`).Scan(&lastMessageID); err != nil {
		t.Fatalf("load direct index: %v", err)
	}
	if !uuidHexEqual(lastMessageID, secondID) {
		t.Fatalf("direct index after send = %q, want %q", lastMessageID, uuidHex(secondID))
	}
	var unreadCount int64
	var related string
	if err := env.store.db.QueryRow(`SELECT unread_count, related_message_id FROM notifications WHERE user_id = 2`).
		Scan(&unreadCount, &related); err != nil {
		t.Fatalf("load notification: %v", err)
	}
	if unreadCount != 2 || !uuidHexEqual(related, secondID) {
		t.Fatalf("notification before delete = (%d,%q)", unreadCount, related)
	}

	// Собеседник не может удалить чужое личное сообщение.
	status, denied := env.doJSON(t, http.MethodDelete, "/api/v1/messages/"+firstID+"/", tokenBob, nil)
	wantStatus(t, status, http.StatusForbidden, denied)

	status, delBody := env.doJSON(t, http.MethodDelete, "/api/v1/messages/"+secondID+"/", tokenAlice, nil)
	wantStatus(t, status, http.StatusOK, delBody)

	var noteText string
	if err := env.store.db.QueryRow(`SELECT unread_count, related_message_id, message FROM notifications WHERE user_id = 2`).
		Scan(&unreadCount, &related, &noteText); err != nil {
		t.Fatalf("load notification after delete: %v", err)
	}
	if unreadCount != 1 || !uuidHexEqual(related, firstID) {
		t.Fatalf("notification after delete = (%d,%q), want (1,%q)", unreadCount, related, uuidHex(firstID))
	}
	if noteText != "alice: first" {
		t.Fatalf("notification text after delete = %q", noteText)
	}
	if err := env.store.db.QueryRow(`SELECT last_message_id FROM direct_conversations
		WHERE user_low_id = 1 AND user_high_id = 2`).Scan(&lastMessageID); err != nil {
		t.Fatalf("load direct index after delete: %v", err)
	}
	if !uuidHexEqual(lastMessageID, firstID) {
		t.Fatalf("direct index after delete = %q, want %q", lastMessageID, uuidHex(firstID))
	}

	status, delBody = env.doJSON(t, http.MethodDelete, "/api/v1/messages/"+firstID+"/", tokenAlice, nil)
	wantStatus(t, status, http.StatusOK, delBody)

	var isRead int
	var slot *string
	if err := env.store.db.QueryRow(`SELECT unread_count, is_read, unread_slot, related_message_id
		FROM notifications WHERE user_id = 2`).Scan(&unreadCount, &isRead, &slot, &related); err != nil {
		t.Fatalf("load notification after last delete: %v", err)
	}
	if unreadCount != 0 || isRead != 1 || slot != nil {
		t.Fatalf("notification after last delete = (count=%d read=%d slot=%v)", unreadCount, isRead, slot)
	}
	if !uuidHexEqual(related, firstID) {
		t.Fatalf("empty-chat notification should keep last related id: %q", related)
	}
	var directCount int
	if err := env.store.db.QueryRow(`SELECT COUNT(*) FROM direct_conversations
		WHERE user_low_id = 1 AND user_high_id = 2`).Scan(&directCount); err != nil {
		t.Fatal(err)
	}
	if directCount != 0 {
		t.Fatalf("direct index not removed after last message delete: count=%d", directCount)
	}
}

func TestRESTSyncHistoryAndNotificationsPoll(t *testing.T) {
	env := newRESTTestEnv(t)
	var cursors []string
	for i, content := range []string{"m1", "m2", "m3"} {
		status, body := env.doJSON(t, http.MethodPost, "/api/v1/messages/", tokenAlice, map[string]any{
			"conversation_key": "direct:2",
			"content":          content,
			"client_key":       "sync-key-000" + string(rune('1'+i)),
		})
		wantStatus(t, status, http.StatusCreated, body)
		cursor, _ := body["cursor"].(string)
		if cursor == "" {
			t.Fatalf("missing cursor for %s: %v", content, body)
		}
		cursors = append(cursors, cursor)
	}

	syncPath := func(after string, limit int) string {
		values := url.Values{}
		values.Set("conversation_key", "direct:2")
		values.Set("limit", "1")
		if after != "" {
			values.Set("after", after)
		}
		return "/api/v1/messages/sync/?" + values.Encode()
	}
	status, body := env.doJSON(t, http.MethodGet, syncPath(cursors[0], 1), tokenAlice, nil)
	wantStatus(t, status, http.StatusOK, body)
	if body["has_more"] != true {
		t.Fatalf("sync has_more = %v, want true", body["has_more"])
	}
	if body["cursor"] != cursors[1] {
		t.Fatalf("sync cursor = %v, want %q", body["cursor"], cursors[1])
	}
	items, _ := body["messages"].([]any)
	if len(items) != 1 {
		t.Fatalf("sync messages len = %d", len(items))
	}
	if item, _ := items[0].(map[string]any); item["content"] != "m2" {
		t.Fatalf("sync message = %v", items[0])
	}

	status, body = env.doJSON(t, http.MethodGet, syncPath(cursors[1], 1), tokenAlice, nil)
	wantStatus(t, status, http.StatusOK, body)
	if body["has_more"] != false {
		t.Fatalf("sync tail has_more = %v", body["has_more"])
	}
	if body["cursor"] != cursors[2] {
		t.Fatalf("sync tail cursor = %v, want %q", body["cursor"], cursors[2])
	}

	historyValues := url.Values{}
	historyValues.Set("conversation_key", "direct:2")
	historyValues.Set("limit", "2")
	status, body = env.doJSON(t, http.MethodGet, "/api/v1/messages/history/?"+historyValues.Encode(), tokenAlice, nil)
	wantStatus(t, status, http.StatusOK, body)
	if body["has_earlier"] != true {
		t.Fatalf("history has_earlier = %v", body["has_earlier"])
	}
	if body["earlier_cursor"] != cursors[1] {
		t.Fatalf("earlier_cursor = %v, want %q", body["earlier_cursor"], cursors[1])
	}
	if body["latest_cursor"] != cursors[2] {
		t.Fatalf("latest_cursor = %v, want %q", body["latest_cursor"], cursors[2])
	}
	items, _ = body["messages"].([]any)
	if len(items) != 2 {
		t.Fatalf("history messages len = %d", len(items))
	}
	first, _ := items[0].(map[string]any)
	second, _ := items[1].(map[string]any)
	if first["content"] != "m2" || second["content"] != "m3" {
		t.Fatalf("history contents = %v, %v", first["content"], second["content"])
	}

	beforeValues := url.Values{}
	beforeValues.Set("conversation_key", "direct:2")
	beforeValues.Set("limit", "2")
	beforeValues.Set("before", cursors[1])
	status, body = env.doJSON(t, http.MethodGet, "/api/v1/messages/history/?"+beforeValues.Encode(), tokenAlice, nil)
	wantStatus(t, status, http.StatusOK, body)
	if body["has_earlier"] != false {
		t.Fatalf("history before has_earlier = %v", body["has_earlier"])
	}
	items, _ = body["messages"].([]any)
	if len(items) != 1 {
		t.Fatalf("history before messages len = %d", len(items))
	}
	if item, _ := items[0].(map[string]any); item["content"] != "m1" {
		t.Fatalf("history before content = %v", item["content"])
	}

	status, pollBody := env.doJSON(t, http.MethodGet, "/api/v1/notifications/poll/", tokenBob, nil)
	wantStatus(t, status, http.StatusOK, pollBody)
	if events, _ := pollBody["events"].([]any); len(events) != 0 {
		t.Fatalf("poll without since events = %v", pollBody["events"])
	}
	if pollBody["unread_messages_count"] != float64(3) {
		t.Fatalf("unread_messages_count = %v, want 3", pollBody["unread_messages_count"])
	}
	if pollBody["unread_groups_count"] != float64(0) {
		t.Fatalf("unread_groups_count = %v, want 0", pollBody["unread_groups_count"])
	}
	if pollBody["unread_channels_count"] != float64(0) {
		t.Fatalf("unread_channels_count = %v, want 0", pollBody["unread_channels_count"])
	}
	if pollBody["unread_notifications_count"] != float64(1) {
		t.Fatalf("unread_notifications_count = %v, want 1", pollBody["unread_notifications_count"])
	}
	if pollCursor, _ := pollBody["cursor"].(string); pollCursor == "" {
		t.Fatalf("poll cursor empty: %v", pollBody)
	}

	status, readAll := env.doJSON(t, http.MethodPost, "/api/v1/notifications/read-all/", tokenBob, map[string]any{})
	wantStatus(t, status, http.StatusOK, readAll)
	if readAll["notifications_updated"] != float64(1) {
		t.Fatalf("notifications_updated = %v, want 1", readAll["notifications_updated"])
	}
	if readAll["messages_updated"] != float64(3) {
		t.Fatalf("messages_updated = %v, want 3", readAll["messages_updated"])
	}
	var unreadNotes, unreadMessages int
	if err := env.store.db.QueryRow(`SELECT COUNT(*) FROM notifications WHERE user_id = 2 AND is_read = 0`).Scan(&unreadNotes); err != nil {
		t.Fatal(err)
	}
	if err := env.store.db.QueryRow(`SELECT COUNT(*) FROM messages WHERE receiver_id = 2 AND is_read = 0`).Scan(&unreadMessages); err != nil {
		t.Fatal(err)
	}
	if unreadNotes != 0 || unreadMessages != 0 {
		t.Fatalf("read-all left unread notifications=%d messages=%d", unreadNotes, unreadMessages)
	}
}

func TestRESTRateLimiterWindowAndRules(t *testing.T) {
	limiter := newRateLimiter()
	base := time.Date(2026, 12, 23, 12, 0, 0, 0, time.UTC)
	for i := 0; i < 3; i++ {
		if !limiter.allow("k", 3, time.Minute, base.Add(time.Duration(i)*time.Second)) {
			t.Fatalf("request %d unexpectedly limited", i+1)
		}
	}
	if limiter.allow("k", 3, time.Minute, base.Add(3*time.Second)) {
		t.Fatalf("4th request in window was allowed")
	}
	if !limiter.allow("k", 3, time.Minute, base.Add(time.Minute)) {
		t.Fatalf("request after window expiry was limited")
	}
	if !limiter.allow("other", 1, time.Minute, base.Add(time.Minute)) {
		t.Fatalf("separate key was limited")
	}

	for _, route := range []nativeRoute{
		routeMe, routeUsers, routeConversations, routeMessagesCreate,
		routeMessagesSync, routeMessagesHistory, routeMessageDelete,
		routeNotificationsPoll, routeNotificationsReadAll,
		routeGroups, routeGroupDetail, routeGroupAvatar, routeGroupMembers,
		routeGroupMembersAdd, routeGroupMemberDetail, routeChannels,
		routeChannelDetail, routeChannelAvatar, routeChannelJoin,
		routeChannelLeave, routeChannelInviteRegenerate, routeChannelJoinByInvite,
		routeChannelMembers, routeChannelPosts,
	} {
		for _, basePath := range []string{"/api/v1", "/openapi/v1"} {
			key, limit, period, ok := restRateLimitRule(route, basePath)
			if !ok || key == "" || limit <= 0 || period <= 0 {
				t.Fatalf("missing rule for route=%d base=%s", route, basePath)
			}
		}
	}
}

func TestRESTRateLimitedResponse(t *testing.T) {
	env := newRESTTestEnv(t)
	for i := 0; i < 30; i++ {
		status, body := env.doJSON(t, http.MethodPost, "/api/v1/notifications/read-all/", tokenBob, map[string]any{})
		wantStatus(t, status, http.StatusOK, body)
	}
	req, err := http.NewRequest(http.MethodPost, env.server.URL+"/api/v1/notifications/read-all/", strings.NewReader("{}"))
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer "+tokenBob)
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	body := restCheckResponse(t, resp)
	if resp.StatusCode != http.StatusTooManyRequests {
		t.Fatalf("status = %d, want 429 (body=%v)", resp.StatusCode, body)
	}
	if got := resp.Header.Get("Retry-After"); got != "60" {
		t.Fatalf("Retry-After = %q, want 60", got)
	}
	if code := errorCode(t, body); code != "rate_limited" {
		t.Fatalf("code = %q, want rate_limited", code)
	}
	errObj, _ := body["error"].(map[string]any)
	details, _ := errObj["details"].(map[string]any)
	if details["retry_after_seconds"] != float64(60) {
		t.Fatalf("details = %v", details)
	}

	// Лимит считается по пользователю: другой токен не задет.
	status, aliceBody := env.doJSON(t, http.MethodPost, "/api/v1/notifications/read-all/", tokenAlice, map[string]any{})
	wantStatus(t, status, http.StatusOK, aliceBody)
}

func TestRESTAttachmentValidationOrder(t *testing.T) {
	env := newRESTTestEnv(t)
	img := image.NewRGBA(image.Rect(0, 0, 2, 2))
	img.Set(0, 0, color.RGBA{R: 200, G: 40, B: 20, A: 255})
	var pngBuf bytes.Buffer
	if err := png.Encode(&pngBuf, img); err != nil {
		t.Fatalf("encode png: %v", err)
	}
	pngData := pngBuf.Bytes()

	// Валидный файл, но битый reply_to_id: файл не должен осесть на диске.
	status, badReply := env.doMultipart(t, "/api/v1/messages/", tokenAlice,
		map[string]string{
			"conversation_key": "direct:2",
			"reply_to_id":      "not-a-uuid",
		},
		"attachment", "pixel.png", pngData,
	)
	wantStatus(t, status, http.StatusBadRequest, badReply)
	if code := errorCode(t, badReply); code != "invalid_reply_to" {
		t.Fatalf("code = %q, want invalid_reply_to", code)
	}
	var leftover []string
	if err := filepath.Walk(env.mediaRoot, func(path string, info os.FileInfo, err error) error {
		if err != nil {
			return err
		}
		if !info.IsDir() {
			leftover = append(leftover, path)
		}
		return nil
	}); err != nil {
		t.Fatalf("walk media root: %v", err)
	}
	if len(leftover) != 0 {
		t.Fatalf("attachment stored before reply validation: %v", leftover)
	}

	status, body := env.doMultipart(t, "/api/v1/messages/", tokenAlice,
		map[string]string{"conversation_key": "direct:2"},
		"attachment", "pixel.png", pngData,
	)
	wantStatus(t, status, http.StatusCreated, body)
	msgID := messageIDFromResponse(t, body)
	msg, _ := body["message"].(map[string]any)
	attachment, _ := msg["attachment"].(map[string]any)
	if attachment == nil {
		t.Fatalf("attachment missing in response: %v", body)
	}
	if attachment["type"] != "image" {
		t.Fatalf("attachment type = %v, want image", attachment["type"])
	}
	if attachment["original_name"] != "pixel.png" {
		t.Fatalf("original_name = %v", attachment["original_name"])
	}
	wantURL := "/api/v1/attachments/" + msgID + "/"
	if attachment["url"] != wantURL {
		t.Fatalf("attachment url = %v, want %q", attachment["url"], wantURL)
	}
	var attachmentPath string
	var attachmentType, attachmentName string
	var attachmentSize int64
	if err := env.store.db.QueryRow(`SELECT attachment, attachment_type, attachment_original_name, attachment_size
		FROM messages WHERE id = ?`, uuidHex(msgID)).
		Scan(&attachmentPath, &attachmentType, &attachmentName, &attachmentSize); err != nil {
		t.Fatalf("load stored attachment: %v", err)
	}
	if attachmentType != "image" || attachmentName != "pixel.png" || attachmentSize != int64(len(pngData)) {
		t.Fatalf("stored attachment = (%q,%q,%d)", attachmentType, attachmentName, attachmentSize)
	}
	fullPath := filepath.Join(env.mediaRoot, filepath.FromSlash(attachmentPath))
	storedBytes, err := os.ReadFile(fullPath)
	if err != nil {
		t.Fatalf("attachment file missing at %s: %v", fullPath, err)
	}
	if !bytes.Equal(storedBytes, pngData) {
		t.Fatalf("stored attachment bytes differ")
	}
}

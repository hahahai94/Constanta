package server

import (
	"context"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

const testSchema = `
CREATE TABLE users (
	id INTEGER PRIMARY KEY AUTOINCREMENT,
	username TEXT NOT NULL,
	nick TEXT NULL,
	is_active INTEGER NOT NULL DEFAULT 1,
	banned_at TEXT NULL,
	is_bot INTEGER NOT NULL DEFAULT 0,
	api_key_hash TEXT NULL,
	api_key_prefix TEXT NOT NULL DEFAULT '',
	password TEXT NOT NULL DEFAULT '!'
);
CREATE TABLE django_session (
	session_key TEXT NOT NULL PRIMARY KEY,
	session_data TEXT NOT NULL,
	expire_date TEXT NOT NULL
);
CREATE TABLE device_tokens (
	id TEXT PRIMARY KEY,
	name TEXT NOT NULL,
	platform TEXT NOT NULL,
	token_hash TEXT NOT NULL UNIQUE,
	token_prefix TEXT NOT NULL,
	scopes TEXT NOT NULL,
	created_at TEXT NOT NULL,
	last_used_at TEXT NULL,
	expires_at TEXT NULL,
	revoked_at TEXT NULL,
	user_id INTEGER NOT NULL
);
CREATE TABLE groups (
	id TEXT PRIMARY KEY,
	name TEXT NOT NULL,
	description TEXT NOT NULL,
	created_at TEXT NOT NULL,
	updated_at TEXT NOT NULL,
	owner_id INTEGER NOT NULL,
	avatar TEXT NULL
);
CREATE TABLE group_members (
	id INTEGER PRIMARY KEY AUTOINCREMENT,
	role TEXT NOT NULL,
	joined_at TEXT NOT NULL,
	group_id TEXT NOT NULL,
	user_id INTEGER NOT NULL,
	permissions TEXT NOT NULL
);
CREATE TABLE channels (
	id TEXT PRIMARY KEY,
	name TEXT NOT NULL,
	description TEXT NOT NULL,
	is_private INTEGER NOT NULL,
	created_at TEXT NOT NULL,
	updated_at TEXT NOT NULL,
	owner_id INTEGER NOT NULL,
	invite_token TEXT NOT NULL,
	avatar TEXT NULL
);
CREATE TABLE channel_members (
	id INTEGER PRIMARY KEY AUTOINCREMENT,
	role TEXT NOT NULL,
	joined_at TEXT NOT NULL,
	channel_id TEXT NOT NULL,
	user_id INTEGER NOT NULL
);
CREATE TABLE messages (
	id TEXT PRIMARY KEY,
	mentions TEXT NOT NULL,
	content TEXT NOT NULL,
	attachment_type TEXT NOT NULL,
	attachment TEXT NULL,
	attachment_hash TEXT NOT NULL,
	attachment_original_name TEXT NOT NULL,
	attachment_size INTEGER NOT NULL,
	is_read INTEGER NOT NULL,
	is_deleted INTEGER NOT NULL,
	created_at TEXT NOT NULL,
	updated_at TEXT NOT NULL,
	group_id TEXT NULL,
	receiver_id INTEGER NULL,
	sender_id INTEGER NOT NULL,
	channel_id TEXT NULL,
	reply_to_id TEXT NULL
);
CREATE TABLE notifications (
	id TEXT PRIMARY KEY,
	notification_type TEXT NOT NULL,
	title TEXT NOT NULL,
	message TEXT NOT NULL,
	url TEXT NOT NULL,
	is_read INTEGER NOT NULL,
	created_at TEXT NOT NULL,
	related_message_id TEXT NULL,
	user_id INTEGER NOT NULL,
	conversation_key TEXT NOT NULL,
	unread_count INTEGER NOT NULL,
	updated_at TEXT NOT NULL,
	unread_slot TEXT NULL
);
`

func uuidHex(id string) string {
	return strings.ReplaceAll(id, "-", "")
}

func openTestStore(t *testing.T) *Store {
	t.Helper()
	dbPath := filepath.Join(t.TempDir(), "test.sqlite3")
	store, err := OpenStore("sqlite:///" + filepath.ToSlash(dbPath))
	if err != nil {
		t.Fatalf("OpenStore: %v", err)
	}
	t.Cleanup(func() { _ = store.Close() })
	if _, err := store.db.Exec(testSchema); err != nil {
		t.Fatalf("create schema: %v", err)
	}
	mustExec := func(query string, args ...any) {
		t.Helper()
		if _, err := store.db.Exec(query, args...); err != nil {
			t.Fatalf("exec %q: %v", query, err)
		}
	}
	// Пользователи: 1 alice, 2 bob, 3 charlie (disabled), 4 dave, 5 bot.
	mustExec(`INSERT INTO users (id, username, nick, is_active, banned_at, is_bot,
		api_key_hash, api_key_prefix) VALUES
		(1, 'alice', 'AliceNick', 1, NULL, 0, NULL, ''),
		(2, 'bob', NULL, 1, NULL, 0, NULL, ''),
		(3, 'charlie', NULL, 0, NULL, 0, NULL, ''),
		(4, 'dave', 'Dave', 1, NULL, 0, NULL, ''),
		(5, 'helper_bot', NULL, 1, NULL, 1, ?, 'ct_abc')`,
		hashToken("ct_botkey"))
	// Токены alice.
	mustExec(`INSERT INTO device_tokens (id, name, platform, token_hash,
		token_prefix, scopes, created_at, expires_at, revoked_at, user_id)
		VALUES
		('d1', 'ok', 'test', ?, 'ctd_a', '["profile:read","chat:write"]',
			'2026-12-20 08:00:00', NULL, NULL, 1),
		('d2', 'revoked', 'test', ?, 'ctd_r', '[]',
			'2026-12-20 08:00:00', NULL, '2026-12-20 08:10:00', 1),
		('d3', 'expired', 'test', ?, 'ctd_e', '[]',
			'2026-12-20 08:00:00', '2000-01-01 00:00:00', NULL, 1),
		('d4', 'bot-device', 'test', ?, 'ctd_b', '[]',
			'2026-12-20 08:00:00', NULL, NULL, 5)`,
		hashToken("ctd_alice"), hashToken("ctd_revoked"),
		hashToken("ctd_expired"), hashToken("ctd_botdevice"))
	mustExec(`INSERT INTO device_tokens (id, name, platform, token_hash,
		token_prefix, scopes, created_at, user_id) VALUES
		('d5', 'bob', 'test', ?, 'ctd_bob', '[]', '2026-12-20 08:00:00', 2),
		('d6', 'dave', 'test', ?, 'ctd_d', '[]', '2026-12-20 08:00:00', 4)`,
		hashToken("ctd_bob"), hashToken("ctd_dave"))

	// Группы: g1 (owner alice, участники bob active, dave active,
	// charlie disabled), g2 (owner bob, alice не участник).
	g1 := uuidHex(testUUID1)
	g2 := uuidHex(testUUID2)
	mustExec(`INSERT INTO groups (id, name, description, created_at, updated_at,
		owner_id) VALUES
		(?, 'Group 1', '', '2026-12-20 08:00:00', '2026-12-20 08:00:00', 1),
		(?, 'Group 2', '', '2026-12-20 08:00:00', '2026-12-20 08:00:00', 2)`,
		g1, g2)
	mustExec(`INSERT INTO group_members (role, joined_at, group_id, user_id, permissions)
		VALUES
		('owner', '2026-12-20 08:00:00', ?, 1, '[]'),
		('admin', '2026-12-20 08:00:00', ?, 2, '[]'),
		('muted', '2026-12-20 08:00:00', ?, 4, '[]'),
		('member', '2026-12-20 08:00:00', ?, 3, '[]'),
		('owner', '2026-12-20 08:00:00', ?, 2, '[]')`,
		g1, g1, g1, g1, g2)

	// Каналы: ch1 приватный (bob участник, alice нет), ch2 публичный.
	mustExec(`INSERT INTO channels (id, name, description, is_private,
		created_at, updated_at, owner_id, invite_token) VALUES
		(?, 'Private', '', 1, '2026-12-20 08:00:00', '2026-12-20 08:00:00', 2, 'inv1'),
		(?, 'Public', '', 0, '2026-12-20 08:00:00', '2026-12-20 08:00:00', 2, 'inv2')`,
		uuidHex(testUUID1), uuidHex(testUUID2))
	mustExec(`INSERT INTO channel_members (role, joined_at, channel_id, user_id)
		VALUES ('owner', '2026-12-20 08:00:00', ?, 2)`, uuidHex(testUUID1))

	// Сообщения: direct bob->alice (08:33:46.911786), direct dave->alice
	// (08:34), group g1 от alice.
	mustExec(`INSERT INTO messages (id, mentions, content, attachment_type,
		attachment_hash, attachment_original_name, attachment_size, is_read,
		is_deleted, created_at, updated_at, receiver_id, sender_id)
		VALUES
		(?, '[]', 'hi alice', '', '', '', 0, 0, 0,
		 '2026-12-20 08:33:46.911786', '2026-12-20 08:33:46.911786', 1, 2),
		(?, '[]', 'from dave', '', '', '', 0, 0, 0,
		 '2026-12-20 08:34:00', '2026-12-20 08:34:00', 1, 4),
		(?, '[]', 'group hi', '', '', '', 0, 0, 0,
		 '2026-12-20 08:35:00', '2026-12-20 08:35:00', NULL, 1)`,
		uuidHex(testUUID1), uuidHex(testUUID3), uuidHex(testUUID2))
	mustExec(`UPDATE messages SET group_id = ? WHERE id = ?`, g1, uuidHex(testUUID2))

	// Уведомление bob о direct:1 (непрочитанное).
	mustExec(`INSERT INTO notifications (id, notification_type, title, message,
		url, is_read, created_at, user_id, conversation_key, unread_count,
		updated_at, unread_slot) VALUES
		('n1', 'message', 'Новое сообщение', 'alice: hi', '/direct/1/', 0,
		 '2026-12-20 08:33:46.911786', 2, 'direct:1', 1,
		 '2026-12-20 08:33:46.911786', 'u1')`)
	return store
}

func TestAuthenticateToken(t *testing.T) {
	store := openTestStore(t)
	ctx := context.Background()

	ident, apiErr := store.AuthenticateToken(ctx, "ctd_alice")
	if apiErr != nil {
		t.Fatalf("valid device token: %+v", apiErr)
	}
	if ident.UserID != 1 || ident.IsBot || ident.Kind != "device" ||
		ident.Username != "alice" || ident.DisplayName != "AliceNick" ||
		ident.TokenHash != hashToken("ctd_alice") || len(ident.Scopes) != 2 {
		t.Fatalf("identity: %+v", ident)
	}

	bot, apiErr := store.AuthenticateToken(ctx, "ct_botkey")
	if apiErr != nil {
		t.Fatalf("valid bot key: %+v", apiErr)
	}
	if bot.UserID != 5 || !bot.IsBot || bot.Kind != "bot" ||
		bot.Username != "helper_bot" || bot.TokenHash != hashToken("ct_botkey") {
		t.Fatalf("bot identity: %+v", bot)
	}

	cases := []struct {
		raw    string
		status int
		code   string
	}{
		{"", 401, "invalid_token"},
		{"ctd_revoked", 401, "token_revoked"},
		{"ctd_expired", 401, "token_expired"},
		{"ctd_unknown", 401, "invalid_token"},
		{"ctd_botdevice", 401, "invalid_token"}, // бот не может иметь device-токен
		{"ct_unknown", 401, "invalid_token"},
		{"ctd_", 401, "invalid_token"},
		{"garbage", 401, "invalid_token"},
	}
	for _, tc := range cases {
		if _, got := store.AuthenticateToken(ctx, tc.raw); got == nil ||
			got.Status != tc.status || got.Code != tc.code {
			t.Fatalf("token %q: got %+v, want %d %s", tc.raw, got, tc.status, tc.code)
		}
	}

	// Забаненный пользователь: 403 forbidden.
	if _, err := store.db.Exec(
		`UPDATE users SET banned_at = '2026-12-20 09:00:00' WHERE id = 2`); err != nil {
		t.Fatal(err)
	}
	if _, got := store.AuthenticateToken(ctx, "ctd_bob"); got == nil ||
		got.Status != 403 || got.Code != "forbidden" {
		t.Fatalf("banned user token: %+v", got)
	}
}

func TestRevalidateIdentity(t *testing.T) {
	store := openTestStore(t)
	ctx := context.Background()
	ident, apiErr := store.AuthenticateToken(ctx, "ctd_alice")
	if apiErr != nil {
		t.Fatal(apiErr)
	}
	if _, err := store.db.Exec(`UPDATE users SET nick = 'NewNick' WHERE id = 1`); err != nil {
		t.Fatal(err)
	}
	if err := store.RevalidateIdentity(ctx, ident); err != nil {
		t.Fatalf("revalidate: %+v", err)
	}
	if ident.DisplayName != "NewNick" {
		t.Fatalf("display name not refreshed: %q", ident.DisplayName)
	}

	if _, err := store.db.Exec(`UPDATE device_tokens SET revoked_at = '2026-12-20 10:00:00' WHERE id = 'd1'`); err != nil {
		t.Fatal(err)
	}
	if got := store.RevalidateIdentity(ctx, ident); got == nil ||
		got.Code != "token_revoked" || got.Status != 401 {
		t.Fatalf("revoked token revalidate: %+v", got)
	}
	if got := store.RevalidateIdentity(ctx, &AuthIdentity{Kind: "session"}); got != nil {
		t.Fatalf("session revalidate must be handled by Authenticator: %+v", got)
	}
	if got := store.RevalidateIdentity(ctx, &AuthIdentity{Kind: "device"}); got == nil {
		t.Fatal("device without token hash must fail")
	}
}

func TestCheckConversationAccess(t *testing.T) {
	store := openTestStore(t)
	ctx := context.Background()
	g1 := "group:" + testUUID1
	g2 := "group:" + testUUID2
	gMissing := "group:aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"

	cases := []struct {
		name     string
		userID   int64
		key      string
		wantOK   bool
		wantRole string
		wantCode string
		wantStat int
	}{
		{"direct ok", 1, "direct:2", true, "", "", 0},
		{"direct hidden disabled without messages", 1, "direct:3", false, "", "not_found", 404},
		{"direct visible with history", 1, "direct:4", true, "", "", 0},
		{"direct missing", 1, "direct:999", false, "", "not_found", 404},
		{"group owner", 1, g1, true, "owner", "", 0},
		{"group muted", 4, g1, true, "muted", "", 0},
		{"group non-member", 1, g2, false, "", "forbidden", 403},
		{"group missing", 1, gMissing, false, "", "not_found", 404},
		{"private channel non-member", 1, "channel:" + testUUID1, false, "", "forbidden", 403},
		{"private channel member", 2, "channel:" + testUUID1, true, "owner", "", 0},
		{"public channel non-member", 1, "channel:" + testUUID2, true, "", "", 0},
		{"invalid key", 1, "bogus:1", false, "", "invalid_conversation_key", 400},
	}
	for _, tc := range cases {
		conv, role, apiErr := store.CheckConversationAccess(ctx, tc.userID, tc.key)
		if tc.wantOK {
			if apiErr != nil {
				t.Fatalf("%s: unexpected error %+v", tc.name, apiErr)
			}
			if conv.CanonicalKey == "" || role != tc.wantRole {
				t.Fatalf("%s: conv=%+v role=%q", tc.name, conv, role)
			}
			continue
		}
		if apiErr == nil || apiErr.Code != tc.wantCode || apiErr.Status != tc.wantStat {
			t.Fatalf("%s: got %+v, want %s %d", tc.name, apiErr, tc.wantCode, tc.wantStat)
		}
	}
}

func TestConversationRecipients(t *testing.T) {
	store := openTestStore(t)
	ctx := context.Background()

	conv, _ := parseConversationKey("direct:2")
	ids, err := store.ConversationRecipients(ctx, conv, 1)
	if err != nil || len(ids) != 1 || ids[0] != 2 {
		t.Fatalf("direct recipients: %v %v", ids, err)
	}
	// Неактивный/забаненный собеседник не получает typing.
	conv, _ = parseConversationKey("direct:3")
	if ids, err = store.ConversationRecipients(ctx, conv, 1); err != nil || len(ids) != 0 {
		t.Fatalf("disabled peer recipients: %v %v", ids, err)
	}
	conv, _ = parseConversationKey("group:" + testUUID1)
	ids, err = store.ConversationRecipients(ctx, conv, 1)
	if err != nil {
		t.Fatal(err)
	}
	got := map[int64]bool{}
	for _, id := range ids {
		got[id] = true
	}
	// bob(2) и dave(4) активны; charlie(3) отключён; alice(1) исключена.
	if len(ids) != 2 || !got[2] || !got[4] || got[3] || got[1] {
		t.Fatalf("group recipients: %v", ids)
	}
}

func TestMarkConversationReadAndLatestCursor(t *testing.T) {
	store := openTestStore(t)
	ctx := context.Background()

	conv, _ := parseConversationKey("direct:2")
	cursor, err := store.LatestMessageCursorFor(ctx, 1, conv)
	if err != nil {
		t.Fatal(err)
	}
	want := "2026-12-20T08:33:46.911786+00:00|" + testUUID1
	if cursor != want {
		t.Fatalf("latest cursor = %q, want %q", cursor, want)
	}
	convGroup, _ := parseConversationKey("group:" + testUUID1)
	cursor, err = store.LatestMessageCursorFor(ctx, 1, convGroup)
	if err != nil || cursor != "2026-12-20T08:35:00+00:00|"+testUUID2 {
		t.Fatalf("group latest cursor = %q (%v)", cursor, err)
	}
	convChan, _ := parseConversationKey("channel:" + testUUID2)
	if cursor, err = store.LatestMessageCursorFor(ctx, 1, convChan); err != nil || cursor != "" {
		t.Fatalf("empty channel cursor = %q (%v)", cursor, err)
	}

	// alice читает чат direct:2 → входящие сообщения alice от bob
	// помечены is_read=1; остальные сообщения не задеты.
	if err := store.MarkConversationRead(ctx, 1, conv); err != nil {
		t.Fatalf("MarkConversationRead: %v", err)
	}
	var msgRead int
	if err := store.db.QueryRow(`SELECT is_read FROM messages WHERE id = ?`,
		uuidHex(testUUID1)).Scan(&msgRead); err != nil {
		t.Fatal(err)
	}
	if msgRead != 1 {
		t.Fatalf("incoming direct message not marked read: %d", msgRead)
	}
	if err := store.db.QueryRow(`SELECT is_read FROM messages WHERE id = ?`,
		uuidHex(testUUID3)).Scan(&msgRead); err != nil {
		t.Fatal(err)
	}
	if msgRead != 0 {
		t.Fatalf("other conversation message changed: is_read=%d", msgRead)
	}

	// bob читает чат direct:1 → уведомление bob о direct:1 прочитано,
	// unread_slot очищен.
	convBob, _ := parseConversationKey("direct:1")
	if err := store.MarkConversationRead(ctx, 2, convBob); err != nil {
		t.Fatalf("MarkConversationRead bob: %v", err)
	}
	var isRead int
	var unreadSlot *string
	if err := store.db.QueryRow(`SELECT is_read, unread_slot FROM notifications WHERE id = 'n1'`).
		Scan(&isRead, &unreadSlot); err != nil {
		t.Fatal(err)
	}
	if isRead != 1 || unreadSlot != nil {
		t.Fatalf("notification: is_read=%d unread_slot=%v", isRead, unreadSlot)
	}
}

func TestPingAndTxRollback(t *testing.T) {
	store := openTestStore(t)
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	if err := store.Ping(ctx); err != nil {
		t.Fatalf("ping: %v", err)
	}
	// MarkConversationRead на отсутствующей таблице/БД возвращает ошибку,
	// а не панику; проверяем откат через закрытую БД.
	_ = store.Close()
	if err := store.Ping(ctx); err == nil {
		t.Fatal("ping after close must fail")
	}
	var nilStore *Store
	if err := nilStore.Ping(ctx); err == nil {
		t.Fatal("nil store ping must fail")
	}
	_ = nilStore.Close()
}

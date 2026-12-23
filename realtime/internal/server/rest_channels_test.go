package server

import (
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func channelBody(t *testing.T, body map[string]any) map[string]any {
	t.Helper()
	channel, ok := body["channel"].(map[string]any)
	if !ok {
		t.Fatalf("missing channel object: %v", body)
	}
	return channel
}

func inviteTokenFromURL(t *testing.T, raw string) string {
	t.Helper()
	const prefix = "/channel/invite/"
	idx := strings.Index(raw, prefix)
	if idx < 0 {
		t.Fatalf("invite url missing path: %q", raw)
	}
	rest := raw[idx+len(prefix):]
	return strings.TrimSuffix(rest, "/")
}

func TestRESTChannelsListCRUDJoinInviteAndMembers(t *testing.T) {
	env := newRESTTestEnv(t)

	// Списки: приватный канал не виден в discover, публичный — виден.
	status, body := env.doJSON(t, http.MethodGet, "/api/v1/channels/", tokenAlice, nil)
	wantStatus(t, status, http.StatusOK, body)
	if subscribed, _ := body["subscribed"].([]any); len(subscribed) != 0 {
		t.Fatalf("alice subscribed = %v", subscribed)
	}
	discover, _ := body["discover"].([]any)
	if len(discover) != 1 {
		t.Fatalf("alice discover len = %d", len(discover))
	}
	if item, _ := discover[0].(map[string]any); item["id"] != testUUID2 || item["is_private"] != false {
		t.Fatalf("alice discover = %v", discover[0])
	}
	status, body = env.doJSON(t, http.MethodGet, "/api/v1/channels/", tokenBob, nil)
	wantStatus(t, status, http.StatusOK, body)
	subscribed, _ := body["subscribed"].([]any)
	if len(subscribed) != 1 {
		t.Fatalf("bob subscribed len = %d", len(subscribed))
	}
	if item, _ := subscribed[0].(map[string]any); item["id"] != testUUID1 || item["role"] != "owner" {
		t.Fatalf("bob subscribed = %v", subscribed[0])
	}

	// Валидация создания.
	for _, payload := range []map[string]any{
		{},
		{"name": 1},
		{"name": "  "},
		{"name": "ok", "description": 2},
		{"name": "ok", "is_private": "yes"},
	} {
		status, errBody := env.doJSON(t, http.MethodPost, "/api/v1/channels/", tokenAlice, payload)
		wantStatus(t, status, http.StatusBadRequest, errBody)
		if code := errorCode(t, errBody); code != "validation_error" {
			t.Fatalf("code = %q", code)
		}
	}

	// Создание публичного канала владельцем.
	status, created := env.doJSON(t, http.MethodPost, "/api/v1/channels/", tokenAlice, map[string]any{
		"name":        "  My Channel ",
		"description": "desc",
	})
	wantStatus(t, status, http.StatusCreated, created)
	channel := channelBody(t, created)
	chID, _ := channel["id"].(string)
	if len(chID) != 36 || channel["name"] != "My Channel" || channel["description"] != "desc" ||
		channel["role"] != "owner" || channel["is_subscribed"] != true ||
		channel["is_private"] != false || channel["owner_id"] != float64(1) {
		t.Fatalf("created channel = %v", channel)
	}
	inviteURL, _ := channel["invite_url"].(string)
	if inviteURL == "" || !strings.Contains(inviteURL, "/channel/invite/") {
		t.Fatalf("invite_url = %q", inviteURL)
	}

	// Детали и права.
	status, detail := env.doJSON(t, http.MethodGet, "/api/v1/channels/"+chID+"/", tokenBob, nil)
	wantStatus(t, status, http.StatusOK, detail)
	if channelBody(t, detail)["is_subscribed"] != false {
		t.Fatalf("public detail for bob = %v", detail)
	}
	status, privateDenied := env.doJSON(t, http.MethodGet, "/api/v1/channels/"+testUUID1+"/", tokenAlice, nil)
	wantStatus(t, status, http.StatusForbidden, privateDenied)
	status, privateDenied = env.doJSON(t, http.MethodGet, "/api/v1/channels/"+testUUID1+"/members/", tokenAlice, nil)
	wantStatus(t, status, http.StatusForbidden, privateDenied)

	// Пост владельца и запрет для обычного подписчика.
	status, post := env.doJSON(t, http.MethodPost, "/api/v1/channels/"+chID+"/posts/", tokenAlice, map[string]any{
		"content": "first post",
	})
	wantStatus(t, status, http.StatusCreated, post)
	msg, _ := post["message"].(map[string]any)
	if msg["kind"] != "channel" || msg["content"] != "first post" {
		t.Fatalf("post = %v", post)
	}
	postID := messageIDFromResponse(t, post)

	status, joined := env.doJSON(t, http.MethodPost, "/api/v1/channels/"+chID+"/join/", tokenBob, map[string]any{})
	wantStatus(t, status, http.StatusOK, joined)
	if joined["joined"] != true {
		t.Fatalf("join = %v", joined)
	}
	if channelBody(t, joined)["is_subscribed"] != true {
		t.Fatalf("joined channel = %v", joined)
	}
	status, joinedAgain := env.doJSON(t, http.MethodPost, "/api/v1/channels/"+chID+"/join/", tokenBob, map[string]any{})
	wantStatus(t, status, http.StatusOK, joinedAgain)
	if joinedAgain["joined"] != false {
		t.Fatalf("second join = %v", joinedAgain)
	}
	status, forbiddenPost := env.doJSON(t, http.MethodPost, "/api/v1/channels/"+chID+"/posts/", tokenBob, map[string]any{
		"content": "not allowed",
	})
	wantStatus(t, status, http.StatusForbidden, forbiddenPost)
	if code := errorCode(t, forbiddenPost); code != "forbidden" {
		t.Fatalf("code = %q", code)
	}
	if forbiddenPost["error"] == nil {
		t.Fatalf("missing error: %v", forbiddenPost)
	}

	// Участники: имя/self-флаги.
	status, membersBody := env.doJSON(t, http.MethodGet, "/api/v1/channels/"+chID+"/members/", tokenBob, nil)
	wantStatus(t, status, http.StatusOK, membersBody)
	members, _ := membersBody["members"].([]any)
	if len(members) != 2 {
		t.Fatalf("members len = %d", len(members))
	}
	for _, raw := range members {
		item, _ := raw.(map[string]any)
		user, _ := item["user"].(map[string]any)
		if user["username"] == "bob" && item["is_self"] != true {
			t.Fatalf("bob is_self = %v", item)
		}
		if user["username"] == "alice" && item["is_self"] != false {
			t.Fatalf("alice is_self = %v", item)
		}
	}

	// Обновление канала и запреты.
	status, updated := env.doJSON(t, http.MethodPatch, "/api/v1/channels/"+chID+"/", tokenAlice, map[string]any{
		"name":       "My Channel Edited",
		"is_private": true,
	})
	wantStatus(t, status, http.StatusOK, updated)
	if c := channelBody(t, updated); c["name"] != "My Channel Edited" || c["is_private"] != true {
		t.Fatalf("updated channel = %v", c)
	}
	status, deniedUpdate := env.doJSON(t, http.MethodPatch, "/api/v1/channels/"+chID+"/", tokenBob, map[string]any{
		"name": "Hack",
	})
	wantStatus(t, status, http.StatusForbidden, deniedUpdate)

	// Приватный канал нельзя джойнить без приглашения.
	status, createdPrivate := env.doJSON(t, http.MethodPost, "/api/v1/channels/", tokenAlice, map[string]any{
		"name": "Secret", "is_private": true,
	})
	wantStatus(t, status, http.StatusCreated, createdPrivate)
	privateChannel := channelBody(t, createdPrivate)
	privID, _ := privateChannel["id"].(string)
	privURL, _ := privateChannel["invite_url"].(string)
	privToken := inviteTokenFromURL(t, privURL)
	status, privateJoin := env.doJSON(t, http.MethodPost, "/api/v1/channels/"+privID+"/join/", tokenBob, map[string]any{})
	wantStatus(t, status, http.StatusForbidden, privateJoin)
	if code := errorCode(t, privateJoin); code != "invite_required" {
		t.Fatalf("code = %q", code)
	}
	status, inviteJoin := env.doJSON(t, http.MethodPost, "/api/v1/channels/invites/"+privToken+"/join/", tokenBob, map[string]any{})
	wantStatus(t, status, http.StatusOK, inviteJoin)
	if inviteJoin["joined"] != true {
		t.Fatalf("invite join = %v", inviteJoin)
	}
	status, badInvite := env.doJSON(t, http.MethodPost,
		"/api/v1/channels/invites/00000000-0000-4000-8000-000000000000/join/", tokenDave, map[string]any{})
	wantStatus(t, status, http.StatusNotFound, badInvite)

	// Перегенерация приглашения только владельцем, старый токен умирает.
	status, deniedRegen := env.doJSON(t, http.MethodPost,
		"/api/v1/channels/"+privID+"/invite/regenerate/", tokenBob, map[string]any{})
	wantStatus(t, status, http.StatusForbidden, deniedRegen)
	status, regen := env.doJSON(t, http.MethodPost,
		"/api/v1/channels/"+privID+"/invite/regenerate/", tokenAlice, map[string]any{})
	wantStatus(t, status, http.StatusOK, regen)
	regenURL, _ := channelBody(t, regen)["invite_url"].(string)
	newToken := inviteTokenFromURL(t, regenURL)
	if regenURL == privURL || newToken == privToken {
		t.Fatalf("invite did not rotate: %q -> %q", privURL, regenURL)
	}
	status, oldInvite := env.doJSON(t, http.MethodPost,
		"/api/v1/channels/invites/"+privToken+"/join/", tokenDave, map[string]any{})
	wantStatus(t, status, http.StatusNotFound, oldInvite)
	status, newInvite := env.doJSON(t, http.MethodPost,
		"/api/v1/channels/invites/"+newToken+"/join/", tokenDave, map[string]any{})
	wantStatus(t, status, http.StatusOK, newInvite)
	if newInvite["joined"] != true {
		t.Fatalf("new invite join = %v", newInvite)
	}

	// Выход из канала: владелец не может, участник может; уведомление читается.
	status, ownerLeave := env.doJSON(t, http.MethodPost, "/api/v1/channels/"+chID+"/leave/", tokenAlice, map[string]any{})
	wantStatus(t, status, http.StatusBadRequest, ownerLeave)
	if _, err := env.store.db.Exec(`INSERT INTO notifications (id, notification_type, title, message,
		url, is_read, created_at, user_id, conversation_key, unread_count, updated_at, unread_slot)
		VALUES ('nc1', 'message', 't', 'm', '/c/', 0, '2026-12-20 09:00:00', 2, ?, 1,
		'2026-12-20 09:00:00', 'u2')`, "channel:"+chID); err != nil {
		t.Fatal(err)
	}
	status, left := env.doJSON(t, http.MethodPost, "/api/v1/channels/"+chID+"/leave/", tokenBob, map[string]any{})
	wantStatus(t, status, http.StatusOK, left)
	if left["left"] != true || left["channel_id"] != chID {
		t.Fatalf("leave = %v", left)
	}
	var isRead int
	var slot *string
	if err := env.store.db.QueryRow(`SELECT is_read, unread_slot FROM notifications WHERE id = 'nc1'`).
		Scan(&isRead, &slot); err != nil {
		t.Fatal(err)
	}
	if isRead != 1 || slot != nil {
		t.Fatalf("leave notification = (%d,%v)", isRead, slot)
	}
	status, leftAgain := env.doJSON(t, http.MethodPost, "/api/v1/channels/"+chID+"/leave/", tokenBob, map[string]any{})
	wantStatus(t, status, http.StatusOK, leftAgain)

	// Удаление канала: только владелец; каскад чистит данные.
	status, deniedDelete := env.doJSON(t, http.MethodDelete, "/api/v1/channels/"+chID+"/", tokenBob, nil)
	wantStatus(t, status, http.StatusForbidden, deniedDelete)
	if _, err := env.store.db.Exec(`INSERT INTO message_client_requests (client_key, created_at, message_id, user_id)
		VALUES ('chan-key-0001', '2026-12-20 09:01:00', ?, 1)`, uuidHex(postID)); err != nil {
		t.Fatal(err)
	}
	if _, err := env.store.db.Exec(`INSERT INTO notifications (id, notification_type, title, message,
		url, is_read, created_at, user_id, conversation_key, unread_count, updated_at, unread_slot)
		VALUES ('nc2', 'message', 't', 'm', '/c/', 0, '2026-12-20 09:01:00', 4, ?, 1,
		'2026-12-20 09:01:00', 'u3')`, "channel:"+chID); err != nil {
		t.Fatal(err)
	}
	status, deleted := env.doJSON(t, http.MethodDelete, "/api/v1/channels/"+chID+"/", tokenAlice, nil)
	wantStatus(t, status, http.StatusOK, deleted)
	if deleted["deleted"] != true || deleted["id"] != chID {
		t.Fatalf("deleted = %v", deleted)
	}
	var channels, channelMembers, messages, notes, requests int
	if err := env.store.db.QueryRow(`SELECT COUNT(*) FROM channels WHERE id = ?`, uuidHex(chID)).Scan(&channels); err != nil {
		t.Fatal(err)
	}
	if err := env.store.db.QueryRow(`SELECT COUNT(*) FROM channel_members WHERE channel_id = ?`, uuidHex(chID)).Scan(&channelMembers); err != nil {
		t.Fatal(err)
	}
	if err := env.store.db.QueryRow(`SELECT COUNT(*) FROM messages WHERE channel_id = ?`, uuidHex(chID)).Scan(&messages); err != nil {
		t.Fatal(err)
	}
	if err := env.store.db.QueryRow(`SELECT COUNT(*) FROM notifications WHERE id = 'nc2' AND is_read = 0`).Scan(&notes); err != nil {
		t.Fatal(err)
	}
	if err := env.store.db.QueryRow(`SELECT COUNT(*) FROM message_client_requests WHERE message_id = ?`, uuidHex(postID)).Scan(&requests); err != nil {
		t.Fatal(err)
	}
	if channels != 0 || channelMembers != 0 || messages != 0 || notes != 0 || requests != 0 {
		t.Fatalf("cascade remains: channels=%d members=%d messages=%d unreadNotes=%d requests=%d",
			channels, channelMembers, messages, notes, requests)
	}
}

func TestRESTChannelAvatarAndScopes(t *testing.T) {
	env := newRESTTestEnv(t)
	pngData := testPNGBytes(t)

	status, login := env.doJSON(t, http.MethodPost, "/api/v1/auth/login/", "", map[string]any{
		"username": "alice",
		"password": "secret123",
		"scopes":   []string{"channels:read", "messages:write"},
	})
	wantStatus(t, status, http.StatusOK, login)
	readToken, _ := login["token"].(string)
	status, body := env.doJSON(t, http.MethodGet, "/api/v1/channels/", readToken, nil)
	wantStatus(t, status, http.StatusOK, body)
	status, scopeErr := env.doJSON(t, http.MethodPost, "/api/v1/channels/", readToken, map[string]any{
		"name": "Denied",
	})
	wantStatus(t, status, http.StatusForbidden, scopeErr)
	if code := errorCode(t, scopeErr); code != "insufficient_scope" {
		t.Fatalf("code = %q", code)
	}

	// Bob — владелец ch1 (testUUID1, приватный).
	status, notMultipart := env.doJSON(t, http.MethodPost, "/api/v1/channels/"+testUUID1+"/avatar/", tokenBob, map[string]any{})
	wantStatus(t, status, http.StatusUnsupportedMediaType, notMultipart)
	status, noFile := env.doMultipart(t, "/api/v1/channels/"+testUUID1+"/avatar/", tokenBob,
		map[string]string{"x": "1"}, "", "", nil)
	wantStatus(t, status, http.StatusBadRequest, noFile)
	status, badImage := env.doMultipart(t, "/api/v1/channels/"+testUUID1+"/avatar/", tokenBob,
		nil, "avatar", "bad.png", []byte("not an image"))
	wantStatus(t, status, http.StatusBadRequest, badImage)
	if code := errorCode(t, badImage); code != "invalid_avatar" {
		t.Fatalf("code = %q", code)
	}
	status, denied := env.doMultipart(t, "/api/v1/channels/"+testUUID1+"/avatar/", tokenAlice,
		nil, "avatar", "pixel.png", pngData)
	wantStatus(t, status, http.StatusForbidden, denied)

	status, uploaded := env.doMultipart(t, "/api/v1/channels/"+testUUID1+"/avatar/", tokenBob,
		nil, "avatar", "pixel.png", pngData)
	wantStatus(t, status, http.StatusOK, uploaded)
	avatar, _ := channelBody(t, uploaded)["avatar_url"].(string)
	if !strings.HasPrefix(avatar, "/media/channel_avatars/") || !strings.HasSuffix(avatar, ".png") {
		t.Fatalf("avatar_url = %q", avatar)
	}
	rel := strings.TrimPrefix(avatar, "/media/")
	if _, err := os.Stat(filepath.Join(env.mediaRoot, filepath.FromSlash(rel))); err != nil {
		t.Fatalf("stored channel avatar: %v", err)
	}
	status, removed := env.doJSON(t, http.MethodPatch, "/api/v1/channels/"+testUUID1+"/", tokenBob, map[string]any{
		"remove_avatar": true,
	})
	wantStatus(t, status, http.StatusOK, removed)
	if channelBody(t, removed)["avatar_url"] != "/static/default_channel_avatar.png" {
		t.Fatalf("avatar not removed: %v", removed)
	}
	if _, err := os.Stat(filepath.Join(env.mediaRoot, filepath.FromSlash(rel))); !os.IsNotExist(err) {
		t.Fatalf("channel avatar still exists: %v", err)
	}
}

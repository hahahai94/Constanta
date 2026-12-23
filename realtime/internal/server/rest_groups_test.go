package server

import (
	"bytes"
	"image"
	"image/color"
	"image/png"
	"net/http"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
)

func testPNGBytes(t *testing.T) []byte {
	t.Helper()
	img := image.NewRGBA(image.Rect(0, 0, 2, 2))
	img.Set(0, 0, color.RGBA{R: 20, G: 160, B: 90, A: 255})
	var buf bytes.Buffer
	if err := png.Encode(&buf, img); err != nil {
		t.Fatalf("encode png: %v", err)
	}
	return buf.Bytes()
}

func groupBody(t *testing.T, body map[string]any) map[string]any {
	t.Helper()
	group, ok := body["group"].(map[string]any)
	if !ok {
		t.Fatalf("missing group object: %v", body)
	}
	return group
}

func TestRESTGroupsCRUDAndPermissions(t *testing.T) {
	env := newRESTTestEnv(t)
	g1 := "group:" + testUUID1

	status, body := env.doJSON(t, http.MethodGet, "/api/v1/groups/", tokenAlice, nil)
	wantStatus(t, status, http.StatusOK, body)
	groups, _ := body["groups"].([]any)
	if len(groups) != 1 {
		t.Fatalf("alice groups len = %d, want 1", len(groups))
	}
	seeded, _ := groups[0].(map[string]any)
	if seeded["id"] != testUUID1 || seeded["role"] != "owner" ||
		seeded["member_count"] != float64(4) {
		t.Fatalf("seeded group = %v", seeded)
	}
	perms, _ := seeded["permissions"].([]any)
	if len(perms) != len(groupPermissionKeys) {
		t.Fatalf("owner permissions = %v", perms)
	}
	if seeded["avatar_url"] != "/static/default_group_avatar.png" {
		t.Fatalf("default avatar = %v", seeded["avatar_url"])
	}

	// Создание: имя обрезается, описание по умолчанию пустое.
	status, created := env.doJSON(t, http.MethodPost, "/api/v1/groups/", tokenAlice, map[string]any{
		"name": "  New Group  ",
	})
	wantStatus(t, status, http.StatusCreated, created)
	group := groupBody(t, created)
	newID, _ := group["id"].(string)
	if len(newID) != 36 || group["name"] != "New Group" || group["description"] != "" ||
		group["role"] != "owner" || group["member_count"] != float64(1) {
		t.Fatalf("created group = %v", group)
	}
	if group["unread_count"] != float64(0) {
		t.Fatalf("created unread = %v", group["unread_count"])
	}

	for _, payload := range []map[string]any{
		{},
		{"name": 123},
		{"name": "   "},
		{"name": strings.Repeat("я", 101)},
		{"name": "ok", "description": 5},
		{"name": "ok", "description": strings.Repeat("x", 1001)},
	} {
		status, errBody := env.doJSON(t, http.MethodPost, "/api/v1/groups/", tokenAlice, payload)
		wantStatus(t, status, http.StatusBadRequest, errBody)
		if code := errorCode(t, errBody); code != "validation_error" {
			t.Fatalf("code = %q", code)
		}
	}

	// Детали доступны только участнику.
	status, detail := env.doJSON(t, http.MethodGet, "/api/v1/groups/"+newID+"/", tokenAlice, nil)
	wantStatus(t, status, http.StatusOK, detail)
	if groupBody(t, detail)["name"] != "New Group" {
		t.Fatalf("detail = %v", detail)
	}
	status, denied := env.doJSON(t, http.MethodGet, "/api/v1/groups/"+newID+"/", tokenBob, nil)
	wantStatus(t, status, http.StatusForbidden, denied)
	status, missing := env.doJSON(t, http.MethodGet,
		"/api/v1/groups/00000000-0000-4000-8000-000000000000/", tokenAlice, nil)
	wantStatus(t, status, http.StatusNotFound, missing)

	// Владелец редактирует группу; админ без edit_group — нет.
	status, updated := env.doJSON(t, http.MethodPatch, "/api/v1/groups/"+testUUID1+"/", tokenAlice, map[string]any{
		"name":        "Group Renamed",
		"description": "  about  ",
	})
	wantStatus(t, status, http.StatusOK, updated)
	if g := groupBody(t, updated); g["name"] != "Group Renamed" || g["description"] != "about" {
		t.Fatalf("updated group = %v", g)
	}
	status, denied = env.doJSON(t, http.MethodPatch, "/api/v1/groups/"+testUUID1+"/", tokenBob, map[string]any{
		"name": "Hack",
	})
	wantStatus(t, status, http.StatusForbidden, denied)
	if code := errorCode(t, denied); code != "forbidden" {
		t.Fatalf("code = %q", code)
	}

	// Добавление участника: владелец может, обычный участник — нет.
	status, added := env.doJSON(t, http.MethodPost, "/api/v1/groups/"+newID+"/members/add/", tokenAlice, map[string]any{
		"username": "bob",
	})
	wantStatus(t, status, http.StatusCreated, added)
	member, _ := added["member"].(map[string]any)
	user, _ := member["user"].(map[string]any)
	if user["username"] != "bob" || member["role"] != "member" {
		t.Fatalf("added member = %v", member)
	}
	status, _ = env.doJSON(t, http.MethodPost, "/api/v1/groups/"+newID+"/members/add/", tokenAlice, map[string]any{
		"user_id": 2,
	})
	wantStatus(t, status, http.StatusConflict, map[string]any{})
	status, disabled := env.doJSON(t, http.MethodPost, "/api/v1/groups/"+newID+"/members/add/", tokenAlice, map[string]any{
		"user_id": 3,
	})
	wantStatus(t, status, http.StatusNotFound, disabled)
	status, forbiddenAdd := env.doJSON(t, http.MethodPost, "/api/v1/groups/"+newID+"/members/add/", tokenBob, map[string]any{
		"user_id": 4,
	})
	wantStatus(t, status, http.StatusForbidden, forbiddenAdd)

	status, memberList := env.doJSON(t, http.MethodGet, "/api/v1/groups/"+newID+"/members/", tokenBob, nil)
	wantStatus(t, status, http.StatusOK, memberList)
	if members, _ := memberList["members"].([]any); len(members) != 2 {
		t.Fatalf("members len = %d", len(members))
	}

	// Повышение до админа с явными правами.
	status, promoted := env.doJSON(t, http.MethodPatch, "/api/v1/groups/"+newID+"/members/2/", tokenAlice, map[string]any{
		"role":        "admin",
		"permissions": []string{"delete_messages"},
	})
	wantStatus(t, status, http.StatusOK, promoted)
	promotedMember, _ := promoted["member"].(map[string]any)
	if promotedMember["role"] != "admin" {
		t.Fatalf("promoted = %v", promotedMember)
	}
	gotPerms, _ := promotedMember["permissions"].([]any)
	if !reflect.DeepEqual(gotPerms, []any{"delete_messages"}) {
		t.Fatalf("promoted permissions = %v", gotPerms)
	}

	// Админ без manage_roles не может менять роли.
	status, forbiddenRole := env.doJSON(t, http.MethodPatch, "/api/v1/groups/"+newID+"/members/1/", tokenBob, map[string]any{
		"role": "member",
	})
	wantStatus(t, status, http.StatusForbidden, forbiddenRole)

	// Владелец может назначить права через patch без роли.
	status, permsUpdated := env.doJSON(t, http.MethodPatch, "/api/v1/groups/"+newID+"/members/2/", tokenAlice, map[string]any{
		"permissions": []string{"manage_roles", "remove_members"},
	})
	wantStatus(t, status, http.StatusOK, permsUpdated)
	adminMember, _ := permsUpdated["member"].(map[string]any)
	gotPerms, _ = adminMember["permissions"].([]any)
	if !reflect.DeepEqual(gotPerms, []any{"manage_roles", "remove_members"}) {
		t.Fatalf("updated permissions = %v", gotPerms)
	}
	// Владельца нельзя менять или исключить.
	status, ownerRole := env.doJSON(t, http.MethodPatch, "/api/v1/groups/"+newID+"/members/1/", tokenAlice, map[string]any{
		"role": "member",
	})
	wantStatus(t, status, http.StatusBadRequest, ownerRole)

	// Админ с remove_members исключает обычного участника.
	status, addedDave := env.doJSON(t, http.MethodPost, "/api/v1/groups/"+newID+"/members/add/", tokenAlice, map[string]any{
		"user_id": 4,
	})
	wantStatus(t, status, http.StatusCreated, addedDave)
	status, removed := env.doJSON(t, http.MethodDelete, "/api/v1/groups/"+newID+"/members/4/", tokenBob, nil)
	wantStatus(t, status, http.StatusOK, removed)
	if removed["removed"] != true || removed["user_id"] != float64(4) {
		t.Fatalf("removed = %v", removed)
	}
	status, missingMember := env.doJSON(t, http.MethodDelete, "/api/v1/groups/"+newID+"/members/4/", tokenBob, nil)
	wantStatus(t, status, http.StatusNotFound, missingMember)

	// Удаление группы только владельцем.
	status, denied = env.doJSON(t, http.MethodDelete, "/api/v1/groups/"+newID+"/", tokenBob, nil)
	wantStatus(t, status, http.StatusForbidden, denied)

	// Удаление g1 чистит участников, сообщения, уведомления и client requests.
	exec := func(query string, args ...any) {
		t.Helper()
		if _, err := env.store.db.Exec(query, args...); err != nil {
			t.Fatalf("exec %q: %v", query, err)
		}
	}
	msgHex := uuidHex("66666666-6666-4666-8666-666666666666")
	exec(`INSERT INTO messages (id, mentions, content, attachment_type, attachment_hash,
		attachment_original_name, attachment_size, is_read, is_deleted, created_at,
		updated_at, group_id, sender_id)
		VALUES (?, '[]', 'group hi', '', '', '', 0, 0, 0, '2026-12-20 08:40:00',
		'2026-12-20 08:40:00', ?, 1)`, msgHex, uuidHex(testUUID1))
	exec(`INSERT INTO message_client_requests (client_key, created_at, message_id, user_id)
		VALUES ('grp-key-0001', '2026-12-20 08:40:00', ?, 1)`, msgHex)
	exec(`INSERT INTO notifications (id, notification_type, title, message, url,
		is_read, created_at, user_id, conversation_key, unread_count, updated_at,
		unread_slot, related_message_id)
		VALUES ('ng1', 'message', 't', 'm', '/g/', 0, '2026-12-20 08:40:00', 2, ?, 1,
		'2026-12-20 08:40:00', 'u9', ?)`, g1, msgHex)
	status, deleted := env.doJSON(t, http.MethodDelete, "/api/v1/groups/"+testUUID1+"/", tokenAlice, nil)
	wantStatus(t, status, http.StatusOK, deleted)
	if deleted["deleted"] != true || deleted["id"] != testUUID1 {
		t.Fatalf("deleted = %v", deleted)
	}
	for _, query := range []string{
		`SELECT COUNT(*) FROM groups WHERE id = ?`,
	} {
		var count int
		if err := env.store.db.QueryRow(query, uuidHex(testUUID1)).Scan(&count); err != nil {
			t.Fatal(err)
		}
		if count != 0 {
			t.Fatalf("group row remains: %d", count)
		}
	}
	var members, messages, notes, requests int
	if err := env.store.db.QueryRow(`SELECT COUNT(*) FROM group_members WHERE group_id = ?`,
		uuidHex(testUUID1)).Scan(&members); err != nil {
		t.Fatal(err)
	}
	if err := env.store.db.QueryRow(`SELECT COUNT(*) FROM messages WHERE group_id = ?`,
		uuidHex(testUUID1)).Scan(&messages); err != nil {
		t.Fatal(err)
	}
	if err := env.store.db.QueryRow(`SELECT COUNT(*) FROM notifications WHERE id = 'ng1'`).Scan(&notes); err != nil {
		t.Fatal(err)
	}
	if err := env.store.db.QueryRow(`SELECT COUNT(*) FROM message_client_requests WHERE message_id = ?`,
		msgHex).Scan(&requests); err != nil {
		t.Fatal(err)
	}
	if members != 0 || messages != 0 || notes != 0 || requests != 0 {
		t.Fatalf("cascade remains: members=%d messages=%d notes=%d requests=%d",
			members, messages, notes, requests)
	}
}

func TestRESTGroupAvatarAndScopes(t *testing.T) {
	env := newRESTTestEnv(t)
	pngData := testPNGBytes(t)

	// Токен только на чтение групп: GET доступен, мутации — insufficient_scope.
	status, login := env.doJSON(t, http.MethodPost, "/api/v1/auth/login/", "", map[string]any{
		"username": "alice",
		"password": "secret123",
		"scopes":   []string{"groups:read", "channels:read", "messages:write"},
	})
	wantStatus(t, status, http.StatusOK, login)
	readToken, _ := login["token"].(string)
	status, body := env.doJSON(t, http.MethodGet, "/api/v1/groups/", readToken, nil)
	wantStatus(t, status, http.StatusOK, body)
	status, scopeErr := env.doJSON(t, http.MethodPost, "/api/v1/groups/", readToken, map[string]any{
		"name": "Denied",
	})
	wantStatus(t, status, http.StatusForbidden, scopeErr)
	if code := errorCode(t, scopeErr); code != "insufficient_scope" {
		t.Fatalf("code = %q", code)
	}

	// Загрузка аватара: non-multipart/битый файл/без файла/без прав.
	status, notMultipart := env.doJSON(t, http.MethodPost, "/api/v1/groups/"+testUUID1+"/avatar/", tokenAlice, map[string]any{})
	wantStatus(t, status, http.StatusUnsupportedMediaType, notMultipart)
	status, noFile := env.doMultipart(t, "/api/v1/groups/"+testUUID1+"/avatar/", tokenAlice,
		map[string]string{"x": "1"}, "", "", nil)
	wantStatus(t, status, http.StatusBadRequest, noFile)
	if code := errorCode(t, noFile); code != "validation_error" {
		t.Fatalf("code = %q", code)
	}
	status, badImage := env.doMultipart(t, "/api/v1/groups/"+testUUID1+"/avatar/", tokenAlice,
		nil, "avatar", "bad.png", []byte("not an image"))
	wantStatus(t, status, http.StatusBadRequest, badImage)
	if code := errorCode(t, badImage); code != "invalid_avatar" {
		t.Fatalf("code = %q", code)
	}
	status, denied := env.doMultipart(t, "/api/v1/groups/"+testUUID1+"/avatar/", tokenBob,
		nil, "avatar", "pixel.png", pngData)
	wantStatus(t, status, http.StatusForbidden, denied)

	status, uploaded := env.doMultipart(t, "/api/v1/groups/"+testUUID1+"/avatar/", tokenAlice,
		nil, "avatar", "pixel.png", pngData)
	wantStatus(t, status, http.StatusOK, uploaded)
	avatar, _ := groupBody(t, uploaded)["avatar_url"].(string)
	if !strings.HasPrefix(avatar, "/media/group_avatars/") || !strings.HasSuffix(avatar, ".png") {
		t.Fatalf("avatar_url = %q", avatar)
	}
	rel := strings.TrimPrefix(avatar, "/media/")
	stored, err := os.ReadFile(filepath.Join(env.mediaRoot, filepath.FromSlash(rel)))
	if err != nil || !bytes.Equal(stored, pngData) {
		t.Fatalf("stored avatar read: %v", err)
	}

	// Замена удаляет старый файл, remove_avatar удаляет текущий.
	status, replaced := env.doMultipart(t, "/api/v1/groups/"+testUUID1+"/avatar/", tokenAlice,
		nil, "avatar", "pixel2.png", pngData)
	wantStatus(t, status, http.StatusOK, replaced)
	avatar2, _ := groupBody(t, replaced)["avatar_url"].(string)
	if avatar2 == avatar {
		t.Fatalf("avatar not replaced: %q", avatar2)
	}
	if _, err := os.Stat(filepath.Join(env.mediaRoot, filepath.FromSlash(strings.TrimPrefix(avatar, "/media/")))); !os.IsNotExist(err) {
		t.Fatalf("old avatar still exists: %v", err)
	}
	status, removed := env.doJSON(t, http.MethodPatch, "/api/v1/groups/"+testUUID1+"/", tokenAlice, map[string]any{
		"remove_avatar": true,
	})
	wantStatus(t, status, http.StatusOK, removed)
	if groupBody(t, removed)["avatar_url"] != "/static/default_group_avatar.png" {
		t.Fatalf("avatar not removed: %v", removed)
	}
	if _, err := os.Stat(filepath.Join(env.mediaRoot, filepath.FromSlash(strings.TrimPrefix(avatar2, "/media/")))); !os.IsNotExist(err) {
		t.Fatalf("current avatar still exists: %v", err)
	}
}

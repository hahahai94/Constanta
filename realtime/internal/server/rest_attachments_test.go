package server

import (
	"bytes"
	"image"
	"image/color"
	"image/jpeg"
	"image/png"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"testing"
)

func tinyJPEG(t *testing.T) []byte {
	t.Helper()
	img := image.NewRGBA(image.Rect(0, 0, 4, 4))
	for y := 0; y < 4; y++ {
		for x := 0; x < 4; x++ {
			img.Set(x, y, color.RGBA{R: uint8(30 * x), G: uint8(40 * y), B: 90, A: 255})
		}
	}
	var buf bytes.Buffer
	if err := jpeg.Encode(&buf, img, &jpeg.Options{Quality: 75}); err != nil {
		t.Fatalf("encode jpeg: %v", err)
	}
	return buf.Bytes()
}

func largePNGBytes(t *testing.T, width, height int) []byte {
	t.Helper()
	img := image.NewRGBA(image.Rect(0, 0, width, height))
	for y := 0; y < height; y++ {
		for x := 0; x < width; x++ {
			img.Set(x, y, color.RGBA{R: uint8(x % 256), G: uint8(y % 256), B: 120, A: 255})
		}
	}
	var buf bytes.Buffer
	if err := png.Encode(&buf, img); err != nil {
		t.Fatalf("encode png: %v", err)
	}
	return buf.Bytes()
}

func rawGET(t *testing.T, url, token string) *http.Response {
	t.Helper()
	req, err := http.NewRequest(http.MethodGet, url, nil)
	if err != nil {
		t.Fatalf("new request: %v", err)
	}
	if token != "" {
		req.Header.Set("Authorization", "Bearer "+token)
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("GET %s: %v", url, err)
	}
	return resp
}

func TestRESTAttachmentAccessAndModes(t *testing.T) {
	env := newRESTTestEnv(t)
	content := []byte("attachment-payload-123")
	relPath := "uploads/pic.png"
	if err := os.MkdirAll(filepath.Join(env.mediaRoot, "uploads"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(env.mediaRoot, filepath.FromSlash(relPath)), content, 0o644); err != nil {
		t.Fatal(err)
	}
	previewData := tinyJPEG(t)
	if err := os.MkdirAll(filepath.Join(env.mediaRoot, "previews"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(env.mediaRoot, "previews", "att_hash_1.jpg"), previewData, 0o644); err != nil {
		t.Fatal(err)
	}

	exec := func(query string, args ...any) {
		t.Helper()
		if _, err := env.store.db.Exec(query, args...); err != nil {
			t.Fatalf("exec %q: %v", query, err)
		}
	}
	// direct bob->alice (testUUID1): доступен bob и alice, недоступен dave.
	exec(`INSERT INTO messages (id, mentions, content, attachment_type, attachment,
		attachment_hash, attachment_original_name, attachment_size, is_read,
		is_deleted, created_at, updated_at, receiver_id, sender_id)
		VALUES (?, '[]', '', 'image', ?, 'att_hash_1', 'photo.png', ?, 0, 0,
		'2026-12-20 08:33:00', '2026-12-20 08:33:00', 1, 2)`,
		uuidHex(testUUID1), relPath, len(content))
	// group g1 (testUUID3 -> group): доступен участникам группы (alice, bob, dave).
	exec(`INSERT INTO messages (id, mentions, content, attachment_type, attachment,
		attachment_hash, attachment_original_name, attachment_size, is_read,
		is_deleted, created_at, updated_at, group_id, receiver_id, sender_id)
		VALUES (?, '[]', '', 'file', ?, 'att_hash_2', 'doc.txt', ?, 0, 0,
		'2026-12-20 08:34:00', '2026-12-20 08:34:00', ?, NULL, 1)`,
		uuidHex(testUUID3), relPath, len(content), uuidHex(testUUID1))
	// приватный канал ch1: bob участник, alice нет.
	exec(`INSERT INTO messages (id, mentions, content, attachment_type, attachment,
		attachment_hash, attachment_original_name, attachment_size, is_read,
		is_deleted, created_at, updated_at, channel_id, receiver_id, sender_id)
		VALUES (?, '[]', '', 'file', ?, 'att_hash_3', 'doc.txt', ?, 0, 0,
		'2026-12-20 09:00:00', '2026-12-20 09:00:00', ?, NULL, 2)`,
		uuidHex("44444444-4444-4444-4444-444444444444"), relPath, len(content), uuidHex(testUUID1))
	// публичный канал ch2: доступен любому аутентифицированному.
	exec(`INSERT INTO messages (id, mentions, content, attachment_type, attachment,
		attachment_hash, attachment_original_name, attachment_size, is_read,
		is_deleted, created_at, updated_at, channel_id, receiver_id, sender_id)
		VALUES (?, '[]', '', 'file', ?, 'att_hash_4', 'doc.txt', ?, 0, 0,
		'2026-12-20 09:01:00', '2026-12-20 09:01:00', ?, NULL, 2)`,
		uuidHex("55555555-5555-5555-5555-555555555555"), relPath, len(content), uuidHex(testUUID2))
	// сообщение от бота (id 5) alice — проверка /openapi/v1/.
	exec(`INSERT INTO messages (id, mentions, content, attachment_type, attachment,
		attachment_hash, attachment_original_name, attachment_size, is_read,
		is_deleted, created_at, updated_at, receiver_id, sender_id)
		VALUES (?, '[]', '', 'file', ?, 'att_hash_5', 'doc.txt', ?, 0, 0,
		'2026-12-20 09:02:00', '2026-12-20 09:02:00', 1, 5)`,
		uuidHex("66666666-6666-6666-6666-666666666666"), relPath, len(content))

	base := env.server.URL
	directURL := base + "/api/v1/attachments/" + testUUID1 + "/"
	groupURL := base + "/api/v1/attachments/" + testUUID3 + "/"
	privateURL := base + "/api/v1/attachments/44444444-4444-4444-4444-444444444444/"
	publicURL := base + "/api/v1/attachments/55555555-5555-5555-5555-555555555555/"
	botMsgURL := base + "/openapi/v1/attachments/66666666-6666-6666-6666-666666666666/"

	// Скачивание: Content-Type по расширению, attachment, nosniff, байты совпадают.
	resp := rawGET(t, directURL, tokenAlice)
	body := make([]byte, len(content))
	n, _ := resp.Body.Read(body)
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK || n != len(content) || string(body[:n]) != string(content) {
		t.Fatalf("direct download: status=%d body=%q", resp.StatusCode, body[:n])
	}
	if ct := resp.Header.Get("Content-Type"); ct != "image/png" {
		t.Fatalf("Content-Type = %q", ct)
	}
	if cd := resp.Header.Get("Content-Disposition"); cd != `attachment; filename="photo.png"` {
		t.Fatalf("Content-Disposition = %q", cd)
	}
	if resp.Header.Get("X-Content-Type-Options") != "nosniff" {
		t.Fatalf("nosniff missing")
	}
	if resp.Header.Get("Cache-Control") != "no-store" {
		t.Fatalf("Cache-Control = %q", resp.Header.Get("Cache-Control"))
	}

	// Отправитель тоже имеет доступ.
	resp = rawGET(t, directURL, tokenBob)
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("sender access status = %d", resp.StatusCode)
	}

	// inline=1 для image.
	resp = rawGET(t, directURL+"?inline=1", tokenAlice)
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("inline status = %d", resp.StatusCode)
	}
	if cd := resp.Header.Get("Content-Disposition"); cd != `inline; filename="photo.png"` {
		t.Fatalf("inline Content-Disposition = %q", cd)
	}

	// inline=1&thumb=1: готовый preview из общего кэша.
	resp = rawGET(t, directURL+"?inline=1&thumb=1", tokenAlice)
	prev, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK || !bytes.Equal(prev, previewData) {
		t.Fatalf("thumb status=%d body=%q", resp.StatusCode, prev)
	}
	if ct := resp.Header.Get("Content-Type"); ct != "image/jpeg" {
		t.Fatalf("thumb Content-Type = %q", ct)
	}
	if cd := resp.Header.Get("Content-Disposition"); cd != `inline; filename="preview.jpg"` {
		t.Fatalf("thumb Content-Disposition = %q", cd)
	}

	// file-вложение не инлайнится даже с inline=1.
	resp = rawGET(t, groupURL+"?inline=1", tokenDave)
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("group member status = %d", resp.StatusCode)
	}
	if cd := resp.Header.Get("Content-Disposition"); cd != `attachment; filename="doc.txt"` {
		t.Fatalf("file inline Content-Disposition = %q", cd)
	}

	// Доступ: посторонний к direct -> 403; участник группы -> 200.
	if resp = rawGET(t, directURL, tokenDave); resp.StatusCode != http.StatusForbidden {
		resp.Body.Close()
		t.Fatalf("stranger status = %d", resp.StatusCode)
	} else {
		resp.Body.Close()
	}
	if resp = rawGET(t, groupURL, tokenBob); resp.StatusCode != http.StatusOK {
		resp.Body.Close()
		t.Fatalf("group admin status = %d", resp.StatusCode)
	} else {
		resp.Body.Close()
	}
	// Приватный канал: alice не участник -> 403, bob -> 200.
	if resp = rawGET(t, privateURL, tokenAlice); resp.StatusCode != http.StatusForbidden {
		resp.Body.Close()
		t.Fatalf("private channel non-member status = %d", resp.StatusCode)
	} else {
		resp.Body.Close()
	}
	if resp = rawGET(t, privateURL, tokenBob); resp.StatusCode != http.StatusOK {
		resp.Body.Close()
		t.Fatalf("private channel member status = %d", resp.StatusCode)
	} else {
		resp.Body.Close()
	}
	// Публичный канал доступен alice.
	if resp = rawGET(t, publicURL, tokenAlice); resp.StatusCode != http.StatusOK {
		resp.Body.Close()
		t.Fatalf("public channel status = %d", resp.StatusCode)
	} else {
		resp.Body.Close()
	}

	// OpenAPI: ключ бота видит вложение своего сообщения; device-токен не
	// принимается на /openapi/v1/, а неверный ключ — 401 invalid_token.
	if resp = rawGET(t, botMsgURL, "ct_botkey"); resp.StatusCode != http.StatusOK {
		resp.Body.Close()
		t.Fatalf("bot attachment status = %d", resp.StatusCode)
	} else {
		resp.Body.Close()
	}
	if resp = rawGET(t, botMsgURL, tokenAlice); resp.StatusCode != http.StatusUnauthorized {
		resp.Body.Close()
		t.Fatalf("device token on openapi status = %d", resp.StatusCode)
	} else {
		resp.Body.Close()
	}

	// Нет вложения / удалённое сообщение / нет файла.
	env.doJSON(t, http.MethodDelete, "/api/v1/messages/"+testUUID3+"/", tokenAlice, nil)
	if resp = rawGET(t, groupURL, tokenAlice); resp.StatusCode != http.StatusNotFound {
		resp.Body.Close()
		t.Fatalf("deleted message status = %d", resp.StatusCode)
	} else {
		resp.Body.Close()
	}
	exec(`UPDATE messages SET attachment = '' WHERE id = ?`, uuidHex(testUUID1))
	resp = rawGET(t, directURL, tokenAlice)
	resp.Body.Close()
	if resp.StatusCode != http.StatusNotFound {
		t.Fatalf("no attachment status = %d", resp.StatusCode)
	}
	exec(`UPDATE messages SET attachment = 'uploads/missing.bin' WHERE id = ?`, uuidHex(testUUID1))
	resp = rawGET(t, directURL, tokenAlice)
	resp.Body.Close()
	if resp.StatusCode != http.StatusNotFound {
		t.Fatalf("missing file status = %d", resp.StatusCode)
	}
}

func TestRESTAttachmentPreviewGeneratedInGo(t *testing.T) {
	env := newRESTTestEnv(t)
	srcPNG := largePNGBytes(t, 1000, 750)
	relPath := "uploads/big.png"
	if err := os.MkdirAll(filepath.Join(env.mediaRoot, "uploads"), 0o755); err != nil {
		t.Fatal(err)
	}
	srcAbs := filepath.Join(env.mediaRoot, filepath.FromSlash(relPath))
	if err := os.WriteFile(srcAbs, srcPNG, 0o644); err != nil {
		t.Fatal(err)
	}
	msgHex := uuidHex("77777777-7777-4777-8777-777777777777")
	if _, err := env.store.db.Exec(`INSERT INTO messages (id, mentions, content, attachment_type, attachment,
		attachment_hash, attachment_original_name, attachment_size, is_read,
		is_deleted, created_at, updated_at, receiver_id, sender_id)
		VALUES (?, '[]', '', 'image', ?, 'preview_hash_big', 'big.png', ?, 0, 0,
		'2026-12-20 09:10:00', '2026-12-20 09:10:00', 1, 2)`,
		msgHex, relPath, len(srcPNG)); err != nil {
		t.Fatal(err)
	}
	url := env.server.URL + "/api/v1/attachments/77777777-7777-4777-8777-777777777777/?inline=1&thumb=1"
	resp := rawGET(t, url, tokenAlice)
	raw, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("thumb status=%d body=%q", resp.StatusCode, raw)
	}
	if ct := resp.Header.Get("Content-Type"); ct != "image/jpeg" {
		t.Fatalf("thumb content-type=%q", ct)
	}
	cfg, err := jpeg.DecodeConfig(bytes.NewReader(raw))
	if err != nil {
		t.Fatalf("decode generated jpeg: %v", err)
	}
	if cfg.Width != 480 || cfg.Height != 360 {
		t.Fatalf("preview size = %dx%d, want 480x360", cfg.Width, cfg.Height)
	}
	previewAbs := filepath.Join(env.mediaRoot, "previews", "preview_hash_big.jpg")
	if st, err := os.Stat(previewAbs); err != nil || st.Size() == 0 {
		t.Fatalf("cached preview missing: %v", err)
	}
	// Кэш живёт отдельно от оригинала: удаление исходника не ломает превью.
	if err := os.Remove(srcAbs); err != nil {
		t.Fatal(err)
	}
	resp = rawGET(t, url, tokenAlice)
	cached, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK || !bytes.Equal(cached, raw) {
		t.Fatalf("cached thumb status=%d differs", resp.StatusCode)
	}
	// Повреждённый кэш перегенерируется из исходника, а без исходника
	// отдаётся 404 preview_unavailable без прокси в Django.
	if err := os.WriteFile(srcAbs, srcPNG, 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(previewAbs, []byte("broken"), 0o644); err != nil {
		t.Fatal(err)
	}
	resp = rawGET(t, url, tokenAlice)
	rebuilt, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK || len(rebuilt) == 0 {
		t.Fatalf("rebuilt thumb status=%d", resp.StatusCode)
	}
	if _, err := jpeg.DecodeConfig(bytes.NewReader(rebuilt)); err != nil {
		t.Fatalf("rebuilt jpeg invalid: %v", err)
	}
	if err := os.Remove(srcAbs); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(previewAbs, []byte("broken"), 0o644); err != nil {
		t.Fatal(err)
	}
	resp = rawGET(t, url, tokenAlice)
	body := restCheckResponse(t, resp)
	if resp.StatusCode != http.StatusNotFound || errorCode(t, body) != "preview_unavailable" {
		t.Fatalf("missing source status=%d body=%v", resp.StatusCode, body)
	}
}

func TestContentDispositionHeader(t *testing.T) {
	if got := contentDispositionHeader(`photo.png`, "inline"); got != `inline; filename="photo.png"` {
		t.Fatalf("ascii header = %q", got)
	}
	got := contentDispositionHeader("фото 1.png", "attachment")
	want := `attachment; filename="???? 1.png"; filename*=UTF-8''%D1%84%D0%BE%D1%82%D0%BE%201.png`
	if got != want {
		t.Fatalf("utf8 header = %q, want %q", got, want)
	}
	if got := contentDispositionHeader("", "attachment"); got != `attachment; filename="file"` {
		t.Fatalf("empty header = %q", got)
	}
}

package server

import (
	"bytes"
	"compress/zlib"
	"encoding/json"
	"testing"
	"time"
)

// buildDjangoSessionData собирает session_data тем же форматом, что
// SessionStore.encode: signing.dumps(JSON, compress=True) + TimestampSigner.
func buildDjangoSessionData(t *testing.T, secret string, data map[string]any) string {
	t.Helper()
	raw, err := json.Marshal(data)
	if err != nil {
		t.Fatalf("marshal session: %v", err)
	}
	var compressed bytes.Buffer
	zw := zlib.NewWriter(&compressed)
	if _, err := zw.Write(raw); err != nil {
		t.Fatalf("zlib write: %v", err)
	}
	if err := zw.Close(); err != nil {
		t.Fatalf("zlib close: %v", err)
	}
	payload := djangoB64Encode(raw)
	if compressed.Len() < len(raw)-1 {
		payload = "." + djangoB64Encode(compressed.Bytes())
	}
	valuePart := payload + ":" + "1"
	sig := djangoSignerSignature(djangoSessionSalt, valuePart, secret)
	return valuePart + ":" + sig
}

func insertTestSession(t *testing.T, store *Store, key string, data map[string]any, secret string, expires time.Time) {
	t.Helper()
	encoded := buildDjangoSessionData(t, secret, data)
	if _, err := store.db.Exec(`INSERT INTO django_session (session_key, session_data, expire_date) VALUES (?, ?, ?)`,
		key, encoded, formatDBTime(expires.UTC())); err != nil {
		t.Fatalf("insert session: %v", err)
	}
}

func TestDjangoSessionDecodeRoundTrip(t *testing.T) {
	secret := "test-secret"
	data := map[string]any{
		"_auth_user_id":      1,
		"_auth_user_backend": "django.contrib.auth.backends.ModelBackend",
		"_auth_user_hash":    "abc",
	}
	encoded := buildDjangoSessionData(t, secret, data)
	decoded, err := djangoDecodeSessionData(encoded, secret)
	if err != nil {
		t.Fatalf("decode: %v", err)
	}
	if id, ok := jsonSessionUserID(decoded["_auth_user_id"]); !ok || id != 1 {
		t.Fatalf("decoded id = %v", decoded["_auth_user_id"])
	}
	if decoded["_auth_user_hash"] != "abc" {
		t.Fatalf("decoded hash = %v", decoded["_auth_user_hash"])
	}
	if _, err := djangoDecodeSessionData(encoded+"x", secret); err == nil {
		t.Fatal("tampered signature accepted")
	}
	// Несжатый вариант (Django его тоже принимает) декодируется.
	plain := djangoSignerSignature(djangoSessionSalt, "e30:1", secret)
	if _, err := djangoDecodeSessionData("e30:1:"+plain, secret); err != nil {
		t.Fatalf("plain decode: %v", err)
	}
}

func TestAuthenticatorSessionLocal(t *testing.T) {
	store := openTestStore(t)
	secret := "test-secret"
	if _, err := store.db.Exec(`UPDATE users SET password = 'hash1' WHERE id = 1`); err != nil {
		t.Fatal(err)
	}
	if _, err := store.db.Exec(`UPDATE users SET password = 'hash2' WHERE id = 4`); err != nil {
		t.Fatal(err)
	}
	if _, err := store.db.Exec(`UPDATE users SET banned_at = '2026-12-20 09:00:00', password = 'hash3' WHERE id = 2`); err != nil {
		t.Fatal(err)
	}
	if _, err := store.db.Exec(`UPDATE users SET password = 'hash5' WHERE id = 5`); err != nil {
		t.Fatal(err)
	}
	authHash := func(pw string) string { return djangoSessionAuthHash(pw, secret) }
	now := time.Now().UTC()

	insertTestSession(t, store, "good-session", map[string]any{
		"_auth_user_id": "1", "_auth_user_hash": authHash("hash1"),
	}, secret, now.Add(time.Hour))
	insertTestSession(t, store, "expired-session", map[string]any{
		"_auth_user_id": 1, "_auth_user_hash": authHash("hash1"),
	}, secret, now.Add(-time.Hour))
	insertTestSession(t, store, "wrong-hash-session", map[string]any{
		"_auth_user_id": 1, "_auth_user_hash": authHash("old-password"),
	}, secret, now.Add(time.Hour))
	insertTestSession(t, store, "bot-session", map[string]any{
		"_auth_user_id": 5, "_auth_user_hash": authHash("hash5"),
	}, secret, now.Add(time.Hour))
	insertTestSession(t, store, "banned-session", map[string]any{
		"_auth_user_id": 2, "_auth_user_hash": authHash("hash3"),
	}, secret, now.Add(time.Hour))
	insertTestSession(t, store, "disabled-session", map[string]any{
		"_auth_user_id": 3, "_auth_user_hash": authHash("!"),
	}, secret, now.Add(time.Hour))
	// Неверный SECRET_KEY не проходит подпись.
	if _, err := store.db.Exec(`INSERT INTO django_session (session_key, session_data, expire_date) VALUES (?, ?, ?)`,
		"foreign-secret", buildDjangoSessionData(t, "other-secret", map[string]any{
			"_auth_user_id": 1, "_auth_user_hash": authHash("hash1"),
		}), formatDBTime(now.Add(time.Hour))); err != nil {
		t.Fatal(err)
	}

	auth := NewAuthenticator(store, Config{DjangoSecretKey: secret})
	ctx := t.Context()
	ident, apiErr := auth.Authenticate(ctx, credentials{SessionID: "good-session", viaCookie: true})
	if apiErr != nil {
		t.Fatalf("good session: %+v", apiErr)
	}
	if ident.UserID != 1 || ident.Kind != "session" || ident.DisplayName != "AliceNick" || ident.IsBot {
		t.Fatalf("identity: %+v", ident)
	}
	if apiErr := auth.Revalidate(ctx, ident); apiErr != nil {
		t.Fatalf("revalidate good: %+v", apiErr)
	}

	for _, key := range []string{"missing-session", "expired-session", "wrong-hash-session", "bot-session", "foreign-secret"} {
		_, err := auth.Authenticate(ctx, credentials{SessionID: key, viaCookie: true})
		if err == nil || err.Status != 401 || err.Code != "unauthorized" {
			t.Fatalf("%s: want 401 unauthorized, got %+v", key, err)
		}
	}
	for _, key := range []string{"banned-session", "disabled-session"} {
		_, err := auth.Authenticate(ctx, credentials{SessionID: key, viaCookie: true})
		if err == nil || err.Status != 403 || err.Code != "forbidden" {
			t.Fatalf("%s: want 403 forbidden, got %+v", key, err)
		}
	}
	// Смена пароля инвалидирует активную сессию при ревалидации.
	if _, err := store.db.Exec(`UPDATE users SET password = 'changed' WHERE id = 1`); err != nil {
		t.Fatal(err)
	}
	if apiErr := auth.Revalidate(ctx, ident); apiErr == nil || apiErr.Status != 401 {
		t.Fatalf("revalidate after password change: %+v", apiErr)
	}
	// Без секрета конфигурация не позволяет проверить сессию.
	noSecret := NewAuthenticator(store, Config{})
	if _, err := noSecret.Authenticate(ctx, credentials{SessionID: "good-session", viaCookie: true}); err == nil || err.Status != 503 {
		t.Fatalf("missing secret: %+v", err)
	}
}

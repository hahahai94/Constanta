package server

import (
	"encoding/hex"
	"net/http"
	"os"
	"strings"
	"testing"
	"time"
)

func TestRESTNative404And405Autonomy(t *testing.T) {
	env := newRESTTestEnv(t)

	// Неизвестные пути под API-префиксами — нативный JSON 404, без прокси.
	for _, path := range []string{
		"/api/v1/no-such-endpoint/",
		"/api/v1/",
		"/api/v1/messages/not-a-uuid/",
		"/openapi/v1/unknown/",
		"/openapi/v1/me/devices/",
	} {
		resp := rawGET(t, env.server.URL+path, tokenAlice)
		body := restCheckResponse(t, resp)
		if resp.StatusCode != http.StatusNotFound || errorCode(t, body) != "not_found" {
			t.Fatalf("%s: status=%d body=%v", path, resp.StatusCode, body)
		}
		if resp.Header.Get("Cache-Control") != "no-store" {
			t.Fatalf("%s: Cache-Control=%q", path, resp.Header.Get("Cache-Control"))
		}
	}

	// Неверный метод: сначала аутентификация, затем 405 с Allow и details.allowed.
	resp := rawGET(t, env.server.URL+"/api/v1/messages/", tokenAlice)
	body := restCheckResponse(t, resp)
	if resp.StatusCode != http.StatusMethodNotAllowed || errorCode(t, body) != "method_not_allowed" {
		t.Fatalf("GET /messages/: status=%d body=%v", resp.StatusCode, body)
	}
	if resp.Header.Get("Allow") != "POST" {
		t.Fatalf("Allow=%q, want POST", resp.Header.Get("Allow"))
	}
	errObj := body["error"].(map[string]any)
	allowed := errObj["details"].(map[string]any)["allowed"].([]any)
	if len(allowed) != 1 || allowed[0] != "POST" {
		t.Fatalf("details.allowed=%v", allowed)
	}

	// Без токена на том же неверном методе — 401, а не 405.
	resp = rawGET(t, env.server.URL+"/api/v1/messages/", "")
	body = restCheckResponse(t, resp)
	if resp.StatusCode != http.StatusUnauthorized || errorCode(t, body) != "unauthorized" {
		t.Fatalf("unauthenticated wrong method: status=%d body=%v", resp.StatusCode, body)
	}

	// Scope проверяется до проверки метода: POST /me/ с токеном без profile:read
	// даёт 403 insufficient_scope, как декоратор Django.
	status, login := env.doJSON(t, http.MethodPost, "/api/v1/auth/login/", "", map[string]any{
		"username": "alice",
		"password": "secret123",
		"scopes":   []string{"messages:read"},
	})
	wantStatus(t, status, http.StatusOK, login)
	readToken, _ := login["token"].(string)
	resp = rawPostJSON(t, env.server.URL+"/api/v1/me/", readToken, `{}`)
	body = restCheckResponse(t, resp)
	if resp.StatusCode != http.StatusForbidden || errorCode(t, body) != "insufficient_scope" {
		t.Fatalf("POST /me/ without scope: status=%d body=%v", resp.StatusCode, body)
	}

	// Группы/каналы объявляют scopes=[]: неверный метод с любым device-токеном
	// даёт 405, а не 403; для разрешённого GET без groups:read — 403.
	resp = rawGET(t, env.server.URL+"/api/v1/groups/", readToken)
	body = restCheckResponse(t, resp)
	if resp.StatusCode != http.StatusForbidden || errorCode(t, body) != "insufficient_scope" {
		t.Fatalf("GET /groups/ without scope: status=%d body=%v", resp.StatusCode, body)
	}
	req, _ := http.NewRequest(http.MethodPut, env.server.URL+"/api/v1/groups/", strings.NewReader("{}"))
	req.Header.Set("Authorization", "Bearer "+readToken)
	req.Header.Set("Content-Type", "application/json")
	putResp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	body = restCheckResponse(t, putResp)
	if putResp.StatusCode != http.StatusMethodNotAllowed || putResp.Header.Get("Allow") != "GET, POST" {
		t.Fatalf("PUT /groups/: status=%d allow=%q body=%v", putResp.StatusCode, putResp.Header.Get("Allow"), body)
	}

	// OpenAPI: device-токен не подходит даже для существующего пути (401 до 405),
	// ключ бота на неверный метод получает 405.
	resp = rawGET(t, env.server.URL+"/openapi/v1/me/", tokenAlice)
	body = restCheckResponse(t, resp)
	if resp.StatusCode != http.StatusUnauthorized {
		t.Fatalf("device token on openapi: status=%d body=%v", resp.StatusCode, body)
	}
	req, _ = http.NewRequest(http.MethodPost, env.server.URL+"/openapi/v1/me/", strings.NewReader("{}"))
	req.Header.Set("Authorization", "Bearer ct_botkey")
	resp, err = http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	body = restCheckResponse(t, resp)
	if resp.StatusCode != http.StatusMethodNotAllowed || resp.Header.Get("Allow") != "GET" {
		t.Fatalf("bot wrong method: status=%d allow=%q body=%v", resp.StatusCode, resp.Header.Get("Allow"), body)
	}

	// Вне /api/v1/ и /openapi/v1/ Go по-прежнему проксирует в Django;
	// без доступного Django это 502 JSON, а не 404.
	resp = rawGET(t, env.server.URL+"/some/page/", "")
	body = restCheckResponse(t, resp)
	if resp.StatusCode != http.StatusBadGateway || errorCode(t, body) != "internal_error" {
		t.Fatalf("non-api proxy: status=%d body=%v", resp.StatusCode, body)
	}
}

func rawGetWithToken(t *testing.T, url, token string) *http.Response {
	t.Helper()
	req, err := http.NewRequest(http.MethodGet, url, nil)
	if err != nil {
		t.Fatal(err)
	}
	if token != "" {
		req.Header.Set("Authorization", "Bearer "+token)
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	return resp
}

func rawPostJSON(t *testing.T, url, token, payload string) *http.Response {
	t.Helper()
	req, err := http.NewRequest(http.MethodPost, url, strings.NewReader(payload))
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set("Authorization", "Bearer "+token)
	req.Header.Set("Content-Type", "application/json")
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	return resp
}

func TestDjangoPickleIntEncoding(t *testing.T) {
	cases := map[int64]string{
		1:       "80054b012e",
		256:     "80059504000000000000004d00012e",
		300:     "80059504000000000000004d2c012e",
		70000:   "80059506000000000000004a701101002e",
		1 << 40: "80059509000000000000008a060000000000012e",
	}
	for value, wantHex := range cases {
		got := encodeDjangoPickleInt(value)
		if hex.EncodeToString(got) != wantHex {
			t.Fatalf("encode %d = %x, want %s", value, got, wantHex)
		}
		decoded, ok := decodeDjangoPickleInt(got)
		if !ok || decoded != value {
			t.Fatalf("decode %d = (%d,%v)", value, decoded, ok)
		}
	}
	for _, value := range []int64{0, 2, 10, 255, 65535, 65536, 1<<31 - 1, 1 << 31, -1, -300, -1 << 40} {
		raw := encodeDjangoPickleInt(value)
		decoded, ok := decodeDjangoPickleInt(raw)
		if !ok || decoded != value {
			t.Fatalf("roundtrip %d = (%d,%v) raw=%x", value, decoded, ok, raw)
		}
	}
	if _, ok := decodeDjangoPickleInt([]byte("not-pickle")); ok {
		t.Fatal("garbage decoded as int")
	}
}

func TestRESTRateLimiterRedisShared(t *testing.T) {
	url := strings.TrimSpace(os.Getenv("TEST_REDIS_URL"))
	if url == "" {
		url = "redis://127.0.0.1:6379/9"
	}
	cfg := Config{RateLimitRedisURL: url, RateLimitKeyPrefix: ":1:ratelimit:"}
	limiter := newRateLimiterWithConfig(cfg, nil)
	if limiter.redis == nil {
		t.Fatal("redis client not configured")
	}
	ctx := t.Context()
	if err := limiter.redis.Ping(ctx).Err(); err != nil {
		t.Skipf("redis %s unavailable: %v", url, err)
	}
	key := "go-test:" + time.Now().UTC().Format("20060102150405.000000000")
	t.Cleanup(func() { _ = limiter.redis.Del(ctx, limiter.prefix+key).Err() })

	if !limiter.allow(key, 2, time.Minute, time.Time{}) {
		t.Fatal("1st allow rejected")
	}
	if !limiter.allow(key, 2, time.Minute, time.Time{}) {
		t.Fatal("2nd allow rejected")
	}
	if limiter.allow(key, 2, time.Minute, time.Time{}) {
		t.Fatal("3rd allow passed limit")
	}
	raw, err := limiter.redis.Get(ctx, limiter.prefix+key).Bytes()
	if err != nil {
		t.Fatalf("redis get: %v", err)
	}
	if value, ok := decodeDjangoPickleInt(raw); !ok || value != 3 {
		t.Fatalf("stored counter = (%d,%v) raw=%x", value, ok, raw)
	}
	ttl, err := limiter.redis.TTL(ctx, limiter.prefix+key).Result()
	if err != nil || ttl <= 0 || ttl > time.Minute {
		t.Fatalf("ttl = %v err=%v", ttl, err)
	}
	// Второй инстанс видит тот же счётчик и тот же лимит.
	other := newRateLimiterWithConfig(cfg, nil)
	if other.allow(key, 2, time.Minute, time.Time{}) {
		t.Fatal("second instance bypassed shared limit")
	}
	if other.peek(key, 2, time.Now()) {
		t.Fatal("peek should be false at limit")
	}
	other.clear(key)
	if !limiter.allow(key, 2, time.Minute, time.Time{}) {
		t.Fatal("allow after clear failed")
	}
}

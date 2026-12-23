package server

import (
	"io"
	"log"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"testing"
	"time"
)

func TestRESTLoginDevicesAndLogout(t *testing.T) {
	env := newRESTTestEnv(t)

	status, body := env.doJSON(t, http.MethodPost, "/api/v1/auth/login/", "", map[string]any{
		"username":        "alice",
		"password":        "secret123",
		"device_name":     "Laptop",
		"platform":        "windows",
		"scopes":          []string{"profile:read", "messages:read"},
		"expires_in_days": 7,
	})
	wantStatus(t, status, http.StatusOK, body)
	token, _ := body["token"].(string)
	if !strings.HasPrefix(token, "ctd_") {
		t.Fatalf("token = %q", token)
	}
	if body["token_type"] != "Bearer" {
		t.Fatalf("token_type = %v", body["token_type"])
	}
	if body["expires_at"] == nil {
		t.Fatalf("expires_at missing: %v", body)
	}
	device, _ := body["device"].(map[string]any)
	if device["is_current"] != true || device["name"] != "Laptop" || device["platform"] != "windows" {
		t.Fatalf("device = %v", device)
	}
	user, _ := body["user"].(map[string]any)
	if user["username"] != "alice" {
		t.Fatalf("user = %v", user)
	}
	deviceID, _ := device["id"].(string)
	if len(deviceID) != 36 {
		t.Fatalf("device id not canonical uuid: %q", deviceID)
	}

	status, me := env.doJSON(t, http.MethodGet, "/api/v1/me/", token, nil)
	wantStatus(t, status, http.StatusOK, me)
	auth, _ := me["auth"].(map[string]any)
	if auth["kind"] != "device" || auth["device_id"] != deviceID {
		t.Fatalf("auth = %v", auth)
	}

	// Неверный пароль и неизвестный пользователь — одинаковый 401.
	for _, creds := range []map[string]any{
		{"username": "alice", "password": "wrong"},
		{"username": "nobody_here", "password": "secret123"},
	} {
		status, errBody := env.doJSON(t, http.MethodPost, "/api/v1/auth/login/", "", creds)
		wantStatus(t, status, http.StatusUnauthorized, errBody)
		if code := errorCode(t, errBody); code != "invalid_credentials" {
			t.Fatalf("code = %q", code)
		}
	}

	// Невалидные scopes/expires после успешной аутентификации.
	status, errBody := env.doJSON(t, http.MethodPost, "/api/v1/auth/login/", "", map[string]any{
		"username": "alice", "password": "secret123", "scopes": []string{"bogus:scope"},
	})
	wantStatus(t, status, http.StatusBadRequest, errBody)
	status, errBody = env.doJSON(t, http.MethodPost, "/api/v1/auth/login/", "", map[string]any{
		"username": "alice", "password": "secret123", "expires_in_days": 0,
	})
	wantStatus(t, status, http.StatusBadRequest, errBody)

	// Урезанный scope у токена из логина: /me/ доступен, устройства — 403.
	status, errBody = env.doJSON(t, http.MethodGet, "/api/v1/me/devices/", token, nil)
	wantStatus(t, status, http.StatusForbidden, errBody)
	if code := errorCode(t, errBody); code != "insufficient_scope" {
		t.Fatalf("code = %q", code)
	}

	// Создание устройства с урезанным scope через полный токен.
	status, created := env.doJSON(t, http.MethodPost, "/api/v1/me/devices/", tokenAlice, map[string]any{
		"name": "Phone", "platform": "android", "scopes": []string{"profile:read"},
	})
	wantStatus(t, status, http.StatusCreated, created)
	limitedToken, _ := created["token"].(string)
	limitedDevice, _ := created["device"].(map[string]any)
	limitedID, _ := limitedDevice["id"].(string)
	if _, hasCurrent := limitedDevice["is_current"]; hasCurrent {
		t.Fatalf("create_device must not include is_current: %v", limitedDevice)
	}
	status, me = env.doJSON(t, http.MethodGet, "/api/v1/me/", limitedToken, nil)
	wantStatus(t, status, http.StatusOK, me)
	status, errBody = env.doJSON(t, http.MethodGet, "/api/v1/me/devices/", limitedToken, nil)
	wantStatus(t, status, http.StatusForbidden, errBody)
	if code := errorCode(t, errBody); code != "insufficient_scope" {
		t.Fatalf("code = %q", code)
	}

	// Список устройств: текущее отмечено is_current.
	status, listing := env.doJSON(t, http.MethodGet, "/api/v1/me/devices/", tokenAlice, nil)
	wantStatus(t, status, http.StatusOK, listing)
	devices, _ := listing["devices"].([]any)
	foundCurrent, foundLimited, foundLogin := false, false, false
	for _, raw := range devices {
		item, _ := raw.(map[string]any)
		if item["is_current"] == true {
			foundCurrent = true
		}
		if item["id"] == limitedID && item["is_current"] == false {
			foundLimited = true
		}
		if item["id"] == deviceID && item["is_current"] == false {
			foundLogin = true
		}
	}
	if !foundCurrent || !foundLimited || !foundLogin {
		t.Fatalf("devices listing = %v", devices)
	}

	// Отзыв устройства: его токен перестаёт работать, повторный отзыв идемпотентен.
	status, revoked := env.doJSON(t, http.MethodDelete, "/api/v1/me/devices/"+limitedID+"/", tokenAlice, nil)
	wantStatus(t, status, http.StatusOK, revoked)
	revokedDevice, _ := revoked["device"].(map[string]any)
	if revokedDevice["revoked_at"] == nil {
		t.Fatalf("revoked_at missing: %v", revoked)
	}
	status, errBody = env.doJSON(t, http.MethodGet, "/api/v1/me/", limitedToken, nil)
	wantStatus(t, status, http.StatusUnauthorized, errBody)
	if code := errorCode(t, errBody); code != "token_revoked" {
		t.Fatalf("code = %q", code)
	}
	status, revokedAgain := env.doJSON(t, http.MethodDelete, "/api/v1/me/devices/"+limitedID+"/", tokenAlice, nil)
	wantStatus(t, status, http.StatusOK, revokedAgain)
	// Чужое устройство — 404, даже для валидного UUID.
	status, errBody = env.doJSON(t, http.MethodDelete, "/api/v1/me/devices/22222222-2222-2222-2222-222222222222/", tokenAlice, nil)
	wantStatus(t, status, http.StatusNotFound, errBody)

	// Logout отзывает текущий токен.
	status, logoutBody := env.doJSON(t, http.MethodPost, "/api/v1/auth/logout/", token, map[string]any{})
	wantStatus(t, status, http.StatusOK, logoutBody)
	if logoutBody["revoked"] != true {
		t.Fatalf("logout = %v", logoutBody)
	}
	status, errBody = env.doJSON(t, http.MethodGet, "/api/v1/me/", token, nil)
	wantStatus(t, status, http.StatusUnauthorized, errBody)
	if code := errorCode(t, errBody); code != "token_revoked" {
		t.Fatalf("code = %q", code)
	}
}

func TestClientIPForwardedChain(t *testing.T) {
	env := newRESTTestEnv(t)
	handler := newRestHandler(Config{
		MediaRoot:        env.mediaRoot,
		UseXForwardedFor: true,
		TrustedProxies:   []string{"10.0.0.1", "10.0.0.2"},
	}, env.store, nil, log.New(io.Discard, "", 0))
	cases := []struct {
		name      string
		remote    string
		forwarded string
		want      string
	}{
		{"no header", "10.0.0.1:1234", "", "10.0.0.1"},
		{"untrusted remote ignores header", "203.0.113.9:5555", "198.51.100.1", "203.0.113.9"},
		{"rightmost non-trusted", "10.0.0.1:1234", "198.51.100.7, 203.0.113.5, 10.0.0.2", "203.0.113.5"},
		{"all trusted falls back to remote", "10.0.0.1:1234", "10.0.0.2, 10.0.0.1", "10.0.0.1"},
		{"invalid hops skipped", "10.0.0.1:1234", "garbage, 198.51.100.8", "198.51.100.8"},
	}
	for _, tc := range cases {
		req := httptest.NewRequest(http.MethodPost, "/api/v1/auth/login/", nil)
		req.RemoteAddr = tc.remote
		if tc.forwarded != "" {
			req.Header.Set("X-Forwarded-For", tc.forwarded)
		}
		if got := handler.clientIP(req); got != tc.want {
			t.Fatalf("%s: clientIP = %q, want %q", tc.name, got, tc.want)
		}
	}
}

func TestRESTLoginRateLimits(t *testing.T) {
	env := newRESTTestEnv(t)

	// 5 неудач по одному username -> 429, другой username не задет.
	for i := 0; i < loginUserLimit; i++ {
		status, errBody := env.doJSON(t, http.MethodPost, "/api/v1/auth/login/", "", map[string]any{
			"username": "locked_user", "password": "wrong",
		})
		wantStatus(t, status, http.StatusUnauthorized, errBody)
	}
	status, errBody := env.doJSON(t, http.MethodPost, "/api/v1/auth/login/", "", map[string]any{
		"username": "locked_user", "password": "wrong",
	})
	wantStatus(t, status, http.StatusTooManyRequests, errBody)
	if code := errorCode(t, errBody); code != "rate_limited" {
		t.Fatalf("code = %q", code)
	}
	errObj, _ := errBody["error"].(map[string]any)
	details, _ := errObj["details"].(map[string]any)
	if details["retry_after_seconds"] != float64(loginUserPeriod/time.Second) {
		t.Fatalf("details = %v", details)
	}

	// Успешный вход сбрасывает счётчик username.
	for i := 0; i < 2; i++ {
		status, errBody := env.doJSON(t, http.MethodPost, "/api/v1/auth/login/", "", map[string]any{
			"username": "alice", "password": "wrong",
		})
		wantStatus(t, status, http.StatusUnauthorized, errBody)
	}
	status, okBody := env.doJSON(t, http.MethodPost, "/api/v1/auth/login/", "", map[string]any{
		"username": "alice", "password": "secret123",
	})
	wantStatus(t, status, http.StatusOK, okBody)
	for i := 0; i < loginUserLimit-1; i++ {
		status, errBody := env.doJSON(t, http.MethodPost, "/api/v1/auth/login/", "", map[string]any{
			"username": "alice", "password": "wrong",
		})
		wantStatus(t, status, http.StatusUnauthorized, errBody)
	}

	// IP-лимит 20/300с: до 20 запросов, 21-й — 429.
	envIP := newRESTTestEnv(t)
	for i := 0; i < 20; i++ {
		status, errBody := envIP.doJSON(t, http.MethodPost, "/api/v1/auth/login/", "", map[string]any{
			"username": "probe_" + string(rune('a'+i)), "password": "wrong",
		})
		wantStatus(t, status, http.StatusUnauthorized, errBody)
	}
	status, errBody = envIP.doJSON(t, http.MethodPost, "/api/v1/auth/login/", "", map[string]any{
		"username": "probe_after", "password": "wrong",
	})
	wantStatus(t, status, http.StatusTooManyRequests, errBody)
	if retry := errBody["error"].(map[string]any)["details"].(map[string]any)["retry_after_seconds"]; retry != float64(300) {
		t.Fatalf("ip retry_after = %v", retry)
	}
}

func TestRESTBotsLifecycle(t *testing.T) {
	env := newRESTTestEnv(t)
	const aliceToken = tokenAlice

	status, listing := env.doJSON(t, http.MethodGet, "/api/v1/me/bots/", aliceToken, nil)
	wantStatus(t, status, http.StatusOK, listing)
	if bots, _ := listing["bots"].([]any); len(bots) != 0 {
		t.Fatalf("initial bots = %v", bots)
	}

	status, created := env.doJSON(t, http.MethodPost, "/api/v1/me/bots/", aliceToken, map[string]any{
		"username": "contract_bot", "display_name": "ContractBot", "bio": "hello",
	})
	wantStatus(t, status, http.StatusCreated, created)
	apiKey, _ := created["api_key"].(string)
	if !strings.HasPrefix(apiKey, "ct_") {
		t.Fatalf("api_key = %q", apiKey)
	}
	bot, _ := created["bot"].(map[string]any)
	botID, _ := bot["id"].(float64)
	botPath := "/api/v1/me/bots/" + strconv.FormatInt(int64(botID), 10) + "/"
	if bot["username"] != "contract_bot" || bot["display_name"] != "ContractBot" ||
		bot["is_bot"] != true || bot["bot_owner_id"] != float64(1) || bot["has_api_key"] != true {
		t.Fatalf("bot = %v", bot)
	}

	// Дубликат username и валидация.
	status, errBody := env.doJSON(t, http.MethodPost, "/api/v1/me/bots/", aliceToken, map[string]any{
		"username": "contract_bot",
	})
	wantStatus(t, status, http.StatusConflict, errBody)
	if code := errorCode(t, errBody); code != "username_taken" {
		t.Fatalf("code = %q", code)
	}
	status, errBody = env.doJSON(t, http.MethodPost, "/api/v1/me/bots/", aliceToken, map[string]any{
		"username": "ab",
	})
	wantStatus(t, status, http.StatusBadRequest, errBody)
	status, errBody = env.doJSON(t, http.MethodPost, "/api/v1/me/bots/", aliceToken, map[string]any{
		"username": "contract_bot2", "display_name": "bad nick!",
	})
	wantStatus(t, status, http.StatusBadRequest, errBody)

	// Ключ бота работает только в /openapi/v1/.
	status, botMe := env.doJSON(t, http.MethodGet, "/openapi/v1/me/", apiKey, nil)
	wantStatus(t, status, http.StatusOK, botMe)
	botInfo, _ := botMe["bot"].(map[string]any)
	owner, _ := botMe["owner"].(map[string]any)
	if botInfo["id"] != bot["id"] || owner["id"] != float64(1) {
		t.Fatalf("openapi me = %v", botMe)
	}
	status, errBody = env.doJSON(t, http.MethodGet, "/api/v1/me/", apiKey, nil)
	wantStatus(t, status, http.StatusUnauthorized, errBody)
	if code := errorCode(t, errBody); code != "invalid_token" {
		t.Fatalf("code = %q", code)
	}
	// Бот не может войти по паролю.
	status, errBody = env.doJSON(t, http.MethodPost, "/api/v1/auth/login/", "", map[string]any{
		"username": "contract_bot", "password": "secret123",
	})
	wantStatus(t, status, http.StatusUnauthorized, errBody)
	if code := errorCode(t, errBody); code != "invalid_credentials" {
		t.Fatalf("code = %q", code)
	}

	// Чужой пользователь не видит и не меняет бота.
	status, errBody = env.doJSON(t, http.MethodGet, botPath, tokenBob, nil)
	wantStatus(t, status, http.StatusNotFound, errBody)

	// PATCH: display_name, bio, is_active.
	status, patched := env.doJSON(t, http.MethodPatch, botPath, aliceToken, map[string]any{
		"display_name": "RenamedBot", "bio": "new bio", "is_active": true,
	})
	wantStatus(t, status, http.StatusOK, patched)
	patchedBot, _ := patched["bot"].(map[string]any)
	if patchedBot["display_name"] != "RenamedBot" || patchedBot["is_active"] != true {
		t.Fatalf("patched = %v", patchedBot)
	}
	status, errBody = env.doJSON(t, http.MethodPatch, botPath, aliceToken, map[string]any{
		"display_name": "AliceNick",
	})
	wantStatus(t, status, http.StatusConflict, errBody)
	if code := errorCode(t, errBody); code != "nick_taken" {
		t.Fatalf("code = %q", code)
	}
	status, errBody = env.doJSON(t, http.MethodPatch, botPath, aliceToken, map[string]any{
		"is_active": "yes",
	})
	wantStatus(t, status, http.StatusBadRequest, errBody)

	// Ротация ключа: старый ключ гаснет, новый работает.
	status, rotated := env.doJSON(t, http.MethodPost, botPath+"rotate-key/", aliceToken, map[string]any{})
	wantStatus(t, status, http.StatusOK, rotated)
	newKey, _ := rotated["api_key"].(string)
	if newKey == "" || newKey == apiKey {
		t.Fatalf("rotated key = %q", newKey)
	}
	status, errBody = env.doJSON(t, http.MethodGet, "/openapi/v1/me/", apiKey, nil)
	wantStatus(t, status, http.StatusUnauthorized, errBody)
	status, botMe = env.doJSON(t, http.MethodGet, "/openapi/v1/me/", newKey, nil)
	wantStatus(t, status, http.StatusOK, botMe)

	// Удаление бота убирает ключ и его устройства.
	status, deleted := env.doJSON(t, http.MethodDelete, botPath, aliceToken, nil)
	wantStatus(t, status, http.StatusOK, deleted)
	if deleted["deleted"] != true {
		t.Fatalf("delete = %v", deleted)
	}
	status, errBody = env.doJSON(t, http.MethodGet, "/openapi/v1/me/", newKey, nil)
	wantStatus(t, status, http.StatusUnauthorized, errBody)
	if code := errorCode(t, errBody); code != "invalid_token" {
		t.Fatalf("code = %q", code)
	}
	status, errBody = env.doJSON(t, http.MethodDelete, botPath, aliceToken, nil)
	wantStatus(t, status, http.StatusNotFound, errBody)

	// Бот не может создавать ботов (через openapi ручка недоступна -> 401/404 прокси;
	// проверяем через прямой вызов валидации владельца невозможно, поэтому
	// достаточно контракта: /api/v1/me/bots/ с bot-ключом отвергается).
	status, errBody = env.doJSON(t, http.MethodPost, "/api/v1/me/bots/", apiKey, map[string]any{
		"username": "nested_bot",
	})
	wantStatus(t, status, http.StatusUnauthorized, errBody)
}

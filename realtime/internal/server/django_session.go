package server

import (
	"bytes"
	"compress/zlib"
	"context"
	"crypto/hmac"
	"crypto/sha256"
	"crypto/subtle"
	"database/sql"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"strconv"
	"strings"
	"time"
)

const (
	djangoSessionSalt       = "django.contrib.sessions.SessionStore"
	djangoSessionAuthKeyTpl = "django.contrib.auth.models.AbstractBaseUser.get_session_auth_hash"
)

// djangoSaltedHMAC повторяет django.utils.crypto.salted_hmac:
// ключ = sha256(key_salt + secret).digest(), подпись = HMAC-SHA256(ключ, value).
func djangoSaltedHMAC(keySalt, value, secret string) []byte {
	sum := sha256.Sum256([]byte(keySalt + secret))
	mac := hmac.New(sha256.New, sum[:])
	mac.Write([]byte(value))
	return mac.Sum(nil)
}

func djangoB64Encode(data []byte) string {
	return base64.RawURLEncoding.EncodeToString(data)
}

func djangoB64Decode(value string) ([]byte, error) {
	return base64.RawURLEncoding.DecodeString(strings.TrimRight(value, "="))
}

func djangoSignerSignature(salt, value, secret string) string {
	return djangoB64Encode(djangoSaltedHMAC(salt+"signer", value, secret))
}

// djangoUnsign проверяет подпись Django Signer/TimestampSigner и возвращает
// исходное значение без соли и таймстампа.
func djangoUnsign(signed, salt, secret string) (string, bool) {
	idx := strings.LastIndex(signed, ":")
	if idx <= 0 || idx == len(signed)-1 {
		return "", false
	}
	valuePart := signed[:idx]
	signature := signed[idx+1:]
	expected := djangoSignerSignature(salt, valuePart, secret)
	if subtle.ConstantTimeCompare([]byte(signature), []byte(expected)) != 1 {
		return "", false
	}
	// TimestampSigner: <payload>:<timestamp>; Signer.salt поверх значения.
	tsIdx := strings.LastIndex(valuePart, ":")
	if tsIdx <= 0 || tsIdx == len(valuePart)-1 {
		return "", false
	}
	return valuePart[:tsIdx], true
}

// djangoDecodeSessionData расшифровывает session_data из django_session:
// signing.dumps(dict, salt=SessionStore, serializer=JSONSerializer, compress=True).
func djangoDecodeSessionData(sessionData, secret string) (map[string]any, error) {
	payload, ok := djangoUnsign(sessionData, djangoSessionSalt, secret)
	if !ok {
		return nil, errors.New("bad session signature")
	}
	compressed := strings.HasPrefix(payload, ".")
	if compressed {
		payload = payload[1:]
	}
	raw, err := djangoB64Decode(payload)
	if err != nil {
		return nil, fmt.Errorf("session base64: %w", err)
	}
	if compressed {
		reader, zerr := zlib.NewReader(bytes.NewReader(raw))
		if zerr != nil {
			return nil, fmt.Errorf("session zlib: %w", zerr)
		}
		raw, err = io.ReadAll(io.LimitReader(reader, 1<<20))
		_ = reader.Close()
		if err != nil {
			return nil, fmt.Errorf("session zlib read: %w", err)
		}
	}
	var data map[string]any
	if err := json.Unmarshal(raw, &data); err != nil {
		return nil, fmt.Errorf("session json: %w", err)
	}
	return data, nil
}

func jsonSessionUserID(value any) (int64, bool) {
	switch v := value.(type) {
	case string:
		id, err := strconv.ParseInt(strings.TrimSpace(v), 10, 64)
		return id, err == nil && id > 0
	case float64:
		id := int64(v)
		return id, float64(id) == v && id > 0
	case json.Number:
		id, err := v.Int64()
		return id, err == nil && id > 0
	default:
		return 0, false
	}
}

func djangoSessionAuthHash(password, secret string) string {
	salt := djangoSessionAuthKeyTpl
	return fmt.Sprintf("%x", djangoSaltedHMAC(salt, password, secret))
}

// authSessionLocal проверяет cookie Django-сессии напрямую по django_session
// и users: подпись, срок действия, метку пароля, активность и бан.
func (a *Authenticator) authSessionLocal(ctx context.Context, sessionKey string) (*AuthIdentity, *APIError) {
	if strings.TrimSpace(a.cfg.DjangoSecretKey) == "" {
		return nil, apiErr(503, "internal_error", "Внутренняя авторизация не настроена")
	}
	if strings.TrimSpace(sessionKey) == "" {
		return nil, apiErr(401, "unauthorized", "Сессия недействительна")
	}
	var (
		sessionData string
		expireRaw   string
	)
	err := a.store.db.QueryRowContext(ctx, `
		SELECT session_data, expire_date
		FROM django_session WHERE session_key = ? LIMIT 1
	`, sessionKey).Scan(&sessionData, &expireRaw)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, apiErr(401, "unauthorized", "Сессия недействительна")
	}
	if err != nil {
		return nil, apiErr(500, "internal_error", "Не удалось проверить сессию")
	}
	expires, ok := parseDBTime(expireRaw)
	if !ok || !expires.After(time.Now().UTC()) {
		return nil, apiErr(401, "unauthorized", "Сессия недействительна")
	}
	data, err := djangoDecodeSessionData(sessionData, a.cfg.DjangoSecretKey)
	if err != nil || len(data) == 0 {
		return nil, apiErr(401, "unauthorized", "Сессия недействительна")
	}
	userID, ok := jsonSessionUserID(data["_auth_user_id"])
	if !ok {
		return nil, apiErr(401, "unauthorized", "Сессия недействительна")
	}
	sessionHash, _ := data["_auth_user_hash"].(string)
	if sessionHash == "" {
		return nil, apiErr(401, "unauthorized", "Сессия недействительна")
	}
	var (
		username string
		nick     *string
		isActive int64
		bannedAt *string
		isBot    int64
		password string
	)
	err = a.store.db.QueryRowContext(ctx, `
		SELECT username, nick, is_active, banned_at, is_bot, password
		FROM users WHERE id = ? LIMIT 1
	`, userID).Scan(&username, &nick, &isActive, &bannedAt, &isBot, &password)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, apiErr(401, "unauthorized", "Сессия недействительна")
	}
	if err != nil {
		return nil, apiErr(500, "internal_error", "Не удалось проверить сессию")
	}
	if isBot != 0 {
		return nil, apiErr(401, "unauthorized", "Сессия недействительна")
	}
	if isActive == 0 || (bannedAt != nil && strings.TrimSpace(*bannedAt) != "") {
		return nil, apiErr(403, "forbidden", "Аккаунт отключён или заблокирован")
	}
	expectedHash := djangoSessionAuthHash(password, a.cfg.DjangoSecretKey)
	if subtle.ConstantTimeCompare([]byte(sessionHash), []byte(expectedHash)) != 1 {
		return nil, apiErr(401, "unauthorized", "Сессия недействительна")
	}
	display := username
	if nick != nil && *nick != "" {
		display = *nick
	}
	return &AuthIdentity{
		UserID:      userID,
		IsBot:       false,
		Username:    username,
		DisplayName: display,
		Kind:        "session",
		SessionID:   sessionKey,
		Scopes:      nil,
	}, nil
}

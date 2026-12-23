package server

import (
	"context"
	"crypto/rand"
	"database/sql"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"net/http"
	"regexp"
	"strconv"
	"strings"
	"time"
	"unicode"
	"unicode/utf8"

	"github.com/google/uuid"
)

const (
	maxDevicesPerUser = 50
	maxBotsPerUser    = 50
	maxTokenDays      = 3650
	usernameMinLength = 5
	usernameMaxLength = 25
	nickMaxLength     = 35
	deviceTokenPrefix = "ctd_"
	apiKeyPrefix      = "ct_"
	loginUserLimit    = 5
	loginUserPeriod   = 15 * time.Minute
)

var (
	allScopes = []string{
		"profile:read",
		"devices:manage",
		"bots:manage",
		"messages:read",
		"messages:write",
		"groups:read",
		"groups:manage",
		"channels:read",
		"channels:manage",
		"notifications:read",
	}
	nickPattern = regexp.MustCompile(`^[A-Za-z0-9_]+$`)
)

func jsonMarshalNoEscape(value any) ([]byte, error) {
	return json.Marshal(value)
}

func jsonUnmarshalStringSlice(raw string, out *[]string) error {
	return json.Unmarshal([]byte(raw), out)
}

func nullStringFromAny(value any) sql.NullString {
	if value == nil {
		return sql.NullString{}
	}
	if text, ok := value.(string); ok && text != "" {
		return sql.NullString{String: text, Valid: true}
	}
	return sql.NullString{}
}

func randomTokenURLSafe(n int) string {
	buf := make([]byte, n)
	if _, err := rand.Read(buf); err != nil {
		// crypto/rand в Go обязан быть доступен; падаем явно, а не выдаём слабый токен.
		panic(fmt.Sprintf("crypto/rand: %v", err))
	}
	return base64.RawURLEncoding.EncodeToString(buf)
}

func generateDeviceToken() (secret, digest, prefix string) {
	secret = deviceTokenPrefix + randomTokenURLSafe(32)
	return secret, hashToken(secret), secret[:12]
}

func generateBotKey() (secret, digest, prefix string) {
	secret = apiKeyPrefix + randomTokenURLSafe(32)
	return secret, hashToken(secret), secret[:11]
}

func textField(payload map[string]any, field string, maxLength int, required bool) (string, error) {
	raw, ok := payload[field]
	if !ok || raw == nil {
		raw = ""
	}
	value, ok := raw.(string)
	if !ok {
		return "", validationErr(fmt.Sprintf("%s должен быть строкой", field), field)
	}
	value = strings.TrimSpace(value)
	if required && value == "" {
		return "", validationErr(fmt.Sprintf("%s обязателен", field), field)
	}
	if utf8.RuneCountInString(value) > maxLength {
		return "", restError(http.StatusBadRequest, "validation_error",
			fmt.Sprintf("%s: не более %d символов", field, maxLength),
			map[string]any{"field": field, "max_length": maxLength}, nil)
	}
	return value, nil
}

func parseScopesPayload(payload map[string]any, field string) ([]string, error) {
	raw, ok := payload[field]
	if !ok || raw == nil {
		return append([]string{}, allScopes...), nil
	}
	values, ok := raw.([]any)
	if !ok {
		return nil, validationErr("scopes должен быть списком строк", field)
	}
	result := make([]string, 0, len(values))
	for _, item := range values {
		scope, ok := item.(string)
		if !ok || !containsString(allScopes, scope) {
			return nil, validationErr("Неизвестный scope", field)
		}
		if !containsString(result, scope) {
			result = append(result, scope)
		}
	}
	if len(result) == 0 {
		return nil, validationErr("Список scopes не может быть пустым", field)
	}
	return result, nil
}

func parseExpiresAt(payload map[string]any, field string, now time.Time) (any, error) {
	raw, ok := payload[field]
	if !ok || raw == nil {
		return nil, nil
	}
	if text, ok := raw.(string); ok && text == "" {
		return nil, nil
	}
	if _, isBool := raw.(bool); isBool {
		return nil, validationErr(fmt.Sprintf("%s должен быть целым числом", field), field)
	}
	var days int64
	switch value := raw.(type) {
	case string:
		parsed, err := strconv.ParseInt(strings.TrimSpace(value), 10, 64)
		if err != nil {
			return nil, validationErr(fmt.Sprintf("%s должен быть целым числом", field), field)
		}
		days = parsed
	default:
		text := fmt.Sprint(value)
		if floatValue, err := strconv.ParseFloat(text, 64); err == nil {
			if math.IsNaN(floatValue) || math.IsInf(floatValue, 0) || floatValue != math.Trunc(floatValue) {
				return nil, validationErr(fmt.Sprintf("%s должен быть целым числом", field), field)
			}
			days = int64(floatValue)
		} else {
			return nil, validationErr(fmt.Sprintf("%s должен быть целым числом", field), field)
		}
	}
	if days < 1 || days > maxTokenDays {
		return nil, restError(http.StatusBadRequest, "validation_error",
			fmt.Sprintf("%s: от 1 до %d", field, maxTokenDays),
			map[string]any{"field": field, "min": 1, "max": maxTokenDays}, nil)
	}
	return formatDBTime(now.UTC().Add(time.Duration(days) * 24 * time.Hour)), nil
}

type deviceRow struct {
	ID          string
	Name        string
	Platform    string
	TokenHash   string
	TokenPrefix string
	Scopes      string
	CreatedAt   string
	LastUsedAt  sql.NullString
	ExpiresAt   sql.NullString
	RevokedAt   sql.NullString
	UserID      int64
}

const deviceColumns = `id, name, platform, token_hash, token_prefix, scopes,
	created_at, last_used_at, expires_at, revoked_at, user_id`

func scanDevice(scanner interface{ Scan(...any) error }) (*deviceRow, error) {
	var row deviceRow
	var name, platform, scopes, tokenPrefix sql.NullString
	if err := scanner.Scan(&row.ID, &name, &platform, &row.TokenHash, &tokenPrefix,
		&scopes, &row.CreatedAt, &row.LastUsedAt, &row.ExpiresAt, &row.RevokedAt, &row.UserID); err != nil {
		return nil, err
	}
	row.Name = name.String
	row.Platform = platform.String
	row.TokenPrefix = tokenPrefix.String
	row.Scopes = scopes.String
	return &row, nil
}

func serializeDevice(row *deviceRow, currentID string) map[string]any {
	scopes := []string{}
	if strings.TrimSpace(row.Scopes) != "" {
		_ = jsonUnmarshalStringSlice(row.Scopes, &scopes)
	}
	if scopes == nil {
		scopes = []string{}
	}
	created := dbTimeISOString(row.CreatedAt)
	out := map[string]any{
		"id":           canonicalUUIDFromHex(row.ID),
		"name":         row.Name,
		"platform":     row.Platform,
		"token_prefix": row.TokenPrefix,
		"scopes":       scopes,
		"created_at":   created,
		"last_used_at": dbTimeISO(row.LastUsedAt),
		"expires_at":   dbTimeISO(row.ExpiresAt),
		"revoked_at":   dbTimeISO(row.RevokedAt),
	}
	if currentID != "" {
		out["is_current"] = canonicalUUIDFromHex(row.ID) == canonicalUUIDFromHex(currentID)
	}
	return out
}

func (h *restHandler) issueDevice(ctx *restContext, userID int64, name, platform string, scopes []string, expiresAt any, lastUsedAt any) (*deviceRow, string, error) {
	var activeCount int64
	if err := h.store.db.QueryRow(`SELECT COUNT(*) FROM device_tokens
		WHERE user_id = ? AND revoked_at IS NULL`, userID).Scan(&activeCount); err != nil {
		return nil, "", err
	}
	if activeCount >= maxDevicesPerUser {
		return nil, "", restError(http.StatusConflict, "device_limit_reached",
			fmt.Sprintf("Достигнут лимит устройств (%d)", maxDevicesPerUser), nil, nil)
	}
	secret, digest, prefix := generateDeviceToken()
	deviceID := strings.ReplaceAll(uuid.NewString(), "-", "")
	scopesJSON, err := jsonMarshalNoEscape(scopes)
	if err != nil {
		return nil, "", err
	}
	nowRaw := formatDBTime(ctx.now.UTC())
	if _, err := h.store.db.Exec(`INSERT INTO device_tokens
		(id, name, platform, token_hash, token_prefix, scopes, created_at, last_used_at, expires_at, revoked_at, user_id)
		VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)`,
		deviceID, name, platform, digest, prefix, scopesJSON, nowRaw, lastUsedAt, expiresAt, userID); err != nil {
		return nil, "", err
	}
	row := &deviceRow{
		ID:          deviceID,
		Name:        name,
		Platform:    platform,
		TokenHash:   digest,
		TokenPrefix: prefix,
		Scopes:      string(scopesJSON),
		CreatedAt:   nowRaw,
		UserID:      userID,
	}
	row.ExpiresAt = nullStringFromAny(expiresAt)
	row.LastUsedAt = nullStringFromAny(lastUsedAt)
	return row, secret, nil
}

func (h *restHandler) publishControl(control Control) {
	if h.hub == nil {
		return
	}
	if h.cfg.WSEventsEnabled {
		record := Record{Control: &control}
		if payload, err := jsonMarshalNoEscape(record); err == nil {
			if client := h.hub.Redis(); client != nil {
				ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
				err = client.Publish(ctx, EventsChannel, payload).Err()
				cancel()
				if err == nil {
					return
				}
				h.logger.Printf("rest: publish control disconnect: %v", err)
			}
		}
	}
	h.hub.dispatchRecord(&Record{Control: &control})
}

// --- Аутентификация -------------------------------------------------------

func (h *restHandler) handleAuthLogin(w http.ResponseWriter, ctx *restContext) error {
	payload, err := parseJSONBody(ctx.request, true)
	if err != nil {
		return err
	}
	usernameRaw, usernameOK := payload["username"].(string)
	password, passwordOK := payload["password"].(string)
	if !usernameOK || !passwordOK {
		return validationErr("username и password должны быть строками", "")
	}
	username := strings.TrimSpace(usernameRaw)
	if username == "" || password == "" {
		return validationErr("Укажите username и password", "")
	}
	if utf8.RuneCountInString(username) > 150 || utf8.RuneCountInString(password) > 256 {
		return validationErr("Слишком длинный username или password", "")
	}
	normalizedRunes := []rune(strings.ToLower(strings.TrimSpace(usernameRaw)))
	if len(normalizedRunes) > 150 {
		normalizedRunes = normalizedRunes[:150]
	}
	normalized := string(normalizedRunes)
	limiterKey := "api_login_user:" + normalized
	if normalized != "" && h.limiter != nil && !h.limiter.peek(limiterKey, loginUserLimit, ctx.now) {
		retryAfter := int(loginUserPeriod / time.Second)
		return restError(http.StatusTooManyRequests, "rate_limited",
			"Слишком много попыток входа. Подождите и попробуйте снова.",
			map[string]any{"retry_after_seconds": retryAfter},
			map[string][]string{"Retry-After": {strconv.Itoa(retryAfter)}})
	}

	var (
		userID       int64
		passwordHash string
		isBot        int64
		isActive     int64
		bannedAt     sql.NullString
	)
	err = h.store.db.QueryRow(`SELECT id, password, is_bot, is_active, banned_at
		FROM users WHERE username = ? LIMIT 1`, username).
		Scan(&userID, &passwordHash, &isBot, &isActive, &bannedAt)
	valid := err == nil && isBot == 0 && isActive != 0 &&
		!(bannedAt.Valid && strings.TrimSpace(bannedAt.String) != "") &&
		checkDjangoPassword(passwordHash, password)
	if errors.Is(err, sql.ErrNoRows) {
		valid = false
	} else if err != nil {
		return err
	}
	if !valid {
		if normalized != "" && h.limiter != nil {
			h.limiter.allow(limiterKey, loginUserLimit, loginUserPeriod, ctx.now)
		}
		return restError(http.StatusUnauthorized, "invalid_credentials",
			"Неверный логин или пароль", map[string]any{}, nil)
	}
	if normalized != "" && h.limiter != nil {
		h.limiter.clear(limiterKey)
	}

	scopes, err := parseScopesPayload(payload, "scopes")
	if err != nil {
		return err
	}
	expiresAt, err := parseExpiresAt(payload, "expires_in_days", ctx.now)
	if err != nil {
		return err
	}
	deviceName, err := textField(payload, "device_name", 100, false)
	if err != nil {
		return err
	}
	platform, err := textField(payload, "platform", 32, false)
	if err != nil {
		return err
	}
	lastUsed := formatDBTime(ctx.now.UTC())
	device, secret, err := h.issueDevice(ctx, userID, deviceName, platform, scopes, expiresAt, lastUsed)
	if err != nil {
		return err
	}
	user, err := loadUserByID(h.store.db, userID)
	if err != nil {
		return err
	}
	if user == nil {
		return restError(http.StatusUnauthorized, "invalid_credentials",
			"Неверный логин или пароль", map[string]any{}, nil)
	}
	var expiresValue any
	if device.ExpiresAt.Valid && device.ExpiresAt.String != "" {
		if ts, ok := parseDBTime(device.ExpiresAt.String); ok {
			expiresValue = isoUTC(ts)
		}
	}
	writeJSON(w, http.StatusOK, map[string]any{
		"token":      secret,
		"token_type": "Bearer",
		"scopes":     scopes,
		"expires_at": expiresValue,
		"device":     serializeDevice(device, canonicalUUIDFromHex(device.ID)),
		"user":       serializeUser(user, ctx.now),
	}, nil)
	return nil
}

func (h *restHandler) handleAuthLogout(w http.ResponseWriter, ctx *restContext) error {
	nowRaw := formatDBTime(ctx.now.UTC())
	if _, err := h.store.db.Exec(`UPDATE device_tokens SET revoked_at = ?
		WHERE token_hash = ? AND revoked_at IS NULL`, nowRaw, ctx.identity.TokenHash); err != nil {
		return err
	}
	h.publishControl(Control{
		Action:    "disconnect",
		TokenHash: ctx.identity.TokenHash,
		Code:      4401,
		Reason:    "token_revoked",
	})
	writeJSON(w, http.StatusOK, map[string]any{"revoked": true}, nil)
	return nil
}

// --- Устройства -----------------------------------------------------------

func (h *restHandler) handleDevices(w http.ResponseWriter, ctx *restContext) error {
	if ctx.request.Method == http.MethodGet {
		rows, err := h.store.db.Query(`SELECT `+deviceColumns+`
			FROM device_tokens WHERE user_id = ?
			ORDER BY created_at DESC LIMIT ?`, ctx.userID(), maxDevicesPerUser)
		if err != nil {
			return err
		}
		defer rows.Close()
		devices := []map[string]any{}
		for rows.Next() {
			row, err := scanDevice(rows)
			if err != nil {
				return err
			}
			devices = append(devices, serializeDevice(row, ctx.identity.DeviceID))
		}
		if err := rows.Err(); err != nil {
			return err
		}
		writeJSON(w, http.StatusOK, map[string]any{"devices": devices}, nil)
		return nil
	}
	payload, err := parseJSONBody(ctx.request, true)
	if err != nil {
		return err
	}
	scopes, err := parseScopesPayload(payload, "scopes")
	if err != nil {
		return err
	}
	expiresAt, err := parseExpiresAt(payload, "expires_in_days", ctx.now)
	if err != nil {
		return err
	}
	name, err := textField(payload, "name", 100, false)
	if err != nil {
		return err
	}
	platform, err := textField(payload, "platform", 32, false)
	if err != nil {
		return err
	}
	device, secret, err := h.issueDevice(ctx, ctx.userID(), name, platform, scopes, expiresAt, nil)
	if err != nil {
		return err
	}
	writeJSON(w, http.StatusCreated, map[string]any{
		"device": serializeDevice(device, ""),
		"token":  secret,
	}, nil)
	return nil
}

func (h *restHandler) handleDeviceDelete(w http.ResponseWriter, ctx *restContext) error {
	row := h.store.db.QueryRow(`SELECT `+deviceColumns+`
		FROM device_tokens WHERE id = ? AND user_id = ? LIMIT 1`,
		strings.ReplaceAll(ctx.param, "-", ""), ctx.userID())
	device, err := scanDevice(row)
	if errors.Is(err, sql.ErrNoRows) {
		return restError(http.StatusNotFound, "not_found", "Устройство не найдено", map[string]any{}, nil)
	}
	if err != nil {
		return err
	}
	if !device.RevokedAt.Valid || strings.TrimSpace(device.RevokedAt.String) == "" {
		nowRaw := formatDBTime(ctx.now.UTC())
		if _, err := h.store.db.Exec(`UPDATE device_tokens SET revoked_at = ? WHERE id = ?`,
			nowRaw, device.ID); err != nil {
			return err
		}
		device.RevokedAt = sql.NullString{String: nowRaw, Valid: true}
	}
	h.publishControl(Control{
		Action:    "disconnect",
		TokenHash: device.TokenHash,
		Code:      4401,
		Reason:    "token_revoked",
	})
	writeJSON(w, http.StatusOK, map[string]any{
		"device": serializeDevice(device, ctx.identity.DeviceID),
	}, nil)
	return nil
}

// --- Боты -----------------------------------------------------------------

func validBotUsername(value string) bool {
	if value == "" {
		return false
	}
	for _, r := range value {
		if unicode.IsLetter(r) || unicode.IsDigit(r) || r == '_' {
			continue
		}
		switch r {
		case '.', '@', '+', '-':
			continue
		}
		return false
	}
	return true
}

func (h *restHandler) validateBotUsername(raw any) (string, error) {
	value, ok := raw.(string)
	if !ok {
		return "", validationErr("username должен быть строкой", "username")
	}
	username := strings.TrimSpace(value)
	length := utf8.RuneCountInString(username)
	if length < usernameMinLength || length > usernameMaxLength {
		return "", validationErr(fmt.Sprintf("username: от %d до %d символов", usernameMinLength, usernameMaxLength), "username")
	}
	if !validBotUsername(username) {
		return "", validationErr("Enter a valid username. This value may contain only letters, digits, and @/./+/-/_ characters.", "username")
	}
	var exists int
	err := h.store.db.QueryRow(`SELECT 1 FROM users WHERE username = ? LIMIT 1`, username).Scan(&exists)
	if err == nil {
		return "", restError(http.StatusConflict, "username_taken", "Это имя пользователя уже занято",
			map[string]any{"field": "username"}, nil)
	}
	if !errors.Is(err, sql.ErrNoRows) {
		return "", err
	}
	return username, nil
}

func (h *restHandler) validateDisplayName(raw any) (sql.NullString, error) {
	if raw == nil {
		return sql.NullString{}, nil
	}
	value, ok := raw.(string)
	if !ok {
		return sql.NullString{}, validationErr("display_name должен быть строкой", "display_name")
	}
	nick := strings.TrimSpace(value)
	if nick == "" {
		return sql.NullString{}, nil
	}
	if utf8.RuneCountInString(nick) > nickMaxLength {
		return sql.NullString{}, validationErr(fmt.Sprintf("display_name: не более %d символов", nickMaxLength), "display_name")
	}
	if !nickPattern.MatchString(nick) {
		return sql.NullString{}, validationErr("Ник может содержать только латинские буквы, цифры и знак подчёркивания.", "display_name")
	}
	var exists int
	err := h.store.db.QueryRow(`SELECT 1 FROM users WHERE nick = ? LIMIT 1`, nick).Scan(&exists)
	if err == nil {
		return sql.NullString{}, restError(http.StatusConflict, "nick_taken", "Этот ник уже занят",
			map[string]any{"field": "display_name"}, nil)
	}
	if !errors.Is(err, sql.ErrNoRows) {
		return sql.NullString{}, err
	}
	return sql.NullString{String: nick, Valid: true}, nil
}

func (h *restHandler) ownedBot(ctx *restContext, botID int64) (*dbUser, error) {
	row := h.store.db.QueryRow(`SELECT `+userColumns+`
		FROM users u WHERE u.id = ? AND u.is_bot = 1 AND u.bot_owner_id = ? LIMIT 1`,
		botID, ctx.userID())
	bot, err := scanUser(row)
	if errors.Is(err, sql.ErrNoRows) || bot == nil {
		return nil, restError(http.StatusNotFound, "not_found", "Бот не найден", map[string]any{}, nil)
	}
	return bot, err
}

func (h *restHandler) parseBotID(raw string) (int64, error) {
	botID, err := strconv.ParseInt(raw, 10, 64)
	if err != nil || botID <= 0 {
		return 0, restError(http.StatusNotFound, "not_found", "Бот не найден", map[string]any{}, nil)
	}
	return botID, nil
}

func (h *restHandler) handleBots(w http.ResponseWriter, ctx *restContext) error {
	q := h.store.db
	if ctx.request.Method == http.MethodGet {
		rows, err := q.Query(`SELECT `+userColumns+`
			FROM users u WHERE u.is_bot = 1 AND u.bot_owner_id = ?
			ORDER BY u.username LIMIT ?`, ctx.userID(), maxBotsPerUser)
		if err != nil {
			return err
		}
		defer rows.Close()
		bots := []map[string]any{}
		for rows.Next() {
			bot, err := scanUser(rows)
			if err != nil {
				return err
			}
			bots = append(bots, serializeBot(bot))
		}
		if err := rows.Err(); err != nil {
			return err
		}
		writeJSON(w, http.StatusOK, map[string]any{"bots": bots}, nil)
		return nil
	}
	payload, err := parseJSONBody(ctx.request, true)
	if err != nil {
		return err
	}
	if ctx.identity.IsBot {
		return restError(http.StatusForbidden, "forbidden", "Бот не может создавать ботов", map[string]any{}, nil)
	}
	var botCount int64
	if err := q.QueryRow(`SELECT COUNT(*) FROM users WHERE is_bot = 1 AND bot_owner_id = ?`,
		ctx.userID()).Scan(&botCount); err != nil {
		return err
	}
	if botCount >= maxBotsPerUser {
		return restError(http.StatusConflict, "bot_limit_reached",
			fmt.Sprintf("Достигнут лимит ботов (%d)", maxBotsPerUser), map[string]any{}, nil)
	}
	username, err := h.validateBotUsername(payload["username"])
	if err != nil {
		return err
	}
	var nick sql.NullString
	if raw, present := payload["display_name"]; present {
		nick, err = h.validateDisplayName(raw)
	} else {
		nick, err = h.validateDisplayName(nil)
	}
	if err != nil {
		return err
	}
	bio, err := textField(payload, "bio", 500, false)
	if err != nil {
		return err
	}
	apiKey, digest, prefix := generateBotKey()
	nowRaw := formatDBTime(ctx.now.UTC())
	var nickArg any
	if nick.Valid {
		nickArg = nick.String
	}
	result, err := q.Exec(`INSERT INTO users
		(password, last_login, is_superuser, username, first_name, last_name, email,
		 is_staff, is_active, date_joined, nick, avatar, bio, last_seen, ban_reason,
		 banned_at, api_key_hash, api_key_prefix, is_bot, bot_owner_id, banned_by_id)
		VALUES (?, NULL, 0, ?, '', '', '', 0, 1, ?, ?, NULL, ?, NULL, ?, NULL, ?, ?, 1, ?, NULL)`,
		"!unusable", username, nowRaw, nickArg, bio, "Нарушение правил", digest, prefix, ctx.userID())
	if err != nil {
		if isUniqueViolation(err) {
			return restError(http.StatusConflict, "username_taken", "Это имя пользователя уже занято",
				map[string]any{"field": "username"}, nil)
		}
		return err
	}
	botID, _ := result.LastInsertId()
	if botID == 0 {
		if id, ok := h.lookupUserIDByUsername(username); ok {
			botID = id
		}
	}
	bot, err := loadUserByID(q, botID)
	if err != nil {
		return err
	}
	if bot == nil {
		return restError(http.StatusInternalServerError, "internal_error", "Внутренняя ошибка сервера", nil, nil)
	}
	writeJSON(w, http.StatusCreated, map[string]any{
		"bot":     serializeBot(bot),
		"api_key": apiKey,
	}, nil)
	return nil
}

func isUniqueViolation(err error) bool {
	if err == nil {
		return false
	}
	text := strings.ToLower(err.Error())
	return strings.Contains(text, "unique") || strings.Contains(text, "duplicate")
}

func (h *restHandler) lookupUserIDByUsername(username string) (int64, bool) {
	var id int64
	if err := h.store.db.QueryRow(`SELECT id FROM users WHERE username = ? LIMIT 1`, username).Scan(&id); err != nil {
		return 0, false
	}
	return id, true
}

func (h *restHandler) handleBotDetail(w http.ResponseWriter, ctx *restContext) error {
	botID, err := h.parseBotID(ctx.param)
	if err != nil {
		return err
	}
	if ctx.request.Method == http.MethodGet {
		bot, err := h.ownedBot(ctx, botID)
		if err != nil {
			return err
		}
		writeJSON(w, http.StatusOK, map[string]any{"bot": serializeBot(bot)}, nil)
		return nil
	}
	if ctx.request.Method == http.MethodPatch {
		bot, err := h.ownedBot(ctx, botID)
		if err != nil {
			return err
		}
		payload, err := parseJSONBody(ctx.request, true)
		if err != nil {
			return err
		}
		sets := []string{}
		args := []any{}
		if raw, present := payload["display_name"]; present {
			nick, err := h.validateDisplayName(raw)
			if err != nil {
				return err
			}
			sets = append(sets, "nick = ?")
			if nick.Valid {
				args = append(args, nick.String)
			} else {
				args = append(args, nil)
			}
			bot.Nick = nick.String
		}
		if raw, present := payload["bio"]; present {
			_ = raw
			bio, err := textField(payload, "bio", 500, false)
			if err != nil {
				return err
			}
			sets = append(sets, "bio = ?")
			args = append(args, bio)
			bot.Bio = bio
		}
		if raw, present := payload["is_active"]; present {
			value, ok := raw.(bool)
			if !ok {
				return validationErr("is_active должен быть boolean", "is_active")
			}
			sets = append(sets, "is_active = ?")
			if value {
				args = append(args, 1)
				bot.IsActive = 1
			} else {
				args = append(args, 0)
				bot.IsActive = 0
			}
		}
		if len(sets) > 0 {
			args = append(args, bot.ID)
			if _, err := h.store.db.Exec(`UPDATE users SET `+strings.Join(sets, ", ")+` WHERE id = ?`, args...); err != nil {
				if isUniqueViolation(err) {
					return restError(http.StatusConflict, "nick_taken", "Этот ник уже занят",
						map[string]any{"field": "display_name"}, nil)
				}
				return err
			}
		}
		if raw, present := payload["is_active"]; present {
			if value, _ := raw.(bool); !value {
				h.publishControl(Control{
					Action: "disconnect",
					UserID: bot.ID,
					Code:   4403,
					Reason: "bot_disabled",
				})
			}
		}
		updated, err := loadUserByID(h.store.db, bot.ID)
		if err != nil {
			return err
		}
		if updated == nil {
			return restError(http.StatusNotFound, "not_found", "Бот не найден", map[string]any{}, nil)
		}
		writeJSON(w, http.StatusOK, map[string]any{"bot": serializeBot(updated)}, nil)
		return nil
	}

	// DELETE
	bot, err := h.ownedBot(ctx, botID)
	if err != nil {
		return err
	}
	tx, err := h.store.db.BeginTx(ctx.request.Context(), nil)
	if err != nil {
		return err
	}
	defer func() { _ = tx.Rollback() }()
	stmts := []struct {
		query string
		args  []any
	}{
		{`UPDATE messages SET reply_to_id = NULL
		  WHERE reply_to_id IN (SELECT id FROM messages WHERE sender_id = ? OR receiver_id = ?)`,
			[]any{bot.ID, bot.ID}},
		{`UPDATE notifications SET related_message_id = NULL
		  WHERE related_message_id IN (SELECT id FROM messages WHERE sender_id = ? OR receiver_id = ?)`,
			[]any{bot.ID, bot.ID}},
		{`DELETE FROM message_client_requests
		  WHERE user_id = ? OR message_id IN (SELECT id FROM messages WHERE sender_id = ? OR receiver_id = ?)`,
			[]any{bot.ID, bot.ID, bot.ID}},
		{`DELETE FROM direct_conversations WHERE user_low_id = ? OR user_high_id = ?`,
			[]any{bot.ID, bot.ID}},
		{`DELETE FROM notifications WHERE user_id = ?`, []any{bot.ID}},
		{`DELETE FROM messages WHERE sender_id = ? OR receiver_id = ?`, []any{bot.ID, bot.ID}},
		{`DELETE FROM group_members WHERE user_id = ?`, []any{bot.ID}},
		{`DELETE FROM channel_members WHERE user_id = ?`, []any{bot.ID}},
		{`DELETE FROM device_tokens WHERE user_id = ?`, []any{bot.ID}},
	}
	for _, stmt := range stmts {
		if _, execErr := tx.Exec(stmt.query, stmt.args...); execErr != nil {
			return execErr
		}
	}
	if _, err := tx.Exec(`DELETE FROM users WHERE id = ?`, bot.ID); err != nil {
		return err
	}
	if err := tx.Commit(); err != nil {
		return err
	}
	h.publishControl(Control{
		Action: "disconnect",
		UserID: bot.ID,
		Code:   4401,
		Reason: "bot_deleted",
	})
	writeJSON(w, http.StatusOK, map[string]any{
		"deleted": true,
		"id":      strconv.FormatInt(bot.ID, 10),
	}, nil)
	return nil
}

func (h *restHandler) handleBotRotateKey(w http.ResponseWriter, ctx *restContext) error {
	botID, err := h.parseBotID(ctx.param)
	if err != nil {
		return err
	}
	bot, err := h.ownedBot(ctx, botID)
	if err != nil {
		return err
	}
	apiKey, digest, prefix := generateBotKey()
	if _, err := h.store.db.Exec(`UPDATE users SET api_key_hash = ?, api_key_prefix = ? WHERE id = ?`,
		digest, prefix, bot.ID); err != nil {
		return err
	}
	bot.APIKeyHash = sql.NullString{String: digest, Valid: true}
	bot.APIKeyPrefix = prefix
	h.publishControl(Control{
		Action: "disconnect",
		UserID: bot.ID,
		Code:   4401,
		Reason: "bot_key_rotated",
	})
	writeJSON(w, http.StatusOK, map[string]any{
		"bot":     serializeBot(bot),
		"api_key": apiKey,
	}, nil)
	return nil
}

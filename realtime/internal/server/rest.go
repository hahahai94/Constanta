package server

import (
	"bytes"
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"mime"
	"mime/multipart"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"
)

// REST-ошибка контракта: details присутствует всегда (по умолчанию {}).
func writeRESTError(w http.ResponseWriter, err error) {
	var apiErr *APIError
	if !errors.As(err, &apiErr) || apiErr == nil {
		apiErr = &APIError{
			Status:  http.StatusInternalServerError,
			Code:    "internal_error",
			Message: "Внутренняя ошибка сервера",
		}
	}
	status := apiErr.Status
	if status <= 0 {
		status = http.StatusInternalServerError
	}
	code := apiErr.Code
	if code == "" {
		code = "internal_error"
	}
	message := apiErr.Message
	if message == "" {
		message = http.StatusText(status)
	}
	details := apiErr.Details
	if details == nil {
		details = map[string]any{}
	}
	body := map[string]any{"error": map[string]any{
		"code":    code,
		"message": message,
		"details": details,
	}}
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	w.Header().Set("X-Content-Type-Options", "nosniff")
	for key, values := range apiErr.Headers {
		for _, value := range values {
			w.Header().Add(key, value)
		}
	}
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(body)
}

func restError(status int, code, message string, details map[string]any, headers map[string][]string) *APIError {
	return &APIError{Status: status, Code: code, Message: message, Details: details, Headers: headers}
}

func validationErr(message, field string) *APIError {
	return restError(http.StatusBadRequest, "validation_error", message, map[string]any{"field": field}, nil)
}

// --- Разбор запросов ------------------------------------------------------

func queryLast(r *http.Request, key string) string {
	values := r.URL.Query()[key]
	if len(values) == 0 {
		return ""
	}
	return values[len(values)-1]
}

func parseLimit(r *http.Request) (int, error) {
	raw := queryLast(r, "limit")
	if raw == "" {
		return 30, nil
	}
	value, err := strconv.Atoi(strings.TrimSpace(raw))
	if err != nil {
		return 0, restError(http.StatusBadRequest, "validation_error",
			"limit должен быть целым числом",
			map[string]any{"field": "limit"}, nil)
	}
	if value < 1 || value > 100 {
		return 0, restError(http.StatusBadRequest, "validation_error",
			"limit должен быть от 1 до 100",
			map[string]any{"field": "limit", "min": 1, "max": 100}, nil)
	}
	return value, nil
}

func baseContentType(r *http.Request) string {
	raw := r.Header.Get("Content-Type")
	base, _, err := mime.ParseMediaType(raw)
	if err != nil {
		base = strings.TrimSpace(strings.SplitN(raw, ";", 2)[0])
	}
	return strings.ToLower(strings.TrimSpace(base))
}

type restPayload struct {
	Fields map[string]any
	Files  map[string]*multipart.FileHeader
}

func parseJSONBody(r *http.Request, allowEmpty bool) (map[string]any, error) {
	contentType := baseContentType(r)
	if contentType != "application/json" {
		var ct any
		if contentType != "" {
			ct = contentType
		}
		return nil, restError(http.StatusUnsupportedMediaType, "unsupported_media_type",
			"Ожидается Content-Type: application/json",
			map[string]any{"content_type": ct}, nil)
	}
	raw, err := io.ReadAll(io.LimitReader(r.Body, 32*1024*1024+1))
	if err != nil {
		return nil, restError(http.StatusBadRequest, "invalid_json", "Некорректный JSON", nil, nil)
	}
	if len(raw) > 32*1024*1024 {
		return nil, restError(http.StatusBadRequest, "invalid_json", "Некорректный JSON", nil, nil)
	}
	if len(raw) == 0 {
		if allowEmpty {
			return map[string]any{}, nil
		}
		return nil, restError(http.StatusBadRequest, "invalid_json",
			"Тело запроса не может быть пустым", nil, nil)
	}
	if !utf8.Valid(raw) {
		return nil, restError(http.StatusBadRequest, "invalid_json", "Некорректный JSON", nil, nil)
	}
	decoder := json.NewDecoder(bytes.NewReader(raw))
	decoder.UseNumber()
	var value any
	if err := decoder.Decode(&value); err != nil {
		return nil, restError(http.StatusBadRequest, "invalid_json", "Некорректный JSON", nil, nil)
	}
	var extra any
	if err := decoder.Decode(&extra); err != io.EOF {
		return nil, restError(http.StatusBadRequest, "invalid_json", "Некорректный JSON", nil, nil)
	}
	object, ok := value.(map[string]any)
	if !ok {
		return nil, restError(http.StatusBadRequest, "invalid_json",
			"Корень JSON-документа должен быть объектом", nil, nil)
	}
	return object, nil
}

func parsePayload(r *http.Request, allowMultipart bool, maxUpload int64) (restPayload, error) {
	contentType := baseContentType(r)
	if contentType == "multipart/form-data" {
		if !allowMultipart {
			return restPayload{}, restError(http.StatusUnsupportedMediaType, "unsupported_media_type",
				"Для этой ручки multipart/form-data не поддерживается", nil, nil)
		}
		memory := int64(8 * 1024 * 1024)
		if maxUpload > 0 && maxUpload < memory {
			memory = maxUpload
		}
		if err := r.ParseMultipartForm(memory); err != nil {
			return restPayload{}, restError(http.StatusBadRequest, "invalid_json",
				"Некорректное multipart-тело", nil, nil)
		}
		fields := map[string]any{}
		if r.MultipartForm != nil {
			for key, values := range r.MultipartForm.Value {
				if len(values) > 0 {
					fields[key] = values[len(values)-1]
				}
			}
		}
		files := map[string]*multipart.FileHeader{}
		if r.MultipartForm != nil {
			for key, headers := range r.MultipartForm.File {
				if len(headers) > 0 {
					files[key] = headers[len(headers)-1]
				}
			}
		}
		return restPayload{Fields: fields, Files: files}, nil
	}
	if contentType == "application/x-www-form-urlencoded" {
		return restPayload{}, restError(http.StatusUnsupportedMediaType, "unsupported_media_type",
			"Ожидается Content-Type: application/json или multipart/form-data", nil, nil)
	}
	data, err := parseJSONBody(r, true)
	if err != nil {
		return restPayload{}, err
	}
	return restPayload{Fields: data, Files: map[string]*multipart.FileHeader{}}, nil
}

// --- Аутентификация -------------------------------------------------------

const maxTokenLength = 200

func presentedBearerToken(r *http.Request) string {
	auth := r.Header.Get("Authorization")
	if len(auth) < 7 || !strings.EqualFold(auth[:7], "bearer ") {
		return ""
	}
	token := strings.TrimSpace(auth[7:])
	if token == "" || len(token) > maxTokenLength || strings.ContainsRune(token, '\x00') {
		return ""
	}
	return token
}

type restIdentity struct {
	AuthIdentity
	DeviceID string
	BotOwner sql.NullInt64
	IsActive int64
	APIKey   string
}

func (h *restHandler) authenticateRequest(r *http.Request, basePath, scope string) (*restIdentity, error) {
	token := presentedBearerToken(r)
	if token == "" {
		return nil, restError(http.StatusUnauthorized, "unauthorized",
			"Требуется заголовок Authorization: Bearer <токен>", nil,
			map[string][]string{"WWW-Authenticate": {"Bearer"}})
	}
	ctx := r.Context()
	hash := hashToken(token)
	if strings.HasPrefix(basePath, "/openapi") {
		return h.authenticateBot(ctx, hash)
	}
	return h.authenticateDevice(ctx, hash, scope)
}

func (h *restHandler) authenticateDevice(ctx context.Context, hash, scope string) (*restIdentity, error) {
	_ = ctx
	authHeaders := map[string][]string{"WWW-Authenticate": {"Bearer"}}
	fail := func(status int, code, message string, details map[string]any) (*restIdentity, error) {
		return nil, restError(status, code, message, details, authHeaders)
	}
	var (
		deviceID  string
		revokedAt sql.NullString
		expiresAt sql.NullString
		scopesRaw sql.NullString
		userID    int64
		isBot     int64
		isActive  int64
		bannedAt  sql.NullString
		username  string
		nick      sql.NullString
		bio       sql.NullString
		ownerID   sql.NullInt64
	)
	err := h.store.db.QueryRow(`
		SELECT dt.id, dt.revoked_at, dt.expires_at, dt.scopes,
		       u.id, u.is_bot, u.is_active, u.banned_at, u.username, u.nick,
		       u.bio, u.bot_owner_id
		FROM device_tokens dt
		JOIN users u ON u.id = dt.user_id
		WHERE dt.token_hash = ?
		LIMIT 1
	`, hash).Scan(&deviceID, &revokedAt, &expiresAt, &scopesRaw,
		&userID, &isBot, &isActive, &bannedAt, &username, &nick,
		&bio, &ownerID)
	if errors.Is(err, sql.ErrNoRows) {
		return fail(http.StatusUnauthorized, "invalid_token", "Неверный или отсутствующий токен устройства", map[string]any{})
	}
	if err != nil {
		return nil, err
	}
	if isBot != 0 {
		return fail(http.StatusForbidden, "bot_token_forbidden", "Ключ бота не подходит для системного API", map[string]any{})
	}
	if revokedAt.Valid && strings.TrimSpace(revokedAt.String) != "" {
		return fail(http.StatusUnauthorized, "token_revoked", "Токен устройства отозван", map[string]any{})
	}
	now := time.Now().UTC()
	if expiresAt.Valid && strings.TrimSpace(expiresAt.String) != "" {
		expires, ok := parseDBTime(expiresAt.String)
		if !ok || !expires.After(now) {
			return fail(http.StatusUnauthorized, "token_expired", "Срок действия токена истёк", map[string]any{})
		}
	}
	if isActive == 0 || (bannedAt.Valid && strings.TrimSpace(bannedAt.String) != "") {
		return fail(http.StatusForbidden, "account_disabled", "Аккаунт отключён или заблокирован", map[string]any{})
	}
	scopes := parseScopes(scopesRaw.String)
	if scope != "" {
		if !containsString(scopes, scope) {
			return fail(http.StatusForbidden, "insufficient_scope", "Недостаточно прав у токена",
				map[string]any{"required_scopes": []string{scope}})
		}
	}
	if _, err := h.store.db.Exec(`UPDATE device_tokens SET last_used_at = ? WHERE id = ?`,
		formatDBTime(now.Truncate(time.Microsecond)), deviceID); err != nil {
		h.logger.Printf("rest: update device last_used_at: %v", err)
	}
	display := username
	if nick.Valid && nick.String != "" {
		display = nick.String
	}
	return &restIdentity{
		AuthIdentity: AuthIdentity{
			UserID:      userID,
			IsBot:       false,
			Username:    username,
			DisplayName: display,
			Kind:        "device",
			TokenHash:   hash,
			DeviceID:    canonicalUUIDFromHex(deviceID),
			Scopes:      scopes,
		},
		DeviceID: canonicalUUIDFromHex(deviceID),
		BotOwner: ownerID,
		IsActive: isActive,
		APIKey:   strings.TrimSpace(bio.String),
	}, nil
}

func (h *restHandler) authenticateBot(ctx context.Context, hash string) (*restIdentity, error) {
	_ = ctx
	authHeaders := map[string][]string{"WWW-Authenticate": {"Bearer"}}
	fail := func(status int, code, message string) (*restIdentity, error) {
		return nil, restError(status, code, message, map[string]any{}, authHeaders)
	}
	var (
		userID   int64
		isBot    int64
		isActive int64
		bannedAt sql.NullString
		username string
		nick     sql.NullString
		ownerID  sql.NullInt64
	)
	err := h.store.db.QueryRow(`
		SELECT id, is_bot, is_active, banned_at, username, nick, bot_owner_id
		FROM users WHERE api_key_hash = ? LIMIT 1
	`, hash).Scan(&userID, &isBot, &isActive, &bannedAt, &username, &nick, &ownerID)
	if errors.Is(err, sql.ErrNoRows) {
		return fail(http.StatusUnauthorized, "invalid_token", "Неверный или отсутствующий ключ бота")
	}
	if err != nil {
		return nil, err
	}
	if isBot == 0 {
		return fail(http.StatusUnauthorized, "bot_token_required", "Ключ не принадлежит аккаунту бота")
	}
	if isActive == 0 || (bannedAt.Valid && strings.TrimSpace(bannedAt.String) != "") {
		return fail(http.StatusForbidden, "account_disabled", "Аккаунт бота отключён или заблокирован")
	}
	display := username
	if nick.Valid && nick.String != "" {
		display = nick.String
	}
	return &restIdentity{
		AuthIdentity: AuthIdentity{
			UserID:      userID,
			IsBot:       true,
			Username:    username,
			DisplayName: display,
			Kind:        "bot",
			TokenHash:   hash,
			Scopes:      []string{"openapi"},
		},
		BotOwner: ownerID,
		IsActive: isActive,
	}, nil
}

func parseScopes(raw string) []string {
	scopes := []string{}
	if strings.TrimSpace(raw) == "" {
		return scopes
	}
	if err := json.Unmarshal([]byte(raw), &scopes); err != nil {
		return []string{}
	}
	return scopes
}

func containsString(values []string, target string) bool {
	for _, value := range values {
		if value == target {
			return true
		}
	}
	return false
}

// --- Маршрутизация и прокси ----------------------------------------------

type restHandler struct {
	cfg     Config
	store   *Store
	hub     *Hub
	client  *http.Client
	logger  *log.Logger
	limiter *rateLimiter
}

func newRestHandler(cfg Config, store *Store, hub *Hub, logger *log.Logger) *restHandler {
	if cfg.MaxMessageLength <= 0 {
		cfg.MaxMessageLength = 2000
	}
	if cfg.MaxUploadBytes <= 0 {
		cfg.MaxUploadBytes = 10 * 1024 * 1024
	}
	if cfg.WSEventLogMax <= 0 {
		cfg.WSEventLogMax = 200
	}
	if cfg.WSEventLogTTL <= 0 {
		cfg.WSEventLogTTL = 86400
	}
	if cfg.MediaRoot == "" {
		cfg.MediaRoot = resolveMediaRoot()
	}
	if logger == nil {
		logger = log.Default()
	}
	client := &http.Client{
		Timeout: 60 * time.Second,
		CheckRedirect: func(*http.Request, []*http.Request) error {
			return http.ErrUseLastResponse
		},
	}
	return &restHandler{
		cfg:     cfg,
		store:   store,
		hub:     hub,
		client:  client,
		logger:  logger,
		limiter: newRateLimiterWithConfig(cfg, logger),
	}
}

func resolveMediaRoot() string {
	candidates := []string{"media", filepath.Join("..", "media"), filepath.Join("..", "..", "media")}
	for _, candidate := range candidates {
		if info, err := filepath.Abs(candidate); err == nil {
			if st, err := os.Stat(info); err == nil && st.IsDir() {
				return info
			}
		}
	}
	if abs, err := filepath.Abs("media"); err == nil {
		return abs
	}
	return "media"
}

var uuidRouteRE = regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`)

type nativeRoute int

const (
	routeNone nativeRoute = iota
	routeMe
	routeUsers
	routeConversations
	routeMessagesCreate
	routeMessagesSync
	routeMessagesHistory
	routeMessageDelete
	routeNotificationsPoll
	routeNotificationsReadAll
	routeAuthLogin
	routeAuthLogout
	routeDevices
	routeDeviceDelete
	routeBots
	routeBotDetail
	routeBotRotateKey
	routeAttachments
	routeGroups
	routeGroupDetail
	routeGroupAvatar
	routeGroupMembers
	routeGroupMembersAdd
	routeGroupMemberDetail
	routeChannels
	routeChannelDetail
	routeChannelAvatar
	routeChannelJoin
	routeChannelLeave
	routeChannelInviteRegenerate
	routeChannelJoinByInvite
	routeChannelMembers
	routeChannelPosts
)

// matchNativePath разбирает путь без привязки к методу: метод проверяется
// после аутентификации, как в api.decorators.api_endpoint. Для неизвестного
// пути под /api/v1/ или /openapi/v1/ base непустой, found=false — вызывающий
// отдаёт нативный JSON 404 без прокси в Django.
func (h *restHandler) matchNativePath(path string) (nativeRoute, string, string, []string, bool) {
	var base, rel string
	switch {
	case strings.HasPrefix(path, "/api/v1/"):
		base = "/api/v1"
		rel = strings.TrimPrefix(path, "/api/v1")
	case strings.HasPrefix(path, "/openapi/v1/"):
		base = "/openapi/v1"
		rel = strings.TrimPrefix(path, "/openapi/v1")
	default:
		return routeNone, "", "", nil, false
	}
	openAPI := base == "/openapi/v1"
	onlyAPI := !openAPI
	get := []string{http.MethodGet}
	post := []string{http.MethodPost}
	getPost := []string{http.MethodGet, http.MethodPost}
	del := []string{http.MethodDelete}
	getPatchDelete := []string{http.MethodGet, http.MethodPatch, http.MethodDelete}
	patchDelete := []string{http.MethodPatch, http.MethodDelete}

	switch rel {
	case "/me/":
		return routeMe, base, "", get, true
	case "/users/":
		return routeUsers, base, "", get, true
	case "/conversations/":
		return routeConversations, base, "", get, true
	case "/messages/":
		return routeMessagesCreate, base, "", post, true
	case "/messages/sync/":
		return routeMessagesSync, base, "", get, true
	case "/messages/history/":
		return routeMessagesHistory, base, "", get, true
	case "/notifications/poll/":
		return routeNotificationsPoll, base, "", get, true
	case "/notifications/read-all/":
		return routeNotificationsReadAll, base, "", post, true
	case "/auth/login/":
		if onlyAPI {
			return routeAuthLogin, base, "", post, true
		}
	case "/auth/logout/":
		if onlyAPI {
			return routeAuthLogout, base, "", post, true
		}
	case "/me/devices/":
		if onlyAPI {
			return routeDevices, base, "", getPost, true
		}
	case "/me/bots/":
		if onlyAPI {
			return routeBots, base, "", getPost, true
		}
	case "/groups/":
		if onlyAPI {
			return routeGroups, base, "", getPost, true
		}
	case "/channels/":
		if onlyAPI {
			return routeChannels, base, "", getPost, true
		}
	}
	if strings.HasPrefix(rel, "/messages/") && strings.HasSuffix(rel, "/") {
		idPart := strings.TrimSuffix(strings.TrimPrefix(rel, "/messages/"), "/")
		if uuidRouteRE.MatchString(idPart) {
			return routeMessageDelete, base, idPart, del, true
		}
	}
	if strings.HasPrefix(rel, "/attachments/") && strings.HasSuffix(rel, "/") {
		idPart := strings.TrimSuffix(strings.TrimPrefix(rel, "/attachments/"), "/")
		if uuidRouteRE.MatchString(idPart) {
			return routeAttachments, base, idPart, get, true
		}
	}
	if onlyAPI {
		if strings.HasPrefix(rel, "/me/devices/") && strings.HasSuffix(rel, "/") {
			idPart := strings.TrimSuffix(strings.TrimPrefix(rel, "/me/devices/"), "/")
			if uuidRouteRE.MatchString(idPart) {
				return routeDeviceDelete, base, idPart, del, true
			}
		}
		if strings.HasPrefix(rel, "/me/bots/") && strings.HasSuffix(rel, "/rotate-key/") {
			idPart := strings.TrimSuffix(strings.TrimPrefix(rel, "/me/bots/"), "/rotate-key/")
			if idPart != "" && strings.Trim(idPart, "0123456789") == "" {
				return routeBotRotateKey, base, idPart, post, true
			}
		}
		if strings.HasPrefix(rel, "/me/bots/") && strings.HasSuffix(rel, "/") {
			idPart := strings.TrimSuffix(strings.TrimPrefix(rel, "/me/bots/"), "/")
			if idPart != "" && strings.Trim(idPart, "0123456789") == "" {
				return routeBotDetail, base, idPart, getPatchDelete, true
			}
		}
		if strings.HasPrefix(rel, "/groups/") && strings.HasSuffix(rel, "/") {
			if strings.HasSuffix(rel, "/avatar/") {
				idPart := strings.TrimSuffix(strings.TrimPrefix(rel, "/groups/"), "/avatar/")
				if uuidRouteRE.MatchString(idPart) {
					return routeGroupAvatar, base, idPart, post, true
				}
			}
			if strings.HasSuffix(rel, "/members/add/") {
				idPart := strings.TrimSuffix(strings.TrimPrefix(rel, "/groups/"), "/members/add/")
				if uuidRouteRE.MatchString(idPart) {
					return routeGroupMembersAdd, base, idPart, post, true
				}
			}
			if strings.HasSuffix(rel, "/members/") {
				idPart := strings.TrimSuffix(strings.TrimPrefix(rel, "/groups/"), "/members/")
				if uuidRouteRE.MatchString(idPart) {
					return routeGroupMembers, base, idPart, get, true
				}
			}
			idPart := strings.TrimSuffix(strings.TrimPrefix(rel, "/groups/"), "/")
			if uuidRouteRE.MatchString(idPart) {
				return routeGroupDetail, base, idPart, getPatchDelete, true
			}
		}
		if strings.HasPrefix(rel, "/groups/") && strings.Contains(rel, "/members/") {
			parts := strings.Split(strings.Trim(rel, "/"), "/")
			if len(parts) == 4 && parts[0] == "groups" && parts[2] == "members" &&
				uuidRouteRE.MatchString(parts[1]) && parts[3] != "" &&
				strings.Trim(parts[3], "0123456789") == "" {
				return routeGroupMemberDetail, base, parts[1] + "|" + parts[3], patchDelete, true
			}
		}
		if strings.HasPrefix(rel, "/channels/invites/") && strings.HasSuffix(rel, "/join/") {
			idPart := strings.TrimSuffix(strings.TrimPrefix(rel, "/channels/invites/"), "/join/")
			if uuidRouteRE.MatchString(idPart) {
				return routeChannelJoinByInvite, base, idPart, post, true
			}
		}
		if strings.HasPrefix(rel, "/channels/") && strings.HasSuffix(rel, "/") {
			if strings.HasSuffix(rel, "/avatar/") {
				idPart := strings.TrimSuffix(strings.TrimPrefix(rel, "/channels/"), "/avatar/")
				if uuidRouteRE.MatchString(idPart) {
					return routeChannelAvatar, base, idPart, post, true
				}
			}
			if strings.HasSuffix(rel, "/members/") {
				idPart := strings.TrimSuffix(strings.TrimPrefix(rel, "/channels/"), "/members/")
				if uuidRouteRE.MatchString(idPart) {
					return routeChannelMembers, base, idPart, get, true
				}
			}
			if strings.HasSuffix(rel, "/join/") {
				idPart := strings.TrimSuffix(strings.TrimPrefix(rel, "/channels/"), "/join/")
				if uuidRouteRE.MatchString(idPart) {
					return routeChannelJoin, base, idPart, post, true
				}
			}
			if strings.HasSuffix(rel, "/leave/") {
				idPart := strings.TrimSuffix(strings.TrimPrefix(rel, "/channels/"), "/leave/")
				if uuidRouteRE.MatchString(idPart) {
					return routeChannelLeave, base, idPart, post, true
				}
			}
			if strings.HasSuffix(rel, "/invite/regenerate/") {
				idPart := strings.TrimSuffix(strings.TrimPrefix(rel, "/channels/"), "/invite/regenerate/")
				if uuidRouteRE.MatchString(idPart) {
					return routeChannelInviteRegenerate, base, idPart, post, true
				}
			}
		}
	}
	if strings.HasPrefix(rel, "/channels/") && strings.HasSuffix(rel, "/posts/") {
		idPart := strings.TrimSuffix(strings.TrimPrefix(rel, "/channels/"), "/posts/")
		if uuidRouteRE.MatchString(idPart) {
			return routeChannelPosts, base, idPart, post, true
		}
	}
	if onlyAPI && strings.HasPrefix(rel, "/channels/") && strings.HasSuffix(rel, "/") {
		idPart := strings.TrimSuffix(strings.TrimPrefix(rel, "/channels/"), "/")
		if uuidRouteRE.MatchString(idPart) {
			return routeChannelDetail, base, idPart, getPatchDelete, true
		}
	}
	return routeNone, base, "", nil, false
}

func (h *restHandler) matchNative(method, path string) (nativeRoute, string, string) {
	route, base, param, allowed, found := h.matchNativePath(path)
	if !found || !containsString(allowed, method) {
		return routeNone, base, ""
	}
	return route, base, param
}

func routeScope(route nativeRoute, method string) string {
	_ = method
	switch route {
	case routeMe, routeUsers:
		return "profile:read"
	case routeConversations, routeMessagesSync, routeMessagesHistory:
		return "messages:read"
	case routeMessagesCreate, routeMessageDelete:
		return "messages:write"
	case routeNotificationsPoll, routeNotificationsReadAll:
		return "notifications:read"
	case routeAuthLogout:
		return ""
	case routeDevices, routeDeviceDelete:
		return "devices:manage"
	case routeBots, routeBotDetail, routeBotRotateKey:
		return "bots:manage"
	case routeAttachments:
		return "messages:read"
	case routeGroups, routeGroupDetail, routeChannels, routeChannelDetail:
		return ""
	case routeGroupMembers:
		return "groups:read"
	case routeGroupAvatar, routeGroupMembersAdd, routeGroupMemberDetail:
		return "groups:manage"
	case routeChannelMembers:
		return "channels:read"
	case routeChannelAvatar, routeChannelJoin, routeChannelLeave,
		routeChannelInviteRegenerate, routeChannelJoinByInvite:
		return "channels:manage"
	case routeChannelPosts:
		return "messages:write"
	default:
		return ""
	}
}

// routeActionScope — scope-проверка внутри вьюхи Django (_require_scope)
// для ручек групп/каналов, у которых декоратор объявляет scopes=[].
func routeActionScope(route nativeRoute, method string) string {
	switch route {
	case routeGroups, routeGroupDetail:
		if method == http.MethodGet {
			return "groups:read"
		}
		return "groups:manage"
	case routeChannels, routeChannelDetail:
		if method == http.MethodGet {
			return "channels:read"
		}
		return "channels:manage"
	default:
		return ""
	}
}

func writeInsufficientScope(w http.ResponseWriter, scope string) {
	writeRESTError(w, restError(http.StatusForbidden, "insufficient_scope",
		"Недостаточно прав у токена",
		map[string]any{"required_scopes": []string{scope}}, nil))
}

func writeMethodNotAllowed(w http.ResponseWriter, method string, allowed []string) {
	writeRESTError(w, restError(http.StatusMethodNotAllowed, "method_not_allowed",
		fmt.Sprintf("Метод %s не поддерживается", method),
		map[string]any{"allowed": allowed},
		map[string][]string{"Allow": {strings.Join(allowed, ", ")}}))
}

func (h *restHandler) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	route, base, param, allowed, found := h.matchNativePath(r.URL.Path)
	if !found {
		if base != "" {
			writeRESTError(w, restError(http.StatusNotFound, "not_found",
				"Раздел API не найден", map[string]any{}, nil))
			return
		}
		h.proxyToDjango(w, r)
		return
	}
	now := time.Now().UTC()
	if route == routeAuthLogin {
		if !containsString(allowed, r.Method) {
			writeMethodNotAllowed(w, r.Method, allowed)
			return
		}
		clientIP := h.clientIP(r)
		if clientIP == "" {
			clientIP = "unknown"
		}
		limiterKey := "auth_login:ip:" + clientIP
		if h.limiter != nil && !h.limiter.allow(limiterKey, 20, 300*time.Second, now) {
			retryAfter := 300
			headers := map[string][]string{"Retry-After": {strconv.Itoa(retryAfter)}}
			writeRESTError(w, restError(http.StatusTooManyRequests, "rate_limited",
				"Слишком много запросов. Попробуйте позже.",
				map[string]any{"retry_after_seconds": retryAfter}, headers))
			return
		}
		ctx := &restContext{request: r, basePath: base, now: now.Truncate(time.Microsecond)}
		if herr := h.handleAuthLogin(w, ctx); herr != nil {
			h.writeHandlerError(w, r, herr)
		}
		return
	}
	identity, err := h.authenticateRequest(r, base, routeScope(route, r.Method))
	if err != nil {
		if errors.Is(err, sql.ErrConnDone) || errors.Is(err, sql.ErrTxDone) {
			h.logger.Printf("rest auth db error: %v", err)
			writeRESTError(w, restError(http.StatusInternalServerError, "internal_error", "Внутренняя ошибка сервера", nil, nil))
			return
		}
		var apiErr *APIError
		if errors.As(err, &apiErr) {
			writeRESTError(w, apiErr)
			return
		}
		h.logger.Printf("rest auth error: %v", err)
		writeRESTError(w, restError(http.StatusInternalServerError, "internal_error", "Внутренняя ошибка сервера", nil, nil))
		return
	}
	if !containsString(allowed, r.Method) {
		writeMethodNotAllowed(w, r.Method, allowed)
		return
	}
	if key, limit, period, ok := restRateLimitRule(route, base); ok && h.limiter != nil {
		limiterKey := key + ":user:" + strconv.FormatInt(identity.UserID, 10)
		if !h.limiter.allow(limiterKey, limit, period, now) {
			retryAfter := int(period / time.Second)
			headers := map[string][]string{"Retry-After": {strconv.Itoa(retryAfter)}}
			writeRESTError(w, restError(http.StatusTooManyRequests, "rate_limited",
				"Слишком много запросов. Попробуйте позже.",
				map[string]any{"retry_after_seconds": retryAfter}, headers))
			return
		}
	}
	if scope := routeActionScope(route, r.Method); scope != "" && !identity.IsBot &&
		!containsString(identity.Scopes, scope) {
		writeInsufficientScope(w, scope)
		return
	}
	ctx := &restContext{
		request:  r,
		identity: identity,
		basePath: base,
		now:      now.Truncate(time.Microsecond),
		param:    param,
	}
	var herr error
	switch route {
	case routeMe:
		herr = h.handleMe(w, ctx)
	case routeUsers:
		herr = h.handleSearchUsers(w, ctx)
	case routeConversations:
		herr = h.handleConversations(w, ctx)
	case routeMessagesCreate:
		herr = h.handleSendMessage(w, ctx)
	case routeMessagesSync:
		herr = h.handleSyncMessages(w, ctx)
	case routeMessagesHistory:
		herr = h.handleMessageHistory(w, ctx)
	case routeMessageDelete:
		herr = h.handleDeleteMessage(w, ctx)
	case routeNotificationsPoll:
		herr = h.handlePollNotifications(w, ctx)
	case routeNotificationsReadAll:
		herr = h.handleReadAllNotifications(w, ctx)
	case routeAuthLogout:
		herr = h.handleAuthLogout(w, ctx)
	case routeDevices:
		herr = h.handleDevices(w, ctx)
	case routeDeviceDelete:
		herr = h.handleDeviceDelete(w, ctx)
	case routeBots:
		herr = h.handleBots(w, ctx)
	case routeBotDetail:
		herr = h.handleBotDetail(w, ctx)
	case routeBotRotateKey:
		herr = h.handleBotRotateKey(w, ctx)
	case routeAttachments:
		herr = h.handleAttachment(w, ctx)
	case routeGroups:
		herr = h.handleGroups(w, ctx)
	case routeGroupDetail:
		herr = h.handleGroupDetail(w, ctx)
	case routeGroupAvatar:
		herr = h.handleGroupAvatar(w, ctx)
	case routeGroupMembers:
		herr = h.handleGroupMembers(w, ctx)
	case routeGroupMembersAdd:
		herr = h.handleGroupMembersAdd(w, ctx)
	case routeGroupMemberDetail:
		herr = h.handleGroupMemberDetail(w, ctx)
	case routeChannels:
		herr = h.handleChannels(w, ctx)
	case routeChannelDetail:
		herr = h.handleChannelDetail(w, ctx)
	case routeChannelAvatar:
		herr = h.handleChannelAvatar(w, ctx)
	case routeChannelJoin:
		herr = h.handleChannelJoin(w, ctx)
	case routeChannelLeave:
		herr = h.handleChannelLeave(w, ctx)
	case routeChannelInviteRegenerate:
		herr = h.handleChannelInviteRegenerate(w, ctx)
	case routeChannelJoinByInvite:
		herr = h.handleChannelJoinByInvite(w, ctx)
	case routeChannelMembers:
		herr = h.handleChannelMembers(w, ctx)
	case routeChannelPosts:
		herr = h.handleChannelPost(w, ctx)
	}
	if herr != nil {
		h.writeHandlerError(w, r, herr)
	}
}

func (h *restHandler) writeHandlerError(w http.ResponseWriter, r *http.Request, herr error) {
	var apiErr *APIError
	if errors.As(herr, &apiErr) {
		writeRESTError(w, apiErr)
		return
	}
	h.logger.Printf("rest %s %s failed: %v", r.Method, r.URL.Path, herr)
	writeRESTError(w, restError(http.StatusInternalServerError, "internal_error", "Внутренняя ошибка сервера", nil, nil))
}

// clientIP повторяет users.utils.get_client_ip: адрес сокета либо, при
// USE_X_FORWARDED_FOR и запросе от доверенного прокси, первый недоверенный
// адрес из X-Forwarded-For справа налево.
func (h *restHandler) clientIP(r *http.Request) string {
	remote := r.RemoteAddr
	if host, _, err := net.SplitHostPort(remote); err == nil {
		remote = host
	}
	remote = canonicalIP(remote)
	if remote == "" {
		remote = strings.TrimSpace(r.RemoteAddr)
	}
	if !h.cfg.UseXForwardedFor || remote == "" {
		return remote
	}
	trusted := false
	for _, proxy := range h.cfg.TrustedProxies {
		if canonicalIP(proxy) == remote || proxy == remote {
			trusted = true
			break
		}
	}
	if !trusted {
		return remote
	}
	forwarded := r.Header.Get("X-Forwarded-For")
	if forwarded == "" {
		return remote
	}
	hops := strings.Split(forwarded, ",")
	for i := len(hops) - 1; i >= 0; i-- {
		hop := canonicalIP(strings.TrimSpace(hops[i]))
		if hop == "" {
			continue
		}
		isTrusted := false
		for _, proxy := range h.cfg.TrustedProxies {
			if canonicalIP(proxy) == hop || proxy == hop {
				isTrusted = true
				break
			}
		}
		if isTrusted {
			continue
		}
		return hop
	}
	return remote
}

func canonicalIP(raw string) string {
	raw = strings.TrimSpace(raw)
	if raw == "" {
		return ""
	}
	parsed := net.ParseIP(raw)
	if parsed == nil {
		return ""
	}
	if v4 := parsed.To4(); v4 != nil {
		return v4.String()
	}
	return parsed.String()
}

type restContext struct {
	request  *http.Request
	identity *restIdentity
	basePath string
	now      time.Time
	param    string
}

func (c *restContext) userID() int64 { return c.identity.UserID }

var hopByHopHeaders = []string{
	"Connection", "Proxy-Connection", "Keep-Alive", "Proxy-Authenticate",
	"Proxy-Authorization", "Te", "Trailer", "Transfer-Encoding", "Upgrade",
}

func stripHopByHop(header http.Header) {
	for _, value := range header.Values("Connection") {
		for _, token := range strings.Split(value, ",") {
			if name := strings.TrimSpace(token); name != "" {
				header.Del(name)
			}
		}
	}
	for _, name := range hopByHopHeaders {
		header.Del(name)
	}
}

func (h *restHandler) proxyToDjango(w http.ResponseWriter, r *http.Request) {
	target := strings.TrimRight(h.cfg.DjangoInternalURL, "/") + r.URL.RequestURI()
	req, err := http.NewRequestWithContext(r.Context(), r.Method, target, r.Body)
	if err != nil {
		h.logger.Printf("rest proxy request build: %v", err)
		writeRESTError(w, restError(http.StatusBadGateway, "internal_error", "Backend временно недоступен", nil, nil))
		return
	}
	req.Header = r.Header.Clone()
	stripHopByHop(req.Header)
	req.Host = r.Host
	req.ContentLength = r.ContentLength
	resp, err := h.client.Do(req)
	if err != nil {
		h.logger.Printf("rest proxy %s %s failed: %v", r.Method, r.URL.Path, err)
		writeRESTError(w, restError(http.StatusBadGateway, "internal_error", "Backend временно недоступен", nil, nil))
		return
	}
	defer resp.Body.Close()
	stripHopByHop(resp.Header)
	for key, values := range resp.Header {
		for _, value := range values {
			w.Header().Add(key, value)
		}
	}
	w.WriteHeader(resp.StatusCode)
	_, _ = io.Copy(w, resp.Body)
}

func sortedUnique(values []string) []string {
	seen := map[string]struct{}{}
	out := make([]string, 0, len(values))
	for _, value := range values {
		if _, ok := seen[value]; ok {
			continue
		}
		seen[value] = struct{}{}
		out = append(out, value)
	}
	sort.Strings(out)
	return out
}

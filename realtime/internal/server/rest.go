package server

import (
	"bytes"
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"io"
	"log"
	"mime"
	"mime/multipart"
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
		limiter: newRateLimiter(),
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
)

func (h *restHandler) matchNative(method, path string) (nativeRoute, string, string) {
	var base, rel string
	switch {
	case strings.HasPrefix(path, "/api/v1/"):
		base = "/api/v1"
		rel = strings.TrimPrefix(path, "/api/v1")
	case strings.HasPrefix(path, "/openapi/v1/"):
		base = "/openapi/v1"
		rel = strings.TrimPrefix(path, "/openapi/v1")
	default:
		return routeNone, "", ""
	}
	switch {
	case method == http.MethodGet && rel == "/me/":
		return routeMe, base, ""
	case method == http.MethodGet && rel == "/users/":
		return routeUsers, base, ""
	case method == http.MethodGet && rel == "/conversations/":
		return routeConversations, base, ""
	case method == http.MethodPost && rel == "/messages/":
		return routeMessagesCreate, base, ""
	case method == http.MethodGet && rel == "/messages/sync/":
		return routeMessagesSync, base, ""
	case method == http.MethodGet && rel == "/messages/history/":
		return routeMessagesHistory, base, ""
	case method == http.MethodGet && rel == "/notifications/poll/":
		return routeNotificationsPoll, base, ""
	case method == http.MethodPost && rel == "/notifications/read-all/":
		return routeNotificationsReadAll, base, ""
	case method == http.MethodDelete && strings.HasPrefix(rel, "/messages/") && strings.HasSuffix(rel, "/"):
		idPart := strings.TrimSuffix(strings.TrimPrefix(rel, "/messages/"), "/")
		if uuidRouteRE.MatchString(idPart) {
			return routeMessageDelete, base, idPart
		}
	}
	return routeNone, "", ""
}

func routeScope(route nativeRoute) string {
	switch route {
	case routeMe, routeUsers:
		return "profile:read"
	case routeConversations, routeMessagesSync, routeMessagesHistory:
		return "messages:read"
	case routeMessagesCreate, routeMessageDelete:
		return "messages:write"
	case routeNotificationsPoll, routeNotificationsReadAll:
		return "notifications:read"
	default:
		return ""
	}
}

func (h *restHandler) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	route, base, param := h.matchNative(r.Method, r.URL.Path)
	if route == routeNone {
		h.proxyToDjango(w, r)
		return
	}
	identity, err := h.authenticateRequest(r, base, routeScope(route))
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
	if key, limit, period, ok := restRateLimitRule(route, base); ok && h.limiter != nil {
		limiterKey := key + ":user:" + strconv.FormatInt(identity.UserID, 10)
		if !h.limiter.allow(limiterKey, limit, period, time.Now().UTC()) {
			retryAfter := int(period / time.Second)
			headers := map[string][]string{"Retry-After": {strconv.Itoa(retryAfter)}}
			writeRESTError(w, restError(http.StatusTooManyRequests, "rate_limited",
				"Слишком много запросов. Попробуйте позже.",
				map[string]any{"retry_after_seconds": retryAfter}, headers))
			return
		}
	}
	ctx := &restContext{
		request:  r,
		identity: identity,
		basePath: base,
		now:      time.Now().UTC().Truncate(time.Microsecond),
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
	}
	if herr != nil {
		var apiErr *APIError
		if errors.As(herr, &apiErr) {
			writeRESTError(w, apiErr)
			return
		}
		h.logger.Printf("rest %s %s failed: %v", r.Method, r.URL.Path, herr)
		writeRESTError(w, restError(http.StatusInternalServerError, "internal_error", "Внутренняя ошибка сервера", nil, nil))
	}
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

package server

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"strconv"
	"strings"
)

func writeAPIError(w http.ResponseWriter, err error) {
	var apiErr *APIError
	if !errors.As(err, &apiErr) {
		apiErr = &APIError{Status: http.StatusInternalServerError, Code: "server_error", Message: "Внутренняя ошибка сервера"}
	}
	body := map[string]any{"error": map[string]any{
		"code": apiErr.Code, "message": apiErr.Message,
	}}
	if len(apiErr.Details) > 0 {
		body["error"].(map[string]any)["details"] = apiErr.Details
	}
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	for key, values := range apiErr.Headers {
		for _, value := range values {
			w.Header().Add(key, value)
		}
	}
	w.WriteHeader(apiErr.Status)
	_ = json.NewEncoder(w).Encode(body)
}

func requireMethod(w http.ResponseWriter, r *http.Request, allowed ...string) bool {
	for _, method := range allowed {
		if r.Method == method {
			return true
		}
	}
	allowedHeader := strings.Join(allowed, ", ")
	w.Header().Set("Allow", allowedHeader)
	writeAPIError(w, &APIError{
		Status:  http.StatusMethodNotAllowed,
		Code:    "method_not_allowed",
		Message: "Метод не поддерживается",
		Details: map[string]any{"allowed": allowed},
	})
	return false
}

// --- Разбор запросов ------------------------------------------------------

func parseLimitValue(raw string) (int, error) {
	value, err := strconv.Atoi(strings.TrimSpace(raw))
	switch {
	case err != nil || value < 1:
		return 30, apiErr(http.StatusBadRequest, "validation_error",
			"Параметр limit должен быть целым числом",
			withDetails(map[string]any{"field": "limit", "reason": "expected_integer"}))
	case value > 100:
		return 30, apiErr(http.StatusBadRequest, "validation_error",
			"Максимальное значение параметра limit — 100",
			withDetails(map[string]any{"field": "limit", "min": 1, "max": 100}))
	}
	return value, nil
}

func withDetails(details map[string]any) func(*APIError) {
	return func(err *APIError) { err.Details = details }
}

func parseJSONBody(r *http.Request, allowEmpty bool) (map[string]any, error) {
	if strings.TrimSpace(r.Header.Get("Content-Type")) != "application/json" &&
		strings.HasPrefix(strings.TrimSpace(r.Header.Get("Content-Type")), "application/json;") == false {
		contentType := r.Header.Get("Content-Type")
		return nil, apiErr(http.StatusUnsupportedMediaType, "unsupported_media_type",
			"Ожидается application/json",
			func(err *APIError) { err.Details = map[string]any{"content_type": contentType} })
	}
	defer r.Body.Close()
	decoder := json.NewDecoder(r.Body)
	decoder.DisallowUnknownFields()
	var payload map[string]any
	if err := decoder.Decode(&payload); err != nil {
		if errors.Is(err, io.EOF) && allowEmpty {
			return map[string]any{}, nil
		}
		return nil, apiErr(http.StatusBadRequest, "invalid_json", "Некорректный JSON")
	}
	if payload == nil {
		return nil, apiErr(http.StatusBadRequest, "invalid_json", "Некорректный JSON")
	}
	return payload, nil
}

// --- Хендлер --------------------------------------------------------------

var nativePrefixes = []string{"/api/v1/", "/openapi/v1/"}

func isNativePath(path string) bool {
	for _, prefix := range nativePrefixes {
		if strings.HasPrefix(path, prefix) {
			return true
		}
	}
	return false
}

// isNativeEndpoint проверяет список ручек, которые Go реализует сам.
func (h *restHandler) isNativeEndpoint(method, path string) bool {
	routes := []struct {
		method string
		prefix string
		suffix string
	}{
		{http.MethodGet, "", "/me/"},
		{http.MethodGet, "", "/users/"},
		{http.MethodGet, "", "/conversations/"},
		{http.MethodPost, "", "/messages/"},
		{http.MethodGet, "", "/messages/sync/"},
		{http.MethodGet, "", "/messages/history/"},
		{http.MethodDelete, "/messages/", ""},
		{http.MethodGet, "", "/notifications/poll/"},
		{http.MethodPost, "", "/notifications/read-all/"},
	}
	for _, route := range routes {
		if route.method != method {
			continue
		}
		if route.suffix != "" && strings.HasSuffix(path, route.suffix) {
			return true
		}
		if route.prefix != "" && strings.Contains(path, route.prefix) && strings.HasSuffix(path, route.suffix) {
			return true
		}
	}
	return false
}

func (h *restHandler) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	path := r.URL.Path
	if h.isNativeEndpoint(r.Method, path) {
		h.dispatchNative(w, r)
		return
	}
	h.proxyToDjango(w, r)
}

func (h *restHandler) dispatchNative(w http.ResponseWriter, r *http.Request) {
	basePath := "/api/v1"
	if strings.HasPrefix(r.URL.Path, "/openapi/v1/") {
		basePath = "/openapi/v1"
	}
	identity, err := h.authenticateRequest(r, basePath)
	if err != nil {
		writeAPIError(w, err)
		return
	}
	ctx := &restContext{request: r, identity: identity, basePath: basePath}

	switch {
	case strings.HasSuffix(r.URL.Path, "/me/"):
		h.handleMe(w, ctx)
	case strings.HasSuffix(r.URL.Path, "/users/"):
		h.handleSearchUsers(w, ctx)
	case strings.HasSuffix(r.URL.Path, "/conversations/"):
		h.handleConversations(w, ctx)
	case r.URL.Path == basePath+"/messages/" && r.Method == http.MethodPost:
		h.handleSendMessage(w, ctx)
	case strings.HasSuffix(r.URL.Path, "/messages/sync/"):
		h.handleSyncMessages(w, ctx)
	case strings.HasSuffix(r.URL.Path, "/messages/history/"):
		h.handleMessageHistory(w, ctx)
	case strings.Contains(r.URL.Path, "/messages/") && r.Method == http.MethodDelete:
		h.handleDeleteMessage(w, ctx)
	case strings.HasSuffix(r.URL.Path, "/notifications/poll/"):
		h.handlePollNotifications(w, ctx)
	case strings.HasSuffix(r.URL.Path, "/notifications/read-all/") && r.Method == http.MethodPost:
		h.handleReadAllNotifications(w, ctx)
	default:
		h.proxyToDjango(w, r)
	}
}

func (h *restHandler) authenticateRequest(r *http.Request, basePath string) (*AuthIdentity, error) {
	token := presentedBearerToken(r)
	if token == "" {
		return nil, &APIError{
			Status:  http.StatusUnauthorized,
			Code:    "unauthorized",
			Message: "Требуется заголовок Authorization: Bearer <токен>",
			Headers: map[string][]string{"WWW-Authenticate": {"Bearer"}},
		}
	}
	if strings.HasPrefix(basePath, "/openapi") {
		userID, err := h.store.AuthenticateBotToken(context.Background(), token)
		if err != nil {
			return nil, err
		}
		return h.loadIdentity(context.Background(), userID, "bot"), nil
	}
	userID, err := h.store.AuthenticateDeviceToken(context.Background(), token)
	if err != nil {
		return nil, err
	}
	return h.loadIdentity(context.Background(), userID, "device"), nil
}

func (h *restHandler) loadIdentity(ctx context.Context, userID int64, kind string) *AuthIdentity {
	user, err := h.store.GetUserByID(ctx, userID)
	if err != nil {
		return &AuthIdentity{UserID: userID, Kind: kind}
	}
	return &AuthIdentity{
		UserID:      user.ID,
		IsBot:       user.IsBot,
		Username:    user.Username,
		DisplayName: user.DisplayName,
		Kind:        kind,
	}
}

// proxyToDjango пересылает запрос в Django с сохранением метода, пути, query,
// заголовков и тела. Ответ возвращается как есть, без редиректов.
func (h *restHandler) proxyToDjango(w http.ResponseWriter, r *http.Request) {
	target := strings.TrimRight(h.cfg.DjangoInternalURL, "/") + r.URL.RequestURI()
	req, err := http.NewRequestWithContext(r.Context(), r.Method, target, r.Body)
	if err != nil {
		writeAPIError(w, apiErr(http.StatusBadGateway, "upstream_unavailable", "Backend недоступен"))
		return
	}
	req.Header = r.Header.Clone()
	req.Host = r.Host
	resp, err := h.client.Do(req)
	if err != nil {
		writeAPIError(w, apiErr(http.StatusBadGateway, "upstream_unavailable", "Backend недоступен"))
		return
	}
	defer resp.Body.Close()
	for key, values := range resp.Header {
		for _, value := range values {
			w.Header().Add(key, value)
		}
	}
	w.WriteHeader(resp.StatusCode)
	_, _ = copyBuffer(w, resp.Body)
}

func copyBuffer(dst http.ResponseWriter, src interface{ Read([]byte) (int, error) }) (int64, error) {
	buf := make([]byte, 32*1024)
	var total int64
	for {
		n, err := src.Read(buf)
		if n > 0 {
			written, werr := dst.Write(buf[:n])
			total += int64(written)
			if werr != nil {
				return total, werr
			}
		}
		if err != nil {
			if err.Error() == "EOF" {
				return total, nil
			}
			return total, err
		}
	}
}

// Заглушки ручек — будут заполнены в subsequent commits.
func (h *restHandler) handleMe(w http.ResponseWriter, ctx *restContext) {
	writeAPIError(w, apiErr(http.StatusNotImplemented, "not_implemented", "Ручка в разработке"))
}

func (h *restHandler) handleSearchUsers(w http.ResponseWriter, ctx *restContext) {
	writeAPIError(w, apiErr(http.StatusNotImplemented, "not_implemented", "Ручка в разработке"))
}

func (h *restHandler) handleConversations(w http.ResponseWriter, ctx *restContext) {
	writeAPIError(w, apiErr(http.StatusNotImplemented, "not_implemented", "Ручка в разработке"))
}

func (h *restHandler) handleSendMessage(w http.ResponseWriter, ctx *restContext) {
	writeAPIError(w, apiErr(http.StatusNotImplemented, "not_implemented", "Ручка в разработке"))
}

func (h *restHandler) handleSyncMessages(w http.ResponseWriter, ctx *restContext) {
	writeAPIError(w, apiErr(http.StatusNotImplemented, "not_implemented", "Ручка в разработке"))
}

func (h *restHandler) handleMessageHistory(w http.ResponseWriter, ctx *restContext) {
	writeAPIError(w, apiErr(http.StatusNotImplemented, "not_implemented", "Ручка в разработке"))
}

func (h *restHandler) handleDeleteMessage(w http.ResponseWriter, ctx *restContext) {
	writeAPIError(w, apiErr(http.StatusNotImplemented, "not_implemented", "Ручка в разработке"))
}

func (h *restHandler) handlePollNotifications(w http.ResponseWriter, ctx *restContext) {
	writeAPIError(w, apiErr(http.StatusNotImplemented, "not_implemented", "Ручка в разработке"))
}

func (h *restHandler) handleReadAllNotifications(w http.ResponseWriter, ctx *restContext) {
	writeAPIError(w, apiErr(http.StatusNotImplemented, "not_implemented", "Ручка в разработке"))
}

type restContext struct {
	request  *http.Request
	identity *AuthIdentity
	basePath string
}

var _ = url.Parse
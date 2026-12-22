package server

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"strings"
	"time"
)

const wsSubprotocolV1 = "constanta.v1"

type Authenticator struct {
	store      *Store
	cfg        Config
	httpClient *http.Client
}

func NewAuthenticator(store *Store, cfg Config) *Authenticator {
	return &Authenticator{
		store: store,
		cfg:   cfg,
		httpClient: &http.Client{
			Timeout: 4 * time.Second,
		},
	}
}

type credentials struct {
	Token       string
	SessionID   string
	viaCookie   bool
	Subprotocol string // выбранный constanta.v1 либо ""
}

// extractCredentials разбирает Authorization, субпротокол bearer.<token>
// и cookie sessionid. Приоритет: заголовок Authorization, затем субпротокол,
// затем cookie (используется веб-клиентом на время миграции).
func extractCredentials(r *http.Request) credentials {
	var out credentials
	if header := strings.TrimSpace(r.Header.Get("Authorization")); header != "" {
		scheme, value, ok := strings.Cut(header, " ")
		if ok && strings.EqualFold(scheme, "Bearer") {
			out.Token = strings.TrimSpace(value)
		}
	}
	if protocols := r.Header.Values("Sec-WebSocket-Protocol"); len(protocols) > 0 {
		for _, line := range protocols {
			for _, raw := range strings.Split(line, ",") {
				proto := strings.TrimSpace(raw)
				if proto == "" {
					continue
				}
				if strings.EqualFold(proto, wsSubprotocolV1) {
					out.Subprotocol = wsSubprotocolV1
					continue
				}
				if out.Token == "" && strings.HasPrefix(strings.ToLower(proto), "bearer.") {
					out.Token = proto[len("bearer."):]
				}
			}
		}
	}
	if out.Token == "" {
		if cookie, err := r.Cookie("sessionid"); err == nil {
			if value := strings.TrimSpace(cookie.Value); value != "" {
				out.SessionID = value
				out.viaCookie = true
			}
		}
	}
	return out
}

// checkOrigin проверяет Origin. Для токенной авторизации источник не важен
// (если явно не задан список WS_ALLOWED_ORIGINS); cookie-сессия разрешена
// только same-origin, чтобы сторонний сайт не мог открыть сокет от имени
// пользователя.
func checkOrigin(r *http.Request, creds credentials, allowed []string) bool {
	origin := strings.TrimSpace(r.Header.Get("Origin"))
	if origin == "" {
		return true
	}
	if len(allowed) > 0 {
		for _, candidate := range allowed {
			if candidate == "*" || strings.EqualFold(candidate, origin) {
				return true
			}
		}
		return false
	}
	if !creds.viaCookie {
		return true
	}
	parsed, err := url.Parse(origin)
	if err != nil {
		return false
	}
	return strings.EqualFold(parsed.Host, r.Host)
}

func (a *Authenticator) Authenticate(ctx context.Context, creds credentials) (*AuthIdentity, *APIError) {
	if creds.Token != "" {
		return a.store.AuthenticateToken(ctx, creds.Token)
	}
	if creds.SessionID != "" {
		return a.authSession(ctx, creds.SessionID)
	}
	return nil, apiErr(401, "unauthorized", "Требуется Bearer-токен или сессия")
}

// authSession проверяет cookie Django-сессии через внутреннюю ручку
// Django (/internal/ws-auth/): владение сессией и метка пароля остаются
// в Django.
func (a *Authenticator) authSession(ctx context.Context, sessionKey string) (*AuthIdentity, *APIError) {
	if strings.TrimSpace(a.cfg.InternalSecret) == "" {
		return nil, apiErr(503, "internal_error", "Внутренняя авторизация не настроена")
	}
	body, _ := json.Marshal(map[string]string{"sessionid": sessionKey})
	url := a.cfg.DjangoInternalURL + "/internal/ws-auth/"
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, url, bytes.NewReader(body))
	if err != nil {
		return nil, apiErr(503, "internal_error", "Не удалось проверить сессию")
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("X-Internal-Token", a.cfg.InternalSecret)
	resp, err := a.httpClient.Do(req)
	if err != nil {
		return nil, apiErr(503, "internal_error", "Сервер авторизации недоступен")
	}
	defer resp.Body.Close()
	raw, _ := io.ReadAll(io.LimitReader(resp.Body, 64*1024))
	if resp.StatusCode == http.StatusOK {
		var payload struct {
			UserID      int64  `json:"user_id"`
			DisplayName string `json:"display_name"`
			IsBot       bool   `json:"is_bot"`
		}
		if err := json.Unmarshal(raw, &payload); err != nil || payload.UserID <= 0 || payload.IsBot {
			return nil, apiErr(401, "unauthorized", "Сессия недействительна")
		}
		return &AuthIdentity{
			UserID:      payload.UserID,
			IsBot:       payload.IsBot,
			DisplayName: payload.DisplayName,
			Kind:        "session",
			SessionID:   sessionKey,
			Scopes:      nil,
		}, nil
	}
	if resp.StatusCode == http.StatusUnauthorized {
		return nil, apiErr(401, "unauthorized", "Сессия недействительна")
	}
	if resp.StatusCode == http.StatusForbidden {
		return nil, apiErr(403, "forbidden", "Аккаунт отключён или заблокирован")
	}
	var generic struct {
		Error struct {
			Code    string `json:"code"`
			Message string `json:"message"`
		} `json:"error"`
	}
	if json.Unmarshal(raw, &generic) == nil && generic.Error.Code != "" {
		if resp.StatusCode >= 400 && resp.StatusCode < 600 {
			return nil, apiErr(resp.StatusCode, generic.Error.Code, generic.Error.Message)
		}
	}
	return nil, apiErr(503, "internal_error", "Не удалось проверить сессию")
}

func (a *Authenticator) Revalidate(ctx context.Context, ident *AuthIdentity) *APIError {
	if ident == nil {
		return apiErr(401, "unauthorized", "Нет авторизации")
	}
	if ident.Kind == "session" {
		_, err := a.authSession(ctx, ident.SessionID)
		return err
	}
	return a.store.RevalidateIdentity(ctx, ident)
}

func authCloseCode(err *APIError) int {
	if err == nil {
		return 0
	}
	if err.Code == "forbidden" || err.Status == http.StatusForbidden {
		return 4403
	}
	if err.Status == http.StatusServiceUnavailable || err.Status >= 500 {
		return 1011
	}
	return 4401
}

func authErrorBody(err *APIError) map[string]any {
	status := err.Status
	if status == 0 {
		status = 401
	}
	code := err.Code
	if code == "" {
		if status == 403 {
			code = "forbidden"
		} else {
			code = "unauthorized"
		}
	}
	message := err.Message
	if message == "" {
		message = fmt.Sprintf("Ошибка авторизации (%d)", status)
	}
	details := err.Details
	if details == nil {
		details = map[string]any{}
	}
	return map[string]any{
		"error": map[string]any{
			"code":    code,
			"message": message,
			"details": details,
		},
	}
}

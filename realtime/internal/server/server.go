package server

import (
	"context"
	"encoding/json"
	"log"
	"net/http"
	"strings"
	"time"

	"github.com/google/uuid"
	"github.com/gorilla/websocket"
)

// Service объединяет HTTP-обработчик /ws/v1/ и общий Hub.
type Service struct {
	cfg    Config
	store  *Store
	auth   *Authenticator
	hub    *Hub
	logger *log.Logger
}

func NewService(cfg Config, store *Store, logger *log.Logger) *Service {
	auth := NewAuthenticator(store, cfg)
	hub := NewHub(cfg, store, auth, logger)
	return &Service{
		cfg:    cfg,
		store:  store,
		auth:   auth,
		hub:    hub,
		logger: logger,
	}
}

func (s *Service) Hub() *Hub { return s.hub }

func (s *Service) Handler() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("/ws/v1/", s.handleWS)
	mux.HandleFunc("/ws/v1", s.handleWS)
	mux.HandleFunc("/healthz", s.handleHealth)
	rest := newRestHandler(s.cfg, s.store, s.hub, s.logger)
	mux.HandleFunc("/api/v1/", rest.ServeHTTP)
	mux.HandleFunc("/api/v1", rest.ServeHTTP)
	mux.HandleFunc("/openapi/v1/", rest.ServeHTTP)
	mux.HandleFunc("/openapi/v1", rest.ServeHTTP)
	mux.HandleFunc("/", s.handleNotFound)
	return mux
}

func writeJSON(w http.ResponseWriter, status int, body any, extraHeaders map[string]string) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	w.Header().Set("X-Content-Type-Options", "nosniff")
	for key, value := range extraHeaders {
		w.Header().Set(key, value)
	}
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(body)
}

func writeAPIError(w http.ResponseWriter, status int, code, message string) {
	if status <= 0 {
		status = http.StatusUnauthorized
	}
	if code == "" {
		if status == http.StatusForbidden {
			code = "forbidden"
		} else {
			code = "unauthorized"
		}
	}
	if message == "" {
		message = http.StatusText(status)
	}
	headers := map[string]string{}
	if status == http.StatusUnauthorized {
		headers["WWW-Authenticate"] = "Bearer"
	}
	writeJSON(w, status, map[string]any{
		"error": map[string]any{
			"code":    code,
			"message": message,
			"details": map[string]any{},
		},
	}, headers)
}

func (s *Service) writeAuthError(w http.ResponseWriter, err *APIError) {
	status := err.Status
	if status == 0 {
		status = http.StatusUnauthorized
	}
	if status >= 500 {
		// Внутренняя ошибка проверки токена/сессии: контракт допускает
		// 401/403 для отказа в авторизации, 503 — если зависимость недоступна.
		status = http.StatusServiceUnavailable
	}
	headers := map[string]string{}
	if status == http.StatusUnauthorized {
		headers["WWW-Authenticate"] = "Bearer"
	}
	writeJSON(w, status, authErrorBody(err), headers)
}

func (s *Service) handleNotFound(w http.ResponseWriter, r *http.Request) {
	writeAPIError(w, http.StatusNotFound, "not_found", "Ресурс не найден")
}

func (s *Service) handleHealth(w http.ResponseWriter, r *http.Request) {
	ctx, cancel := context.WithTimeout(r.Context(), 2*time.Second)
	defer cancel()
	if err := s.store.Ping(ctx); err != nil {
		writeJSON(w, http.StatusServiceUnavailable, map[string]any{
			"status": "error",
			"error":  "database_unavailable",
		}, nil)
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"status": "ok"}, nil)
}

func (s *Service) handleWS(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodGet {
		writeAPIError(w, http.StatusMethodNotAllowed, "method_not_allowed", "Метод не поддерживается")
		return
	}
	creds := extractCredentials(r)
	ctx, cancel := context.WithTimeout(r.Context(), 5*time.Second)
	ident, authErr := s.auth.Authenticate(ctx, creds)
	cancel()
	if authErr != nil {
		s.writeAuthError(w, authErr)
		return
	}

	if !checkOrigin(r, creds, s.cfg.AllowedOrigins) {
		writeAPIError(w, http.StatusForbidden, "forbidden", "Источник запроса не разрешён")
		return
	}
	if !websocket.IsWebSocketUpgrade(r) {
		writeAPIError(w, http.StatusUpgradeRequired, "upgrade_required",
			"Требуется WebSocket-апгрейд")
		return
	}

	upgrader := websocket.Upgrader{
		HandshakeTimeout: 10 * time.Second,
		ReadBufferSize:   4096,
		WriteBufferSize:  4096,
		CheckOrigin:      func(*http.Request) bool { return true }, // проверен выше
	}
	if creds.Subprotocol != "" {
		upgrader.Subprotocols = []string{wsSubprotocolV1}
	}
	ws, err := upgrader.Upgrade(w, r, nil)
	if err != nil {
		// Upgrade уже мог записать HTTP-ответ.
		s.logger.Printf("ws upgrade failed: %v", err)
		return
	}

	connID := uuid.NewString()
	conn := newConn(connID, ws, s.hub, ident, s.logger)
	s.logger.Printf("ws connected user=%d bot=%v kind=%s id=%s",
		ident.UserID, ident.IsBot, ident.Kind, connID)
	conn.start()
	s.logger.Printf("ws disconnected user=%d id=%s", ident.UserID, connID)
}

func (s *Service) Run(ctx context.Context) error {
	go s.hub.RunRedisSubscriber(ctx)
	httpServer := &http.Server{
		Addr:              s.cfg.Addr,
		Handler:           s.Handler(),
		ReadHeaderTimeout: 10 * time.Second,
	}
	errCh := make(chan error, 1)
	go func() {
		err := httpServer.ListenAndServe()
		if err != nil && !strings.Contains(err.Error(), "Server closed") {
			errCh <- err
		}
		close(errCh)
	}()
	select {
	case <-ctx.Done():
		s.hub.CloseAll(1001, "server_shutdown")
		shutdownCtx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		_ = httpServer.Shutdown(shutdownCtx)
		cancel()
		s.hub.Close()
		return nil
	case err, ok := <-errCh:
		if ok && err != nil {
			return err
		}
		return nil
	}
}

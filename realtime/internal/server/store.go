package server

import (
	"context"
	"crypto/sha256"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"net/url"
	"strconv"
	"strings"
	"time"

	gomysql "github.com/go-sql-driver/mysql"
	"github.com/google/uuid"
	_ "modernc.org/sqlite"
)

// APIError — ошибка в формате контракта (используется и для HTTP/WS).
type APIError struct {
	Status  int
	Code    string
	Message string
	Details map[string]any
	Headers map[string][]string
}

func (e *APIError) Error() string {
	return fmt.Sprintf("%s: %s", e.Code, e.Message)
}

func apiErr(status int, code, message string) *APIError {
	return &APIError{Status: status, Code: code, Message: message}
}

// AuthIdentity — проверенный владелец WebSocket-соединения.
type AuthIdentity struct {
	UserID      int64
	IsBot       bool
	Username    string
	DisplayName string
	Kind        string // device | bot | session
	TokenHash   string
	SessionID   string
	DeviceID    string
	Scopes      []string
}

type Store struct {
	db     *sql.DB
	driver string
}

func OpenStore(databaseURL string) (*Store, error) {
	driver, dsn, err := buildDSN(databaseURL)
	if err != nil {
		return nil, err
	}
	db, err := sql.Open(driver, dsn)
	if err != nil {
		return nil, fmt.Errorf("открытие БД: %w", err)
	}
	db.SetMaxOpenConns(8)
	db.SetMaxIdleConns(4)
	db.SetConnMaxLifetime(5 * time.Minute)
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	if err := db.PingContext(ctx); err != nil {
		db.Close()
		return nil, fmt.Errorf("подключение к БД: %w", err)
	}
	store := &Store{db: db, driver: driver}
	if driver == "sqlite" {
		_, _ = db.ExecContext(ctx, "PRAGMA busy_timeout = 5000")
	}
	return store, nil
}

func (s *Store) Ping(ctx context.Context) error {
	if s == nil || s.db == nil {
		return fmt.Errorf("БД не инициализирована")
	}
	return s.db.PingContext(ctx)
}

func (s *Store) Close() error {
	if s == nil || s.db == nil {
		return nil
	}
	return s.db.Close()
}

func buildDSN(raw string) (string, string, error) {
	raw = strings.TrimSpace(raw)
	switch {
	case strings.HasPrefix(raw, "sqlite:///"):
		path := strings.TrimPrefix(raw, "sqlite:///")
		if queryIdx := strings.Index(path, "?"); queryIdx >= 0 {
			path = path[:queryIdx]
		}
		if path == "" {
			return "", "", errors.New("пустой путь SQLite в DATABASE_URL")
		}
		if path == ":memory:" {
			return "sqlite", ":memory:", nil
		}
		dsn := "file:" + filepathSlash(path) +
			"?_pragma=busy_timeout(5000)&_pragma=foreign_keys(1)"
		return "sqlite", dsn, nil
	case strings.HasPrefix(raw, "sqlite:"):
		return "", "", fmt.Errorf("неподдерживаемый SQLite URL: %s", raw)
	case strings.HasPrefix(raw, "mysql://"), strings.HasPrefix(raw, "mysql+pymysql://"):
		normalized := strings.Replace(raw, "mysql+pymysql://", "mysql://", 1)
		parsed, err := url.Parse(normalized)
		if err != nil {
			return "", "", fmt.Errorf("разбор DATABASE_URL: %w", err)
		}
		password, _ := parsed.User.Password()
		host := parsed.Host
		if !strings.Contains(host, ":") {
			host += ":3306"
		}
		cfg := gomysql.NewConfig()
		cfg.User = parsed.User.Username()
		cfg.Passwd = password
		cfg.Net = "tcp"
		cfg.Addr = host
		cfg.DBName = strings.TrimPrefix(parsed.Path, "/")
		cfg.Params = map[string]string{"charset": "utf8mb4"}
		cfg.Loc = time.UTC
		cfg.ParseTime = false
		cfg.Timeout = 5 * time.Second
		cfg.ReadTimeout = 10 * time.Second
		cfg.WriteTimeout = 10 * time.Second
		return "mysql", cfg.FormatDSN(), nil
	default:
		return "", "", fmt.Errorf(
			"неподдерживаемая БД в DATABASE_URL (поддерживаются sqlite:/// и mysql://)")
	}
}

func filepathSlash(path string) string {
	path = strings.ReplaceAll(path, "\\", "/")
	if len(path) >= 2 && path[1] == ':' {
		// Windows-диск: SQLite понимает file:///C:/...
		return "/" + path
	}
	return path
}

func hashToken(raw string) string {
	sum := sha256.Sum256([]byte(raw))
	return hex.EncodeToString(sum[:])
}

func parseDBTime(raw string) (time.Time, bool) {
	raw = strings.TrimSpace(raw)
	if raw == "" {
		return time.Time{}, false
	}
	layouts := []string{
		time.RFC3339Nano,
		"2006-01-02 15:04:05.999999999-07:00",
		"2006-01-02 15:04:05.999999999Z07:00",
		"2006-01-02 15:04:05.999999999",
		"2006-01-02T15:04:05.999999999-07:00",
		"2006-01-02T15:04:05.999999999Z07:00",
		"2006-01-02T15:04:05.999999999",
		"2006-01-02 15:04:05",
		"2006-01-02T15:04:05",
	}
	for _, layout := range layouts {
		if parsed, err := time.Parse(layout, raw); err == nil {
			return parsed.UTC(), true
		}
	}
	return time.Time{}, false
}

func (s *Store) AuthenticateToken(ctx context.Context, raw string) (*AuthIdentity, *APIError) {
	if raw == "" {
		return nil, apiErr(401, "invalid_token", "Токен не передан")
	}
	switch {
	case strings.HasPrefix(raw, "ctd_"):
		hash := hashToken(raw)
		return s.authDeviceByHash(ctx, hash)
	case strings.HasPrefix(raw, "ct_"):
		hash := hashToken(raw)
		return s.authBotByHash(ctx, hash)
	default:
		return nil, apiErr(401, "invalid_token", "Неизвестный формат токена")
	}
}

func (s *Store) RevalidateIdentity(ctx context.Context, ident *AuthIdentity) *APIError {
	if ident == nil {
		return apiErr(401, "unauthorized", "Нет авторизации")
	}
	if ident.Kind == "session" {
		return nil
	}
	if ident.TokenHash == "" {
		return apiErr(401, "invalid_token", "Токен недействителен")
	}
	var updated *AuthIdentity
	var err *APIError
	if ident.Kind == "bot" {
		updated, err = s.authBotByHash(ctx, ident.TokenHash)
	} else {
		updated, err = s.authDeviceByHash(ctx, ident.TokenHash)
	}
	if err != nil {
		return err
	}
	// Обновляем отображаемое имя (мог поменяться ник), сохраняя связь.
	ident.DisplayName = updated.DisplayName
	ident.Username = updated.Username
	ident.IsBot = updated.IsBot
	return nil
}

func (s *Store) authDeviceByHash(ctx context.Context, hash string) (*AuthIdentity, *APIError) {
	var (
		revokedAt  sql.NullString
		expiresAt  sql.NullString
		scopesRaw  sql.NullString
		bannedAt   sql.NullString
		userID     int64
		isActive   int64
		isBot      int64
		username   string
		nick       sql.NullString
	)
	err := s.db.QueryRowContext(ctx, `
		SELECT dt.revoked_at, dt.expires_at, dt.scopes,
		       u.id, u.is_active, u.banned_at, u.is_bot, u.username, u.nick
		FROM device_tokens dt
		JOIN users u ON u.id = dt.user_id
		WHERE dt.token_hash = ?
	`, hash).Scan(
		&revokedAt, &expiresAt, &scopesRaw,
		&userID, &isActive, &bannedAt, &isBot, &username, &nick,
	)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, apiErr(401, "invalid_token", "Токен недействителен")
	}
	if err != nil {
		return nil, apiErr(500, "internal_error", "Ошибка проверки токена")
	}
	if revokedAt.Valid && strings.TrimSpace(revokedAt.String) != "" {
		return nil, apiErr(401, "token_revoked", "Токен отозван")
	}
	if expiresAt.Valid && strings.TrimSpace(expiresAt.String) != "" {
		if parsed, ok := parseDBTime(expiresAt.String); !ok || !parsed.After(time.Now().UTC()) {
			return nil, apiErr(401, "token_expired", "Срок действия токена истёк")
		}
	}
	if isActive == 0 || (bannedAt.Valid && strings.TrimSpace(bannedAt.String) != "") {
		return nil, apiErr(403, "forbidden", "Аккаунт отключён или заблокирован")
	}
	if isBot != 0 {
		return nil, apiErr(401, "invalid_token", "Токен не принадлежит устройству")
	}
	display := username
	if nick.Valid && nick.String != "" {
		display = nick.String
	}
	scopes := []string{}
	if scopesRaw.Valid && scopesRaw.String != "" {
		_ = json.Unmarshal([]byte(scopesRaw.String), &scopes)
	}
	return &AuthIdentity{
		UserID:      userID,
		IsBot:       false,
		Username:    username,
		DisplayName: display,
		Kind:        "device",
		TokenHash:   hash,
		Scopes:      scopes,
	}, nil
}

func (s *Store) authBotByHash(ctx context.Context, hash string) (*AuthIdentity, *APIError) {
	var (
		userID   int64
		isActive int64
		isBot    int64
		bannedAt sql.NullString
		username string
		nick     sql.NullString
	)
	err := s.db.QueryRowContext(ctx, `
		SELECT id, is_active, banned_at, is_bot, username, nick
		FROM users WHERE api_key_hash = ?
	`, hash).Scan(&userID, &isActive, &bannedAt, &isBot, &username, &nick)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, apiErr(401, "invalid_token", "Ключ бота недействителен")
	}
	if err != nil {
		return nil, apiErr(500, "internal_error", "Ошибка проверки ключа бота")
	}
	if isBot == 0 {
		return nil, apiErr(401, "invalid_token", "Ключ не принадлежит боту")
	}
	if isActive == 0 || (bannedAt.Valid && strings.TrimSpace(bannedAt.String) != "") {
		return nil, apiErr(403, "forbidden", "Аккаунт бота отключён или заблокирован")
	}
	display := username
	if nick.Valid && nick.String != "" {
		display = nick.String
	}
	return &AuthIdentity{
		UserID:      userID,
		IsBot:       true,
		Username:    username,
		DisplayName: display,
		Kind:        "bot",
		TokenHash:   hash,
		Scopes:      []string{"openapi"},
	}, nil
}

// Conversation — разобранный ключ чата.
type Conversation struct {
	Kind         string // direct | group | channel
	PeerID       int64
	UUID         string // канонический UUID с дефисами
	UUIDHex      string // как хранит Django в SQLite/MySQL (без дефисов)
	CanonicalKey string
}

func parseConversationKey(raw string) (Conversation, *APIError) {
	if raw == "" || !strings.Contains(raw, ":") {
		return Conversation{}, apiErr(400, "invalid_conversation_key",
			"conversation_key должен иметь вид direct:<id>, group:<uuid> или channel:<uuid>")
	}
	kind, value, _ := strings.Cut(raw, ":")
	kind = strings.ToLower(strings.TrimSpace(kind))
	value = strings.TrimSpace(value)
	switch kind {
	case "direct":
		peerID, err := strconv.ParseInt(value, 10, 64)
		if err != nil || peerID <= 0 {
			return Conversation{}, apiErr(400, "invalid_conversation_key",
				"Некорректный идентификатор собеседника")
		}
		return Conversation{
			Kind:         "direct",
			PeerID:       peerID,
			CanonicalKey: fmt.Sprintf("direct:%d", peerID),
		}, nil
	case "group", "channel":
		parsed, err := uuid.Parse(value)
		if err != nil {
			return Conversation{}, apiErr(400, "invalid_conversation_key",
				fmt.Sprintf("Некорректный идентификатор %s", kind))
		}
		canonical := parsed.String()
		return Conversation{
			Kind:         kind,
			UUID:         canonical,
			UUIDHex:      strings.ReplaceAll(canonical, "-", ""),
			CanonicalKey: kind + ":" + canonical,
		}, nil
	default:
		return Conversation{}, apiErr(400, "invalid_conversation_key",
			"Неизвестный тип чата")
	}
}

func (s *Store) directPeerVisible(ctx context.Context, actorID, peerID int64) (bool, error) {
	var (
		isActive int64
		bannedAt sql.NullString
	)
	err := s.db.QueryRowContext(ctx, `
		SELECT is_active, banned_at FROM users WHERE id = ?
	`, peerID).Scan(&isActive, &bannedAt)
	if errors.Is(err, sql.ErrNoRows) {
		return false, nil
	}
	if err != nil {
		return false, err
	}
	if isActive != 0 && !(bannedAt.Valid && strings.TrimSpace(bannedAt.String) != "") {
		return true, nil
	}
	// Скрытый (выключенный/забаненный) пользователь виден, только если
	// уже есть личные сообщения — история не должна пропадать.
	var one int
	err = s.db.QueryRowContext(ctx, `
		SELECT 1 FROM messages
		WHERE (sender_id = ? AND receiver_id = ?)
		   OR (sender_id = ? AND receiver_id = ?)
		LIMIT 1
	`, actorID, peerID, peerID, actorID).Scan(&one)
	if errors.Is(err, sql.ErrNoRows) {
		return false, nil
	}
	if err != nil {
		return false, err
	}
	return true, nil
}

// CheckConversationAccess проверяет доступ пользователя к чату так же,
// как HTTP API: личный — видимый собеседник, группа — участник, канал —
// участник или любой пользователь для публичного канала.
func (s *Store) CheckConversationAccess(ctx context.Context, userID int64, rawKey string) (Conversation, string, *APIError) {
	conv, parseErr := parseConversationKey(rawKey)
	if parseErr != nil {
		return Conversation{}, "", parseErr
	}
	switch conv.Kind {
	case "direct":
		visible, err := s.directPeerVisible(ctx, userID, conv.PeerID)
		if err != nil {
			return conv, "", apiErr(500, "internal_error", "Ошибка проверки доступа")
		}
		if !visible {
			return conv, "", apiErr(404, "not_found", "Собеседник не найден")
		}
		return conv, "", nil
	case "group":
		var role string
		err := s.db.QueryRowContext(ctx, `
			SELECT role FROM group_members WHERE group_id = ? AND user_id = ?
		`, conv.UUIDHex, userID).Scan(&role)
		if err == nil {
			return conv, role, nil
		}
		if !errors.Is(err, sql.ErrNoRows) {
			return conv, "", apiErr(500, "internal_error", "Ошибка проверки доступа")
		}
		var one int
		existsErr := s.db.QueryRowContext(ctx,
			`SELECT 1 FROM groups WHERE id = ?`, conv.UUIDHex).Scan(&one)
		if errors.Is(existsErr, sql.ErrNoRows) {
			return conv, "", apiErr(404, "not_found", "Группа не найдена")
		}
		if existsErr != nil {
			return conv, "", apiErr(500, "internal_error", "Ошибка проверки доступа")
		}
		return conv, "", apiErr(403, "forbidden", "Вы не участник этой группы")
	case "channel":
		var isPrivate int64
		err := s.db.QueryRowContext(ctx, `
			SELECT is_private FROM channels WHERE id = ?
		`, conv.UUIDHex).Scan(&isPrivate)
		if errors.Is(err, sql.ErrNoRows) {
			return conv, "", apiErr(404, "not_found", "Канал не найден")
		}
		if err != nil {
			return conv, "", apiErr(500, "internal_error", "Ошибка проверки доступа")
		}
		var role string
		err = s.db.QueryRowContext(ctx, `
			SELECT role FROM channel_members WHERE channel_id = ? AND user_id = ?
		`, conv.UUIDHex, userID).Scan(&role)
		if err == nil {
			return conv, role, nil
		}
		if !errors.Is(err, sql.ErrNoRows) {
			return conv, "", apiErr(500, "internal_error", "Ошибка проверки доступа")
		}
		if isPrivate != 0 {
			return conv, "", apiErr(403, "forbidden", "Канал приватный")
		}
		return conv, "", nil
	default:
		return conv, "", apiErr(400, "invalid_conversation_key", "Неизвестный тип чата")
	}
}

// ConversationRecipients возвращает получателей события (например,
// typing) без отправителя: для direct — собеседника, для group/channel —
// активных участников.
func (s *Store) ConversationRecipients(ctx context.Context, conv Conversation, actorID int64) ([]int64, error) {
	switch conv.Kind {
	case "direct":
		var one int
		err := s.db.QueryRowContext(ctx, `
			SELECT 1 FROM users
			WHERE id = ? AND is_active = 1 AND banned_at IS NULL
		`, conv.PeerID).Scan(&one)
		if errors.Is(err, sql.ErrNoRows) {
			return nil, nil
		}
		if err != nil {
			return nil, err
		}
		return []int64{conv.PeerID}, nil
	case "group":
		rows, err := s.db.QueryContext(ctx, `
			SELECT gm.user_id
			FROM group_members gm
			JOIN users u ON u.id = gm.user_id
			WHERE gm.group_id = ? AND gm.user_id <> ?
			  AND u.is_active = 1 AND u.banned_at IS NULL
		`, conv.UUIDHex, actorID)
		if err != nil {
			return nil, err
		}
		defer rows.Close()
		return scanIDs(rows)
	case "channel":
		rows, err := s.db.QueryContext(ctx, `
			SELECT cm.user_id
			FROM channel_members cm
			JOIN users u ON u.id = cm.user_id
			WHERE cm.channel_id = ? AND cm.user_id <> ?
			  AND u.is_active = 1 AND u.banned_at IS NULL
		`, conv.UUIDHex, actorID)
		if err != nil {
			return nil, err
		}
		defer rows.Close()
		return scanIDs(rows)
	default:
		return nil, nil
	}
}

func scanIDs(rows *sql.Rows) ([]int64, error) {
	var ids []int64
	for rows.Next() {
		var id int64
		if err := rows.Scan(&id); err != nil {
			return nil, err
		}
		ids = append(ids, id)
	}
	return ids, rows.Err()
}

// MarkConversationRead обновляет Notification/Message как Django
// mark_conversation_read (is_read=1, unread_slot=NULL).
func (s *Store) MarkConversationRead(ctx context.Context, userID int64, conv Conversation) error {
	tx, err := s.db.BeginTx(ctx, nil)
	if err != nil {
		return err
	}
	defer func() { _ = tx.Rollback() }()
	if _, err := tx.ExecContext(ctx, `
		UPDATE notifications
		SET is_read = 1, unread_slot = NULL
		WHERE user_id = ? AND conversation_key = ? AND is_read = 0
	`, userID, conv.CanonicalKey); err != nil {
		return err
	}
	if conv.Kind == "direct" {
		if _, err := tx.ExecContext(ctx, `
			UPDATE messages
			SET is_read = 1
			WHERE sender_id = ? AND receiver_id = ?
			  AND is_read = 0 AND is_deleted = 0
		`, conv.PeerID, userID); err != nil {
			return err
		}
	}
	return tx.Commit()
}

// LatestMessageCursorFor возвращает курсор последнего сообщения чата в
// формате Django (ISO-8601|uuid) или пустую строку, если сообщений нет.
// Для direct-чата нужны обе стороны переписки, поэтому явно принимает
// userID.
func (s *Store) LatestMessageCursorFor(ctx context.Context, userID int64, conv Conversation) (string, error) {
	var createdAt, idHex string
	var err error
	switch conv.Kind {
	case "direct":
		err = s.db.QueryRowContext(ctx, `
			SELECT created_at, id FROM messages
			WHERE group_id IS NULL AND channel_id IS NULL
			  AND ((sender_id = ? AND receiver_id = ?)
			    OR (sender_id = ? AND receiver_id = ?))
			ORDER BY created_at DESC, id DESC
			LIMIT 1
		`, userID, conv.PeerID, conv.PeerID, userID).Scan(&createdAt, &idHex)
	case "group":
		err = s.db.QueryRowContext(ctx, `
			SELECT created_at, id FROM messages
			WHERE group_id = ?
			ORDER BY created_at DESC, id DESC
			LIMIT 1
		`, conv.UUIDHex).Scan(&createdAt, &idHex)
	case "channel":
		err = s.db.QueryRowContext(ctx, `
			SELECT created_at, id FROM messages
			WHERE channel_id = ?
			ORDER BY created_at DESC, id DESC
			LIMIT 1
		`, conv.UUIDHex).Scan(&createdAt, &idHex)
	default:
		return "", nil
	}
	if errors.Is(err, sql.ErrNoRows) {
		return "", nil
	}
	if err != nil {
		return "", err
	}
	return formatCursorFromDB(createdAt, idHex)
}

func formatCursorFromDB(rawTime, idHex string) (string, error) {
	ts, ok := parseDBTime(rawTime)
	if !ok {
		return "", fmt.Errorf("не удалось разобрать created_at: %q", rawTime)
	}
	canonical := canonicalUUIDFromHex(idHex)
	fraction := ""
	if ts.Nanosecond() != 0 {
		fraction = ts.Format(".000000")
	}
	return ts.UTC().Format("2006-01-02T15:04:05") + fraction + "+00:00|" + canonical, nil
}

func canonicalUUIDFromHex(raw string) string {
	cleaned := strings.ReplaceAll(strings.TrimSpace(raw), "-", "")
	if parsed, err := uuid.Parse(cleaned); err == nil {
		return parsed.String()
	}
	return strings.ToLower(strings.TrimSpace(raw))
}

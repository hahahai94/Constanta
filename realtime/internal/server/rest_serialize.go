package server

import (
	"database/sql"
	"encoding/json"
	"errors"
	"path"
	"strconv"
	"strings"
	"time"
)

type dbQueryer interface {
	QueryRow(query string, args ...any) *sql.Row
	Query(query string, args ...any) (*sql.Rows, error)
	Exec(query string, args ...any) (sql.Result, error)
}

type dbUser struct {
	ID           int64
	Username     string
	Nick         string
	Avatar       string
	Bio          string
	LastSeen     sql.NullString
	DateJoined   string
	IsBot        int64
	BotOwnerID   sql.NullInt64
	IsActive     int64
	BannedAt     sql.NullString
	APIKeyHash   sql.NullString
	APIKeyPrefix string
	IsSuperuser  int64
	IsStaff      int64
	Email        string
	FirstName    string
	LastName     string
	LastLogin    sql.NullString
	BanReason    string
	BannedByID   sql.NullInt64
	Password     string
}

const userColumns = `u.id, u.username, u.nick, u.avatar, u.bio, u.last_seen,
	u.date_joined, u.is_bot, u.bot_owner_id, u.is_active, u.banned_at,
	u.api_key_hash, u.api_key_prefix`

func scanUser(scanner interface{ Scan(...any) error }) (*dbUser, error) {
	var u dbUser
	var nick, avatar, bio, lastSeen, bannedAt, apiHash sql.NullString
	var owner sql.NullInt64
	var apiPrefix sql.NullString
	err := scanner.Scan(
		&u.ID, &u.Username, &nick, &avatar, &bio, &lastSeen,
		&u.DateJoined, &u.IsBot, &owner, &u.IsActive, &bannedAt,
		&apiHash, &apiPrefix,
	)
	if err != nil {
		return nil, err
	}
	u.Nick = nick.String
	u.Avatar = avatar.String
	u.Bio = bio.String
	u.LastSeen = lastSeen
	u.BotOwnerID = owner
	u.BannedAt = bannedAt
	u.APIKeyHash = apiHash
	u.APIKeyPrefix = apiPrefix.String
	return &u, nil
}

func loadUserByID(q dbQueryer, id int64) (*dbUser, error) {
	row := q.QueryRow(`SELECT `+userColumns+` FROM users u WHERE u.id = ?`, id)
	user, err := scanUser(row)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	return user, nil
}

func loadUsersByIDs(q dbQueryer, ids map[int64]struct{}) (map[int64]*dbUser, error) {
	out := map[int64]*dbUser{}
	if len(ids) == 0 {
		return out, nil
	}
	args := make([]any, 0, len(ids))
	placeholders := make([]string, 0, len(ids))
	for id := range ids {
		placeholders = append(placeholders, "?")
		args = append(args, id)
	}
	rows, err := q.Query(`SELECT `+userColumns+` FROM users u WHERE u.id IN (`+strings.Join(placeholders, ",")+`)`, args...)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	for rows.Next() {
		user, err := scanUser(rows)
		if err != nil {
			return nil, err
		}
		out[user.ID] = user
	}
	return out, rows.Err()
}

func (u *dbUser) displayName() string {
	if strings.TrimSpace(u.Nick) != "" {
		return u.Nick
	}
	return u.Username
}

func avatarURL(raw string, kind string) string {
	if strings.TrimSpace(raw) != "" {
		return "/media/" + strings.TrimLeft(raw, "/")
	}
	switch kind {
	case "group":
		return "/static/default_group_avatar.png"
	case "channel":
		return "/static/default_channel_avatar.png"
	default:
		return "/static/default_avatar.png"
	}
}

func dbTimeISO(raw sql.NullString) any {
	if !raw.Valid || strings.TrimSpace(raw.String) == "" {
		return nil
	}
	ts, ok := parseDBTime(raw.String)
	if !ok {
		return nil
	}
	return isoUTC(ts)
}

func dbTimeISOString(raw string) string {
	if strings.TrimSpace(raw) == "" {
		return ""
	}
	ts, ok := parseDBTime(raw)
	if !ok {
		return ""
	}
	return isoUTC(ts)
}

func isUserOnline(lastSeen sql.NullString, now time.Time) bool {
	if !lastSeen.Valid || strings.TrimSpace(lastSeen.String) == "" {
		return false
	}
	ts, ok := parseDBTime(lastSeen.String)
	if !ok {
		return false
	}
	return now.Sub(ts) < 3*time.Minute
}

func serializeUser(u *dbUser, now time.Time) map[string]any {
	if u == nil {
		return nil
	}
	var owner any
	if u.BotOwnerID.Valid {
		owner = u.BotOwnerID.Int64
	}
	var lastSeen any
	if u.LastSeen.Valid && strings.TrimSpace(u.LastSeen.String) != "" {
		if ts, ok := parseDBTime(u.LastSeen.String); ok {
			lastSeen = isoUTC(ts)
		}
	}
	created := ""
	if ts, ok := parseDBTime(u.DateJoined); ok {
		created = isoUTC(ts)
	}
	return map[string]any{
		"id":           u.ID,
		"username":     u.Username,
		"display_name": u.displayName(),
		"nick":         u.Nick,
		"avatar_url":   avatarURL(u.Avatar, "user"),
		"bio":          u.Bio,
		"is_bot":       u.IsBot != 0,
		"bot_owner_id": owner,
		"is_online":    isUserOnline(u.LastSeen, now),
		"last_seen":    lastSeen,
		"created_at":   created,
	}
}

func serializeUserBrief(u *dbUser) map[string]any {
	if u == nil {
		return nil
	}
	return map[string]any{
		"id":           u.ID,
		"username":     u.Username,
		"display_name": u.displayName(),
		"avatar_url":   avatarURL(u.Avatar, "user"),
	}
}

func serializeBot(u *dbUser) map[string]any {
	if u == nil {
		return nil
	}
	var owner any
	if u.BotOwnerID.Valid {
		owner = u.BotOwnerID.Int64
	}
	created := ""
	if ts, ok := parseDBTime(u.DateJoined); ok {
		created = isoUTC(ts)
	}
	hasKey := u.APIKeyHash.Valid && strings.TrimSpace(u.APIKeyHash.String) != ""
	return map[string]any{
		"id":             u.ID,
		"username":       u.Username,
		"display_name":   u.displayName(),
		"nick":           u.Nick,
		"avatar_url":     avatarURL(u.Avatar, "user"),
		"is_bot":         true,
		"is_active":      u.IsActive != 0,
		"bot_owner_id":   owner,
		"api_key_prefix": u.APIKeyPrefix,
		"has_api_key":    hasKey,
		"created_at":     created,
	}
}

type dbMessage struct {
	ID             string
	SenderID       int64
	ReceiverID     sql.NullInt64
	GroupID        sql.NullString
	ChannelID      sql.NullString
	Content        string
	Mentions       string
	AttachmentType string
	Attachment     sql.NullString
	AttachmentHash string
	AttachmentOrig string
	AttachmentSize int64
	ReplyToID      sql.NullString
	IsRead         int64
	IsDeleted      int64
	CreatedAt      string
	UpdatedAt      string
	CanDelete      bool
	Sender         *dbUser
	Receiver       *dbUser
	Reply          *dbMessage
	// Extra context used for notification payloads.
	GroupName   string
	ChannelName string
}

const messageColumns = `m.id, m.sender_id, m.receiver_id, m.group_id, m.channel_id,
	m.content, m.mentions, m.attachment_type, m.attachment, m.attachment_hash,
	m.attachment_original_name, m.attachment_size, m.reply_to_id, m.is_read,
	m.is_deleted, m.created_at, m.updated_at`

func scanMessage(scanner interface{ Scan(...any) error }) (*dbMessage, error) {
	var m dbMessage
	var receiver sql.NullInt64
	var groupID, channelID, attachment, replyTo sql.NullString
	err := scanner.Scan(
		&m.ID, &m.SenderID, &receiver, &groupID, &channelID,
		&m.Content, &m.Mentions, &m.AttachmentType, &attachment, &m.AttachmentHash,
		&m.AttachmentOrig, &m.AttachmentSize, &replyTo, &m.IsRead,
		&m.IsDeleted, &m.CreatedAt, &m.UpdatedAt,
	)
	if err != nil {
		return nil, err
	}
	m.ReceiverID = receiver
	m.GroupID = groupID
	m.ChannelID = channelID
	m.Attachment = attachment
	m.ReplyToID = replyTo
	return &m, nil
}

type restLoader struct {
	q       dbQueryer
	users   map[int64]*dbUser
	replies map[string]*dbMessage
}

func newRestLoader(q dbQueryer) *restLoader {
	return &restLoader{q: q, users: map[int64]*dbUser{}, replies: map[string]*dbMessage{}}
}

func (l *restLoader) user(id int64) (*dbUser, error) {
	if user, ok := l.users[id]; ok {
		return user, nil
	}
	user, err := loadUserByID(l.q, id)
	if err != nil {
		return nil, err
	}
	l.users[id] = user
	return user, nil
}

func (l *restLoader) reply(id string) (*dbMessage, error) {
	hex := strings.ReplaceAll(id, "-", "")
	if reply, ok := l.replies[hex]; ok {
		return reply, nil
	}
	row := l.q.QueryRow(`SELECT `+messageColumns+` FROM messages m WHERE m.id = ? LIMIT 1`, hex)
	msg, err := scanMessage(row)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	sender, err := l.user(msg.SenderID)
	if err != nil {
		return nil, err
	}
	msg.Sender = sender
	l.replies[hex] = msg
	return msg, nil
}

func (l *restLoader) hydrate(msg *dbMessage) error {
	if msg == nil {
		return nil
	}
	sender, err := l.user(msg.SenderID)
	if err != nil {
		return err
	}
	msg.Sender = sender
	if msg.ReceiverID.Valid {
		receiver, err := l.user(msg.ReceiverID.Int64)
		if err != nil {
			return err
		}
		msg.Receiver = receiver
	}
	if msg.ReplyToID.Valid && strings.TrimSpace(msg.ReplyToID.String) != "" {
		reply, err := l.reply(msg.ReplyToID.String)
		if err != nil {
			return err
		}
		msg.Reply = reply
	}
	return nil
}

func messageKind(m *dbMessage) string {
	if m.GroupID.Valid && strings.TrimSpace(m.GroupID.String) != "" {
		return "group"
	}
	if m.ChannelID.Valid && strings.TrimSpace(m.ChannelID.String) != "" {
		return "channel"
	}
	return "direct"
}

func canonicalMessageID(m *dbMessage) string {
	return canonicalUUIDFromHex(m.ID)
}

func parseMentionIDs(raw string) []int64 {
	raw = strings.TrimSpace(raw)
	if raw == "" {
		return []int64{}
	}
	var values []any
	if err := json.Unmarshal([]byte(raw), &values); err != nil {
		return []int64{}
	}
	result := make([]int64, 0, len(values))
	for _, value := range values {
		var number int64
		switch v := value.(type) {
		case float64:
			number = int64(v)
		case string:
			parsed, err := strconv.ParseInt(strings.TrimSpace(v), 10, 64)
			if err != nil {
				continue
			}
			number = parsed
		default:
			continue
		}
		found := false
		for _, existing := range result {
			if existing == number {
				found = true
				break
			}
		}
		if !found {
			result = append(result, number)
		}
	}
	return result
}

func attachmentName(m *dbMessage) string {
	if strings.TrimSpace(m.AttachmentOrig) != "" {
		return m.AttachmentOrig
	}
	if m.Attachment.Valid && m.Attachment.String != "" {
		return path.Base(strings.ReplaceAll(m.Attachment.String, "\\", "/"))
	}
	return ""
}

func messagePreview(m *dbMessage) string {
	if m.Content != "" {
		return m.Content
	}
	switch m.AttachmentType {
	case "image":
		return "Фото"
	case "voice":
		return "Голосовое сообщение"
	case "file":
		if name := attachmentName(m); name != "" {
			return name
		}
		return "Файл"
	}
	if m.Attachment.Valid && m.Attachment.String != "" {
		return "Вложение"
	}
	return ""
}

func serializeAttachment(m *dbMessage, basePath string) any {
	if !m.Attachment.Valid || strings.TrimSpace(m.Attachment.String) == "" {
		return nil
	}
	id := canonicalMessageID(m)
	url := basePath + "/attachments/" + id + "/"
	attType := m.AttachmentType
	if attType == "" {
		attType = "none"
	}
	return map[string]any{
		"type":          attType,
		"url":           url,
		"download_url":  url,
		"inline_url":    url + "?inline=1",
		"thumb_url":     url + "?inline=1&thumb=1",
		"original_name": m.AttachmentOrig,
		"name":          attachmentName(m),
		"size":          m.AttachmentSize,
	}
}

func serializeReply(m *dbMessage) any {
	if !m.ReplyToID.Valid || strings.TrimSpace(m.ReplyToID.String) == "" {
		return nil
	}
	reply := m.Reply
	if reply == nil {
		return nil
	}
	username := ""
	if reply.Sender != nil {
		username = reply.Sender.Username
	}
	return map[string]any{
		"id":              canonicalMessageID(reply),
		"sender_username": username,
		"preview":         messagePreview(reply),
		"content":         reply.Content,
		"is_deleted":      reply.IsDeleted != 0,
	}
}

func serializeMessage(m *dbMessage, viewerID int64, basePath string) map[string]any {
	kind := messageKind(m)
	ts, _ := parseDBTime(m.CreatedAt)
	local := ts.In(vladivostokLocation)
	mentions := parseMentionIDs(m.Mentions)
	isOwn := m.SenderID == viewerID
	isMentioned := false
	for _, id := range mentions {
		if id == viewerID {
			isMentioned = true
			break
		}
	}
	canDelete := kind != "channel" && (m.CanDelete || isOwn)
	newMentionIDs := make([]int64, len(mentions))
	copy(newMentionIDs, mentions)
	return map[string]any{
		"id":            canonicalMessageID(m),
		"kind":          kind,
		"cursor":        formatPollCursor(ts, canonicalMessageID(m)),
		"sender":        serializeUserBrief(m.Sender),
		"content":       m.Content,
		"created_at":    isoUTC(ts),
		"created_time":  local.Format("15:04"),
		"created_label": local.Format("02.01.2006 15:04"),
		"mentions":      newMentionIDs,
		"is_mentioned":  isMentioned,
		"is_own":        isOwn,
		"show_sender":   kind == "group" && !isOwn,
		"can_delete":    canDelete,
		"preview":       messagePreview(m),
		"reply_to":      serializeReply(m),
		"attachment":    serializeAttachment(m, basePath),
	}
}

type notificationRow struct {
	ID           string
	Type         string
	Title        string
	Message      string
	URL          string
	IsRead       int64
	CreatedAt    string
	UpdatedAt    string
	Key          string
	UnreadCount  int64
	UserID       int64
	RelatedMsgID sql.NullString
	UnreadSlot   sql.NullString
}

type notificationGroup struct {
	ID            string
	Type          string
	Key           string
	Title         string
	Message       string
	URL           string
	Icon          string
	LatestAt      time.Time
	LatestRaw     string
	MessageUnread int64
	EventCount    int64
	IsUnread      bool
	UnreadCount   int64
}

func notificationIcon(notificationType string) string {
	switch notificationType {
	case "message":
		return "fa-comment"
	case "mention":
		return "fa-bullhorn"
	case "group_add":
		return "fa-folder-plus"
	default:
		return "fa-bell"
	}
}

func noteLatestRaw(note notificationRow) string {
	if strings.TrimSpace(note.UpdatedAt) != "" {
		return note.UpdatedAt
	}
	return note.CreatedAt
}

func groupNotifications(notes []notificationRow) []notificationGroup {
	order := []string{}
	groups := map[string]*notificationGroup{}
	for _, note := range notes {
		key := note.Key
		if key == "" {
			key = "note:" + canonicalUUIDFromHex(note.ID)
		}
		group, ok := groups[key]
		if !ok {
			latestRaw := noteLatestRaw(note)
			latest, _ := parseDBTime(latestRaw)
			group = &notificationGroup{
				ID:        canonicalUUIDFromHex(note.ID),
				Type:      note.Type,
				Key:       note.Key,
				Title:     note.Title,
				Message:   note.Message,
				URL:       note.URL,
				Icon:      notificationIcon(note.Type),
				LatestAt:  latest,
				LatestRaw: latestRaw,
			}
			groups[key] = group
			order = append(order, key)
		}
		latestRaw := noteLatestRaw(note)
		latest, _ := parseDBTime(latestRaw)
		if !latest.Before(group.LatestAt) {
			group.ID = canonicalUUIDFromHex(note.ID)
			group.Type = note.Type
			group.Title = note.Title
			group.Message = note.Message
			group.URL = note.URL
			group.Icon = notificationIcon(note.Type)
			group.LatestAt = latest
			group.LatestRaw = latestRaw
		}
		if note.IsRead == 0 {
			group.IsUnread = true
			if note.Type == "message" {
				count := note.UnreadCount
				if count == 0 {
					count = 1
				}
				group.MessageUnread += count
			} else {
				group.EventCount++
			}
		}
	}
	out := make([]notificationGroup, 0, len(order))
	for _, key := range order {
		group := groups[key]
		group.UnreadCount = group.MessageUnread
		if group.EventCount > group.UnreadCount {
			group.UnreadCount = group.EventCount
		}
		if group.IsUnread && group.UnreadCount < 1 {
			group.UnreadCount = 1
		}
		out = append(out, *group)
	}
	return out
}

func serializeNotificationGroup(group notificationGroup) map[string]any {
	updatedAt := ""
	if group.LatestRaw != "" {
		if ts, ok := parseDBTime(group.LatestRaw); ok {
			updatedAt = isoUTC(ts)
		}
	}
	eventID := group.ID + ":" + updatedAt
	if updatedAt == "" {
		eventID = group.ID + ":initial"
	}
	var updatedValue any
	if updatedAt != "" {
		updatedValue = updatedAt
	}
	return map[string]any{
		"id":               group.ID,
		"event_id":         eventID,
		"type":             group.Type,
		"conversation_key": group.Key,
		"title":            group.Title,
		"message":          group.Message,
		"url":              group.URL,
		"icon":             group.Icon,
		"count":            group.UnreadCount,
		"unread_count":     group.UnreadCount,
		"updated_at":       updatedValue,
	}
}

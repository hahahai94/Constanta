package server

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"time"
)

type wsPublishItem struct {
	Record             *Record
	LogUserID          int64
	LogConversationKey string
	LogCursor          string
}

func (h *restHandler) publishWS(items []wsPublishItem) int {
	if len(items) == 0 || !h.cfg.WSEventsEnabled || h.hub == nil {
		return 0
	}
	maxLen := h.cfg.WSEventLogMax
	if maxLen <= 0 {
		maxLen = 200
	}
	ttl := h.cfg.WSEventLogTTL
	if ttl <= 0 {
		ttl = 86400
	}
	if client := h.hub.Redis(); client != nil {
		ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
		pipe := client.Pipeline()
		for _, item := range items {
			payload, err := json.Marshal(item.Record)
			if err != nil {
				continue
			}
			pipe.Publish(ctx, EventsChannel, payload)
			if item.LogUserID != 0 && item.LogConversationKey != "" {
				key := logKey(item.LogUserID, item.LogConversationKey)
				entry, err := json.Marshal(struct {
					Event  json.RawMessage `json:"event"`
					Cursor string          `json:"cursor"`
				}{
					Event:  item.Record.Event,
					Cursor: item.LogCursor,
				})
				if err == nil {
					pipe.LPush(ctx, key, entry)
					pipe.LTrim(ctx, key, 0, int64(maxLen-1))
					pipe.Expire(ctx, key, time.Duration(ttl)*time.Second)
				}
			}
		}
		_, err := pipe.Exec(ctx)
		cancel()
		if err == nil {
			return len(items)
		}
		h.logger.Printf("rest: publish ws events to redis: %v", err)
	}
	for _, item := range items {
		if item.Record != nil {
			h.hub.dispatchRecord(item.Record)
		}
	}
	return len(items)
}

func makeEventRecord(targetUserID int64, audience string, envelope Envelope, exclude []int64) *Record {
	raw, err := json.Marshal(envelope)
	if err != nil {
		return nil
	}
	return &Record{
		TargetUserID:   targetUserID,
		Audience:       audience,
		Event:          raw,
		ExcludeUserIDs: exclude,
	}
}

func (h *restHandler) publishNotifications(notes []notificationRow) {
	if len(notes) == 0 || !h.cfg.WSEventsEnabled || h.hub == nil {
		return
	}
	ts := isoUTC(time.Now().UTC())
	items := make([]wsPublishItem, 0, len(notes))
	for _, note := range notes {
		envelope := notificationEnvelope(note, ts)
		record := makeEventRecord(note.UserID, "user", envelope, nil)
		if record == nil {
			continue
		}
		items = append(items, wsPublishItem{Record: record})
	}
	h.publishWS(items)
}

func notificationEnvelope(note notificationRow, ts string) Envelope {
	latestRaw := note.UpdatedAt
	if strings.TrimSpace(latestRaw) == "" {
		latestRaw = note.CreatedAt
	}
	updatedISO := ""
	if parsed, ok := parseDBTime(latestRaw); ok {
		updatedISO = isoUTC(parsed)
	}
	id := canonicalUUIDFromHex(note.ID)
	count := note.UnreadCount
	if count <= 0 {
		count = 1
	}
	dataEventID := id + ":initial"
	if updatedISO != "" {
		dataEventID = id + ":" + updatedISO
	}
	var updatedValue any
	if updatedISO != "" {
		updatedValue = updatedISO
	}
	data := map[string]any{
		"id":               id,
		"event_id":         dataEventID,
		"type":             note.Type,
		"conversation_key": note.Key,
		"title":            note.Title,
		"message":          note.Message,
		"url":              note.URL,
		"icon":             notificationIcon(note.Type),
		"count":            count,
		"unread_count":     count,
		"updated_at":       updatedValue,
	}
	return Envelope{
		EventID: fmt.Sprintf("notification:%s:%s", id, updatedISO),
		Type:    "notification.created",
		TS:      ts,
		Data:    data,
	}
}

const notificationSelectColumns = `n.id, n.notification_type, n.title, n.message, n.url,
	n.is_read, n.created_at, n.updated_at, n.conversation_key, n.unread_count,
	n.user_id, n.related_message_id, n.unread_slot`

func scanNotificationRow(scanner interface{ Scan(...any) error }) (notificationRow, error) {
	var note notificationRow
	var createdAt, updatedAt, key, url sql.NullString
	err := scanner.Scan(
		&note.ID, &note.Type, &note.Title, &note.Message, &url,
		&note.IsRead, &createdAt, &updatedAt, &key, &note.UnreadCount,
		&note.UserID, &note.RelatedMsgID, &note.UnreadSlot,
	)
	if err != nil {
		return notificationRow{}, err
	}
	note.URL = url.String
	note.CreatedAt = createdAt.String
	note.UpdatedAt = updatedAt.String
	note.Key = key.String
	return note, nil
}

func sqlPlaceholders(count int) string {
	if count <= 0 {
		return ""
	}
	return strings.TrimSuffix(strings.Repeat("?,", count), ",")
}

func loadNotificationsByIDs(q dbQueryer, ids []string) ([]notificationRow, error) {
	if len(ids) == 0 {
		return nil, nil
	}
	args := make([]any, 0, len(ids))
	for _, id := range ids {
		args = append(args, id)
	}
	rows, err := q.Query(`SELECT `+notificationSelectColumns+`
		FROM notifications n
		WHERE n.id IN (`+sqlPlaceholders(len(ids))+`)
		ORDER BY n.updated_at DESC, n.created_at DESC`, args...)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var out []notificationRow
	for rows.Next() {
		note, err := scanNotificationRow(rows)
		if err != nil {
			return nil, err
		}
		out = append(out, note)
	}
	return out, rows.Err()
}

func loadOpenChatNotifications(q dbQueryer, userIDs []int64, key string) ([]notificationRow, error) {
	if len(userIDs) == 0 || key == "" {
		return nil, nil
	}
	args := make([]any, 0, len(userIDs)+1)
	for _, id := range userIDs {
		args = append(args, id)
	}
	args = append(args, key)
	rows, err := q.Query(`SELECT `+notificationSelectColumns+`
		FROM notifications n
		WHERE n.user_id IN (`+sqlPlaceholders(len(userIDs))+`)
		  AND n.notification_type = 'message' AND n.is_read = 0
		  AND n.conversation_key = ?
		ORDER BY n.updated_at DESC, n.created_at DESC`, args...)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var out []notificationRow
	for rows.Next() {
		note, err := scanNotificationRow(rows)
		if err != nil {
			return nil, err
		}
		out = append(out, note)
	}
	return out, rows.Err()
}

func conversationKeyForUser(msg *dbMessage, viewerID int64) string {
	if msg.GroupID.Valid && strings.TrimSpace(msg.GroupID.String) != "" {
		return "group:" + canonicalUUIDFromHex(msg.GroupID.String)
	}
	if msg.ChannelID.Valid && strings.TrimSpace(msg.ChannelID.String) != "" {
		return "channel:" + canonicalUUIDFromHex(msg.ChannelID.String)
	}
	if msg.SenderID != 0 && msg.ReceiverID.Valid {
		peerID := msg.SenderID
		if msg.SenderID == viewerID {
			peerID = msg.ReceiverID.Int64
		}
		return fmt.Sprintf("direct:%d", peerID)
	}
	return ""
}

func apiBasePathForUser(user *dbUser) string {
	if user != nil && user.IsBot != 0 {
		return "/openapi/v1"
	}
	return "/api/v1"
}

func activeMessageRecipientUsers(q dbQueryer, msg *dbMessage) ([]*dbUser, error) {
	var ids []int64
	seen := map[int64]struct{}{}
	addID := func(id int64) {
		if id == 0 {
			return
		}
		if _, ok := seen[id]; ok {
			return
		}
		seen[id] = struct{}{}
		ids = append(ids, id)
	}
	switch messageKind(msg) {
	case "group":
		rows, err := q.Query(`SELECT user_id FROM group_members WHERE group_id = ?`, msg.GroupID.String)
		if err != nil {
			return nil, err
		}
		for rows.Next() {
			var id int64
			if err := rows.Scan(&id); err != nil {
				rows.Close()
				return nil, err
			}
			addID(id)
		}
		if err := rows.Err(); err != nil {
			rows.Close()
			return nil, err
		}
		rows.Close()
	case "channel":
		rows, err := q.Query(`SELECT user_id FROM channel_members WHERE channel_id = ?`, msg.ChannelID.String)
		if err != nil {
			return nil, err
		}
		for rows.Next() {
			var id int64
			if err := rows.Scan(&id); err != nil {
				rows.Close()
				return nil, err
			}
			addID(id)
		}
		if err := rows.Err(); err != nil {
			rows.Close()
			return nil, err
		}
		rows.Close()
	default:
		addID(msg.SenderID)
		if msg.ReceiverID.Valid {
			addID(msg.ReceiverID.Int64)
		}
	}
	if len(ids) == 0 {
		return nil, nil
	}
	args := make([]any, 0, len(ids))
	for _, id := range ids {
		args = append(args, id)
	}
	rows, err := q.Query(`SELECT `+userColumns+`
		FROM users u
		WHERE u.id IN (`+sqlPlaceholders(len(ids))+`)
		  AND u.is_active = 1 AND u.banned_at IS NULL`, args...)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var users []*dbUser
	for rows.Next() {
		user, err := scanUser(rows)
		if err != nil {
			return nil, err
		}
		users = append(users, user)
	}
	return users, rows.Err()
}

func (h *restHandler) publicChannelForMessage(msg *dbMessage) (bool, error) {
	if !msg.ChannelID.Valid || strings.TrimSpace(msg.ChannelID.String) == "" {
		return false, nil
	}
	var isPrivate int64
	err := h.store.db.QueryRow(`SELECT is_private FROM channels WHERE id = ?`, msg.ChannelID.String).Scan(&isPrivate)
	if errors.Is(err, sql.ErrNoRows) {
		return false, nil
	}
	if err != nil {
		return false, err
	}
	return isPrivate == 0, nil
}

func messageCursor(msg *dbMessage) string {
	ts, _ := parseDBTime(msg.CreatedAt)
	return formatPollCursor(ts, canonicalMessageID(msg))
}

func (h *restHandler) messageCreatedData(msg *dbMessage, viewer *dbUser, basePath string) (map[string]any, string) {
	viewerID := int64(0)
	if viewer != nil {
		viewerID = viewer.ID
	}
	msg.CanDelete = false
	if viewer != nil && msg.GroupID.Valid && strings.TrimSpace(msg.GroupID.String) != "" {
		if err := annotateGroupDeleteMessages(h.store.db, []*dbMessage{msg}, viewer.ID, msg.GroupID.String); err != nil {
			h.logger.Printf("rest: annotate group can_delete: %v", err)
		}
	}
	convKey := conversationKeyForUser(msg, viewerID)
	var peerID any
	if viewer != nil && msg.ReceiverID.Valid && msg.SenderID != 0 {
		if msg.SenderID != viewer.ID {
			peerID = msg.SenderID
		} else {
			peerID = msg.ReceiverID.Int64
		}
	}
	data := map[string]any{
		"conversation_key": convKey,
		"message_id":       canonicalMessageID(msg),
		"cursor":           messageCursor(msg),
		"preview":          messagePreview(msg),
		"peer_id":          peerID,
		"sender_id":        msg.SenderID,
		"message":          serializeMessage(msg, viewerID, basePath),
	}
	return data, convKey
}

func (h *restHandler) publishMessageCreated(msg *dbMessage, now time.Time) {
	if !h.cfg.WSEventsEnabled || h.hub == nil || msg == nil {
		return
	}
	users, err := activeMessageRecipientUsers(h.store.db, msg)
	if err != nil {
		h.logger.Printf("rest: load message recipients: %v", err)
		return
	}
	ts := isoUTC(now)
	eventID := fmt.Sprintf("msg:%s:created", canonicalMessageID(msg))
	recipientIDs := make([]int64, 0, len(users))
	items := make([]wsPublishItem, 0, len(users)+1)
	for _, user := range users {
		data, convKey := h.messageCreatedData(msg, user, apiBasePathForUser(user))
		envelope := Envelope{EventID: eventID, Type: "message.created", TS: ts, Data: data}
		record := makeEventRecord(user.ID, "user", envelope, nil)
		if record == nil {
			continue
		}
		items = append(items, wsPublishItem{
			Record:             record,
			LogUserID:          user.ID,
			LogConversationKey: convKey,
			LogCursor:          messageCursor(msg),
		})
		recipientIDs = append(recipientIDs, user.ID)
	}
	public, err := h.publicChannelForMessage(msg)
	if err != nil {
		h.logger.Printf("rest: check public channel: %v", err)
	}
	if public {
		data, _ := h.messageCreatedData(msg, nil, "/api/v1")
		envelope := Envelope{EventID: eventID, Type: "message.created", TS: ts, Data: data}
		record := makeEventRecord(0, "conversation", envelope, recipientIDs)
		if record != nil {
			items = append(items, wsPublishItem{Record: record})
		}
	}
	h.publishWS(items)
}

func (h *restHandler) publishMessageDeleted(msg *dbMessage, now time.Time) {
	if !h.cfg.WSEventsEnabled || h.hub == nil || msg == nil {
		return
	}
	users, err := activeMessageRecipientUsers(h.store.db, msg)
	if err != nil {
		h.logger.Printf("rest: load message recipients: %v", err)
		return
	}
	ts := isoUTC(now)
	eventID := fmt.Sprintf("msg:%s:deleted", canonicalMessageID(msg))
	cursor := fmt.Sprintf("%s|%s", ts, canonicalMessageID(msg))
	recipientIDs := make([]int64, 0, len(users))
	items := make([]wsPublishItem, 0, len(users)+1)
	for _, user := range users {
		data := map[string]any{
			"conversation_key": conversationKeyForUser(msg, user.ID),
			"message_id":       canonicalMessageID(msg),
		}
		envelope := Envelope{EventID: eventID, Type: "message.deleted", TS: ts, Data: data}
		record := makeEventRecord(user.ID, "user", envelope, nil)
		if record == nil {
			continue
		}
		items = append(items, wsPublishItem{
			Record:             record,
			LogUserID:          user.ID,
			LogConversationKey: data["conversation_key"].(string),
			LogCursor:          cursor,
		})
		recipientIDs = append(recipientIDs, user.ID)
	}
	public, err := h.publicChannelForMessage(msg)
	if err != nil {
		h.logger.Printf("rest: check public channel: %v", err)
	}
	if public {
		data := map[string]any{
			"conversation_key": "channel:" + canonicalUUIDFromHex(msg.ChannelID.String),
			"message_id":       canonicalMessageID(msg),
		}
		envelope := Envelope{EventID: eventID, Type: "message.deleted", TS: ts, Data: data}
		record := makeEventRecord(0, "conversation", envelope, recipientIDs)
		if record != nil {
			items = append(items, wsPublishItem{Record: record})
		}
	}
	h.publishWS(items)
}

package server

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"regexp"
	"sort"
	"strings"
	"time"
	"unicode"
	"unicode/utf8"

	"github.com/google/uuid"
)

const (
	clientKeyTTLHours   = 24
	clientKeyMaxPerUser = 200
)

var (
	clientKeyRE    = regexp.MustCompile(`^[A-Za-z0-9._:-]{8,64}$`)
	mentionPattern = regexp.MustCompile(`@([\p{L}\p{N}_]+)`)
)

type restConversation struct {
	Kind           string
	Key            string
	Peer           *dbUser
	PeerID         int64
	TargetUUIDHex  string
	GroupName      string
	ChannelName    string
	HasMembership  bool
	MembershipRole string
	Permissions    []string
	GroupOwnerID   int64
}

func messageHasGroup(m *dbMessage) bool {
	return m != nil && m.GroupID.Valid && strings.TrimSpace(m.GroupID.String) != ""
}

func messageHasChannel(m *dbMessage) bool {
	return m != nil && m.ChannelID.Valid && strings.TrimSpace(m.ChannelID.String) != ""
}

func uuidHexEqual(a, b string) bool {
	canonA := canonicalUUIDFromHex(a)
	canonB := canonicalUUIDFromHex(b)
	if canonA == "" || canonB == "" {
		return canonA == canonB
	}
	return canonA == canonB
}

func (h *restHandler) resolveConversation(ctx context.Context, userID int64, rawKey string, forWrite bool) (*restConversation, error) {
	conv, parseErr := parseConversationKey(rawKey)
	if parseErr != nil {
		return nil, parseErr
	}
	q := h.store.db
	switch conv.Kind {
	case "direct":
		visible, err := h.store.directPeerVisible(ctx, userID, conv.PeerID)
		if err != nil {
			return nil, err
		}
		if !visible {
			return nil, restError(http.StatusNotFound, "not_found", "Собеседник не найден", nil, nil)
		}
		peer, err := loadUserByID(q, conv.PeerID)
		if err != nil {
			return nil, err
		}
		if peer == nil {
			return nil, restError(http.StatusNotFound, "not_found", "Собеседник не найден", nil, nil)
		}
		return &restConversation{
			Kind:          "direct",
			Key:           "direct:" + int64String(peer.ID),
			Peer:          peer,
			PeerID:        peer.ID,
			HasMembership: true,
		}, nil
	case "group":
		var ownerID int64
		var name string
		err := q.QueryRow(`SELECT owner_id, name FROM groups WHERE id = ?`, conv.UUIDHex).Scan(&ownerID, &name)
		if errors.Is(err, sql.ErrNoRows) {
			return nil, restError(http.StatusNotFound, "not_found", "Группа не найдена", nil, nil)
		}
		if err != nil {
			return nil, err
		}
		var role string
		var storedPerms string
		err = q.QueryRow(`SELECT role, permissions FROM group_members WHERE group_id = ? AND user_id = ?`,
			conv.UUIDHex, userID).Scan(&role, &storedPerms)
		if errors.Is(err, sql.ErrNoRows) {
			return nil, restError(http.StatusForbidden, "forbidden", "Вы не участник этой группы", nil, nil)
		}
		if err != nil {
			return nil, err
		}
		if forWrite && role == "muted" {
			return nil, restError(http.StatusForbidden, "forbidden", "Вы заблокированы в этой группе", nil, nil)
		}
		return &restConversation{
			Kind:           "group",
			Key:            "group:" + canonicalUUIDFromHex(conv.UUIDHex),
			TargetUUIDHex:  conv.UUIDHex,
			GroupName:      name,
			HasMembership:  true,
			MembershipRole: role,
			Permissions:    groupPermissionsFor(ownerID, userID, role, storedPerms),
			GroupOwnerID:   ownerID,
		}, nil
	default:
		var isPrivate int64
		var name string
		err := q.QueryRow(`SELECT is_private, name FROM channels WHERE id = ?`, conv.UUIDHex).Scan(&isPrivate, &name)
		if errors.Is(err, sql.ErrNoRows) {
			return nil, restError(http.StatusNotFound, "not_found", "Канал не найден", nil, nil)
		}
		if err != nil {
			return nil, err
		}
		var role string
		hasMembership := true
		err = q.QueryRow(`SELECT role FROM channel_members WHERE channel_id = ? AND user_id = ?`,
			conv.UUIDHex, userID).Scan(&role)
		if errors.Is(err, sql.ErrNoRows) {
			hasMembership = false
		} else if err != nil {
			return nil, err
		}
		if isPrivate != 0 && !hasMembership {
			return nil, restError(http.StatusForbidden, "forbidden", "Это приватный канал", nil, nil)
		}
		if forWrite && (!hasMembership || (role != "owner" && role != "admin")) {
			return nil, restError(http.StatusForbidden, "forbidden", "Нет прав на публикацию в канале", nil, nil)
		}
		return &restConversation{
			Kind:           "channel",
			Key:            "channel:" + canonicalUUIDFromHex(conv.UUIDHex),
			TargetUUIDHex:  conv.UUIDHex,
			ChannelName:    name,
			HasMembership:  hasMembership,
			MembershipRole: role,
		}, nil
	}
}

func parseClientKey(raw any) (string, bool) {
	if raw == nil {
		return "", true
	}
	value, ok := raw.(string)
	if !ok {
		return "", false
	}
	key := strings.TrimSpace(value)
	if key == "" {
		return "", true
	}
	if !clientKeyRE.MatchString(key) {
		return "", false
	}
	return key, true
}

func (h *restHandler) replayClientMessage(userID int64, clientKey string, conv *restConversation) (*dbMessage, error) {
	if clientKey == "" {
		return nil, nil
	}
	var msgHex string
	err := h.store.db.QueryRow(`SELECT message_id FROM message_client_requests WHERE user_id = ? AND client_key = ? LIMIT 1`,
		userID, clientKey).Scan(&msgHex)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	msg, err := loadMessageByHex(h.store.db, msgHex)
	if err != nil {
		return nil, err
	}
	if msg == nil {
		return nil, nil
	}
	if msg.IsDeleted != 0 {
		return nil, restError(http.StatusConflict, "client_key_conflict",
			"client_key уже использован для удалённого сообщения", nil, nil)
	}
	matches := false
	switch conv.Kind {
	case "direct":
		matches = msg.SenderID == userID &&
			msg.ReceiverID.Valid && msg.ReceiverID.Int64 == conv.PeerID &&
			!messageHasGroup(msg) && !messageHasChannel(msg)
	case "group":
		matches = messageHasGroup(msg) && uuidHexEqual(msg.GroupID.String, conv.TargetUUIDHex)
	case "channel":
		matches = messageHasChannel(msg) && uuidHexEqual(msg.ChannelID.String, conv.TargetUUIDHex)
	}
	if !matches {
		return nil, restError(http.StatusConflict, "client_key_conflict",
			"client_key уже использован для другого чата", nil, nil)
	}
	return msg, nil
}

func loadMessageByHex(q dbQueryer, hex string) (*dbMessage, error) {
	row := q.QueryRow(`SELECT `+messageColumns+` FROM messages m WHERE m.id = ? LIMIT 1`, hex)
	msg, err := scanMessage(row)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	return msg, nil
}

func payloadUUIDText(raw any) string {
	switch value := raw.(type) {
	case string:
		return value
	case json.Number:
		return value.String()
	case nil:
		return ""
	default:
		return fmt.Sprint(value)
	}
}

func (h *restHandler) parseReplyMessage(raw any, conv *restConversation, userID int64) (*dbMessage, error) {
	if raw == nil {
		return nil, nil
	}
	if text, ok := raw.(string); ok && text == "" {
		return nil, nil
	}
	text := payloadUUIDText(raw)
	parsed, err := uuid.Parse(text)
	if err != nil {
		return nil, restError(http.StatusBadRequest, "invalid_reply_to",
			"reply_to_id должен быть UUID", nil, nil)
	}
	hex := strings.ReplaceAll(parsed.String(), "-", "")
	row := h.store.db.QueryRow(`SELECT `+messageColumns+` FROM messages m WHERE m.id = ? AND m.is_deleted = 0 LIMIT 1`, hex)
	reply, err := scanMessage(row)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, restError(http.StatusBadRequest, "invalid_reply_to",
			"Сообщение для ответа не найдено", nil, nil)
	}
	if err != nil {
		return nil, err
	}
	belongs := false
	switch conv.Kind {
	case "direct":
		senderOK := reply.SenderID == userID || reply.SenderID == conv.PeerID
		receiverOK := reply.ReceiverID.Valid &&
			(reply.ReceiverID.Int64 == userID || reply.ReceiverID.Int64 == conv.PeerID)
		belongs = !messageHasGroup(reply) && !messageHasChannel(reply) && senderOK && receiverOK
	case "group":
		belongs = messageHasGroup(reply) && uuidHexEqual(reply.GroupID.String, conv.TargetUUIDHex) && !messageHasChannel(reply)
	case "channel":
		belongs = messageHasChannel(reply) && uuidHexEqual(reply.ChannelID.String, conv.TargetUUIDHex)
	}
	if !belongs {
		return nil, restError(http.StatusBadRequest, "invalid_reply_to",
			"Сообщение для ответа из другого чата", nil, nil)
	}
	return reply, nil
}

type sendMessageInput struct {
	UserID            int64
	Username          string
	Conv              *restConversation
	Content           string
	ClientKey         string
	AttachmentType    string
	AttachmentRelPath string
	AttachmentHash    string
	AttachmentOrig    string
	AttachmentSize    int64
	ReplyToID         sql.NullString
	Now               time.Time
}

type sendMessageOutcome struct {
	Message          *dbMessage
	MentionNoteIDs   []string
	NotifyKey        string
	NotifyRecipients []int64
}

func (h *restHandler) insertMessageTx(tx *sql.Tx, in sendMessageInput) (*sendMessageOutcome, error) {
	nowStr := formatDBTime(in.Now)
	msgHex := strings.ReplaceAll(uuid.NewString(), "-", "")
	now := in.Now

	var groupArg, channelArg, receiverArg, replyArg, attachmentArg any
	switch in.Conv.Kind {
	case "direct":
		receiverArg = in.Conv.PeerID
	case "group":
		groupArg = in.Conv.TargetUUIDHex
	case "channel":
		channelArg = in.Conv.TargetUUIDHex
	}
	if in.ReplyToID.Valid && strings.TrimSpace(in.ReplyToID.String) != "" {
		replyArg = in.ReplyToID.String
	}
	attachmentType := in.AttachmentType
	if attachmentType == "" {
		attachmentType = "none"
	}
	if in.AttachmentRelPath != "" {
		attachmentArg = in.AttachmentRelPath
	}
	_, err := tx.Exec(`INSERT INTO messages
		(id, mentions, content, attachment_type, attachment, attachment_hash,
		 attachment_original_name, attachment_size, is_read, is_deleted,
		 created_at, updated_at, group_id, receiver_id, sender_id, channel_id, reply_to_id)
		VALUES (?, '', ?, ?, ?, ?, ?, ?, 0, 0, ?, ?, ?, ?, ?, ?, ?)`,
		msgHex, in.Content, attachmentType, attachmentArg, in.AttachmentHash,
		in.AttachmentOrig, in.AttachmentSize, nowStr, nowStr,
		groupArg, receiverArg, in.UserID, channelArg, replyArg)
	if err != nil {
		return nil, err
	}

	msg := &dbMessage{
		ID:             msgHex,
		SenderID:       in.UserID,
		Content:        in.Content,
		Mentions:       "",
		AttachmentType: attachmentType,
		AttachmentHash: in.AttachmentHash,
		AttachmentOrig: in.AttachmentOrig,
		AttachmentSize: in.AttachmentSize,
		IsRead:         0,
		IsDeleted:      0,
		CreatedAt:      nowStr,
		UpdatedAt:      nowStr,
	}
	if receiverArg != nil {
		msg.ReceiverID = sql.NullInt64{Int64: in.Conv.PeerID, Valid: true}
	}
	if groupArg != nil {
		msg.GroupID = sql.NullString{String: in.Conv.TargetUUIDHex, Valid: true}
	}
	if channelArg != nil {
		msg.ChannelID = sql.NullString{String: in.Conv.TargetUUIDHex, Valid: true}
	}
	if attachmentArg != nil {
		msg.Attachment = sql.NullString{String: in.AttachmentRelPath, Valid: true}
	}
	if replyArg != nil {
		msg.ReplyToID = sql.NullString{String: in.ReplyToID.String, Valid: true}
	}

	if in.Conv.Kind == "direct" && in.Conv.PeerID != in.UserID {
		low, high := directPairIDs(in.UserID, in.Conv.PeerID)
		if err := syncDirectMessageOnInsert(tx, low, high, msgHex, canonicalUUIDFromHex(msgHex), now, nowStr); err != nil {
			return nil, err
		}
	}

	outcome := &sendMessageOutcome{Message: msg}

	if in.Content != "" {
		if _, err := tx.Exec("SAVEPOINT rest_mentions"); err != nil {
			h.logger.Printf("rest: mentions savepoint: %v", err)
		} else {
			ids, mentionErr := h.processMentionsTx(tx, msg, in.Username, in.Conv, in.Content, in.UserID, nowStr)
			if mentionErr != nil {
				h.logger.Printf("rest: process mentions for message %s: %v", msg.ID, mentionErr)
				_, _ = tx.Exec("ROLLBACK TO SAVEPOINT rest_mentions")
				_, _ = tx.Exec("RELEASE SAVEPOINT rest_mentions")
				msg.Mentions = ""
			} else {
				if _, err := tx.Exec("RELEASE SAVEPOINT rest_mentions"); err != nil {
					return nil, err
				}
				outcome.MentionNoteIDs = ids
			}
		}
	}

	notifyKey, notifyRecipients, err := h.notifyMessageRecipientsTx(tx, msg, in.Username, in.Conv, in.UserID, nowStr)
	if err != nil {
		return nil, err
	}
	outcome.NotifyKey = notifyKey
	outcome.NotifyRecipients = notifyRecipients

	if in.ClientKey != "" {
		if err := rememberClientMessageTx(tx, in.UserID, in.ClientKey, msgHex, in.Now); err != nil {
			return nil, err
		}
	}

	return outcome, nil
}

func (h *restHandler) handleSendMessage(w http.ResponseWriter, ctx *restContext) error {
	return h.handleSendMessageWithConversation(w, ctx, "")
}

func (h *restHandler) handleSendMessageWithConversation(w http.ResponseWriter, ctx *restContext, forcedConversationKey string) error {
	payload, err := parsePayload(ctx.request, true, h.cfg.MaxUploadBytes)
	if err != nil {
		return err
	}
	conversationRaw := forcedConversationKey
	if conversationRaw == "" {
		rawConversation, hasConversation := payload.Fields["conversation_key"]
		value, isString := rawConversation.(string)
		if !hasConversation || !isString || strings.TrimSpace(value) == "" {
			return validationErr("Поле conversation_key обязательно", "conversation_key")
		}
		conversationRaw = value
	}
	conv, err := h.resolveConversation(ctx.request.Context(), ctx.userID(), conversationRaw, true)
	if err != nil {
		return err
	}

	content := ""
	if rawContent, ok := payload.Fields["content"]; ok && rawContent != nil {
		value, ok := rawContent.(string)
		if !ok {
			return validationErr("content должен быть строкой", "content")
		}
		content = strings.TrimSpace(value)
	}

	clientKey, keyOK := parseClientKey(payload.Fields["client_key"])
	if !keyOK {
		return restError(http.StatusBadRequest, "invalid_client_key",
			"client_key: 8–64 символов [A-Za-z0-9._:-]", nil, nil)
	}

	replayedMsg, err := h.replayClientMessage(ctx.userID(), clientKey, conv)
	if err != nil {
		return err
	}
	if replayedMsg != nil {
		return h.writeMessageResponse(w, ctx, replayedMsg, true)
	}

	maxChars := h.cfg.MaxMessageLength
	if maxChars <= 0 {
		maxChars = 2000
	}
	if utf8.RuneCountInString(content) > maxChars {
		return restError(http.StatusBadRequest, "message_too_long",
			fmt.Sprintf("Слишком длинное сообщение (макс. %d)", maxChars),
			map[string]any{"max_length": maxChars}, nil)
	}

	file := payload.Files["attachment"]
	if content == "" && file == nil {
		return restError(http.StatusBadRequest, "empty_message", "Пустое сообщение", nil, nil)
	}
	var prepared *preparedAttachment
	if file != nil {
		att, err := h.prepareAttachment(file)
		if err != nil {
			var uploadErrValue *uploadValidationError
			if errors.As(err, &uploadErrValue) {
				return restError(http.StatusBadRequest, "invalid_attachment", uploadErrValue.message, nil, nil)
			}
			return err
		}
		prepared = att
	}

	replyMsg, err := h.parseReplyMessage(payload.Fields["reply_to_id"], conv, ctx.userID())
	if err != nil {
		return err
	}

	var attachmentType, attachmentHash, attachmentRelPath, attachmentOrig string
	var attachmentSize int64
	if prepared != nil {
		hash, relPath, err := h.storeAttachment(prepared.Data, prepared.Extension, ctx.userID())
		if err != nil {
			h.logger.Printf("rest: store attachment: %v", err)
			return restError(http.StatusInternalServerError, "internal_error", "Ошибка сервера", nil, nil)
		}
		attachmentType = prepared.Type
		attachmentHash = hash
		attachmentRelPath = relPath
		attachmentOrig = prepared.OriginalName
		attachmentSize = prepared.Size
	}
	var replyID sql.NullString
	if replyMsg != nil {
		replyID = sql.NullString{String: replyMsg.ID, Valid: true}
	}

	input := sendMessageInput{
		UserID:            ctx.userID(),
		Username:          ctx.identity.Username,
		Conv:              conv,
		Content:           content,
		ClientKey:         clientKey,
		AttachmentType:    attachmentType,
		AttachmentRelPath: attachmentRelPath,
		AttachmentHash:    attachmentHash,
		AttachmentOrig:    attachmentOrig,
		AttachmentSize:    attachmentSize,
		ReplyToID:         replyID,
		Now:               ctx.now,
	}

	tx, err := h.store.db.BeginTx(ctx.request.Context(), nil)
	if err != nil {
		return restError(http.StatusInternalServerError, "internal_error", "Ошибка сервера", nil, nil)
	}
	outcome, txErr := h.insertMessageTx(tx, input)
	if txErr != nil {
		_ = tx.Rollback()
		return h.handleSendTxError(w, ctx, conv, clientKey, txErr)
	}
	if err := tx.Commit(); err != nil {
		_ = tx.Rollback()
		return h.handleSendTxError(w, ctx, conv, clientKey, err)
	}

	if len(outcome.MentionNoteIDs) > 0 {
		notes, err := loadNotificationsByIDs(h.store.db, outcome.MentionNoteIDs)
		if err != nil {
			h.logger.Printf("rest: load mention notifications: %v", err)
		} else {
			h.publishNotifications(notes)
		}
	}
	if len(outcome.NotifyRecipients) > 0 && outcome.NotifyKey != "" {
		notes, err := loadOpenChatNotifications(h.store.db, outcome.NotifyRecipients, outcome.NotifyKey)
		if err != nil {
			h.logger.Printf("rest: load chat notifications: %v", err)
		} else {
			h.publishNotifications(notes)
		}
	}

	loader := newRestLoader(h.store.db)
	if err := loader.hydrate(outcome.Message); err != nil {
		h.logger.Printf("rest: hydrate created message: %v", err)
		return restError(http.StatusInternalServerError, "internal_error", "Ошибка сервера", nil, nil)
	}
	h.publishMessageCreated(outcome.Message, ctx.now)
	return h.writeCreatedMessageResponse(w, ctx, outcome.Message, false)
}

func (h *restHandler) handleSendTxError(w http.ResponseWriter, ctx *restContext, conv *restConversation, clientKey string, cause error) error {
	var apiErr *APIError
	if errors.As(cause, &apiErr) {
		return apiErr
	}
	replayedMsg, err := h.replayClientMessage(ctx.userID(), clientKey, conv)
	if err != nil {
		return err
	}
	if replayedMsg != nil {
		return h.writeMessageResponse(w, ctx, replayedMsg, true)
	}
	h.logger.Printf("rest: create message: %v", cause)
	return restError(http.StatusInternalServerError, "internal_error", "Ошибка сервера", nil, nil)
}

func (h *restHandler) writeMessageResponse(w http.ResponseWriter, ctx *restContext, msg *dbMessage, replayed bool) error {
	loader := newRestLoader(h.store.db)
	if err := loader.hydrate(msg); err != nil {
		return err
	}
	return h.writeCreatedMessageResponse(w, ctx, msg, replayed)
}

func (h *restHandler) writeCreatedMessageResponse(w http.ResponseWriter, ctx *restContext, msg *dbMessage, replayed bool) error {
	conversationKey := conversationKeyForUser(msg, ctx.userID())
	messageID := canonicalMessageID(msg)
	status := http.StatusCreated
	if replayed {
		status = http.StatusOK
	}
	writeJSON(w, status, map[string]any{
		"message":          serializeMessage(msg, ctx.userID(), ctx.basePath),
		"message_id":       messageID,
		"conversation_key": conversationKey,
		"cursor":           messageCursor(msg),
		"event_id":         fmt.Sprintf("msg:%s:created", messageID),
		"replayed":         replayed,
	}, nil)
	return nil
}

func directPairIDs(a, b int64) (int64, int64) {
	if a <= b {
		return a, b
	}
	return b, a
}

func syncDirectMessageOnInsert(tx *sql.Tx, lowID, highID int64, msgIDHex, msgUUID string, createdAt time.Time, createdAtStr string) error {
	var lastMsgID, lastAt sql.NullString
	err := tx.QueryRow(`SELECT last_message_id, last_at FROM direct_conversations
		WHERE user_low_id = ? AND user_high_id = ? LIMIT 1`, lowID, highID).Scan(&lastMsgID, &lastAt)
	if errors.Is(err, sql.ErrNoRows) {
		_, insertErr := tx.Exec(`INSERT INTO direct_conversations
			(last_at, last_message_id, user_high_id, user_low_id) VALUES (?, ?, ?, ?)`,
			createdAtStr, msgIDHex, highID, lowID)
		if insertErr == nil {
			return nil
		}
		_, updateErr := tx.Exec(`UPDATE direct_conversations SET last_message_id = ?, last_at = ?
			WHERE user_low_id = ? AND user_high_id = ?`, msgIDHex, createdAtStr, lowID, highID)
		if updateErr != nil {
			return updateErr
		}
		return nil
	}
	if err != nil {
		return err
	}
	shouldUpdate := false
	if lastMsgID.Valid && lastMsgID.String != "" && uuidHexEqual(lastMsgID.String, msgIDHex) {
		shouldUpdate = true
	} else {
		currentUUID := ""
		if lastMsgID.Valid && lastMsgID.String != "" {
			currentUUID = canonicalUUIDFromHex(lastMsgID.String)
		}
		currentTime := time.Time{}
		if lastAt.Valid {
			if parsed, ok := parseDBTime(lastAt.String); ok {
				currentTime = parsed
			}
		}
		incoming := createdAt.UTC().Truncate(time.Microsecond)
		if incoming.After(currentTime) {
			shouldUpdate = true
		} else if incoming.Equal(currentTime) && msgUUID >= currentUUID {
			shouldUpdate = true
		}
	}
	if !shouldUpdate {
		return nil
	}
	_, err = tx.Exec(`UPDATE direct_conversations SET last_message_id = ?, last_at = ?
		WHERE user_low_id = ? AND user_high_id = ?`, msgIDHex, createdAtStr, lowID, highID)
	return err
}

func syncDirectMessageOnDelete(tx *sql.Tx, msg *dbMessage) error {
	if msg == nil || !msg.ReceiverID.Valid || messageHasGroup(msg) || messageHasChannel(msg) ||
		msg.SenderID == msg.ReceiverID.Int64 {
		return nil
	}
	lowID, highID := directPairIDs(msg.SenderID, msg.ReceiverID.Int64)
	var lastMsgID sql.NullString
	err := tx.QueryRow(`SELECT last_message_id FROM direct_conversations
		WHERE user_low_id = ? AND user_high_id = ? LIMIT 1`, lowID, highID).Scan(&lastMsgID)
	if err != nil && !errors.Is(err, sql.ErrNoRows) {
		return err
	}
	if err == nil && lastMsgID.Valid && lastMsgID.String != "" && !uuidHexEqual(lastMsgID.String, msg.ID) {
		return nil
	}
	var latestID, latestAt string
	err = tx.QueryRow(`SELECT id, created_at FROM messages
		WHERE is_deleted = 0
		  AND ((sender_id = ? AND receiver_id = ?) OR (sender_id = ? AND receiver_id = ?))
		ORDER BY created_at DESC, id DESC LIMIT 1`, lowID, highID, highID, lowID).Scan(&latestID, &latestAt)
	if errors.Is(err, sql.ErrNoRows) {
		_, delErr := tx.Exec(`DELETE FROM direct_conversations WHERE user_low_id = ? AND user_high_id = ?`, lowID, highID)
		return delErr
	}
	if err != nil {
		return err
	}
	res, err := tx.Exec(`UPDATE direct_conversations SET last_message_id = ?, last_at = ?
		WHERE user_low_id = ? AND user_high_id = ?`, latestID, latestAt, lowID, highID)
	if err != nil {
		return err
	}
	if affected, _ := res.RowsAffected(); affected == 0 {
		if _, err := tx.Exec(`INSERT INTO direct_conversations
			(last_at, last_message_id, user_high_id, user_low_id) VALUES (?, ?, ?, ?)`,
			latestAt, latestID, highID, lowID); err != nil {
			_, updateErr := tx.Exec(`UPDATE direct_conversations SET last_message_id = ?, last_at = ?
				WHERE user_low_id = ? AND user_high_id = ?`, latestID, latestAt, lowID, highID)
			return updateErr
		}
	}
	return nil
}

func isMentionBoundaryRune(r rune) bool {
	if r == '@' || r == '.' || r == '+' || r == '-' || r == '_' {
		return true
	}
	return unicode.IsLetter(r) || unicode.IsNumber(r)
}

func hasAllMention(content string) bool {
	for offset := 0; offset < len(content); {
		idx := strings.Index(content[offset:], "@all")
		if idx < 0 {
			return false
		}
		pos := offset + idx
		beforeOK := true
		if pos > 0 {
			r, _ := utf8.DecodeLastRuneInString(content[:pos])
			beforeOK = !isMentionBoundaryRune(r)
		}
		afterOK := true
		end := pos + 4
		if end < len(content) {
			r, _ := utf8.DecodeRuneInString(content[end:])
			afterOK = !isMentionBoundaryRune(r)
		}
		if beforeOK && afterOK {
			return true
		}
		offset = pos + 1
	}
	return false
}

func extractMentionUsernames(content string) []string {
	matches := mentionPattern.FindAllStringSubmatch(content, -1)
	out := make([]string, 0, len(matches))
	seen := map[string]struct{}{}
	for _, match := range matches {
		if len(match) < 2 || match[1] == "all" {
			continue
		}
		if _, ok := seen[match[1]]; ok {
			continue
		}
		seen[match[1]] = struct{}{}
		out = append(out, match[1])
	}
	return out
}

func queryInt64Column(q dbQueryer, query string, args ...any) ([]int64, error) {
	rows, err := q.Query(query, args...)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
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

func (h *restHandler) parseMentionedUserIDs(tx *sql.Tx, conv *restConversation, content string) ([]int64, error) {
	result := map[int64]struct{}{}
	if conv.Kind == "direct" {
		if conv.Peer != nil && hasAllMention(content) {
			// @all в личном чате не раскрывается: только явное имя собеседника.
		}
	} else if conv.Kind == "group" || conv.Kind == "channel" {
		if hasAllMention(content) {
			var scopeIDs []int64
			var err error
			if conv.Kind == "group" {
				scopeIDs, err = queryInt64Column(tx, `SELECT user_id FROM group_members WHERE group_id = ?`, conv.TargetUUIDHex)
			} else {
				scopeIDs, err = queryInt64Column(tx, `SELECT user_id FROM channel_members WHERE channel_id = ?`, conv.TargetUUIDHex)
			}
			if err != nil {
				return nil, err
			}
			for _, id := range scopeIDs {
				result[id] = struct{}{}
			}
		}
	}
	usernames := extractMentionUsernames(content)
	if len(usernames) > 0 {
		nameArgs := make([]any, 0, len(usernames))
		for _, name := range usernames {
			nameArgs = append(nameArgs, name)
		}
		namePlaceholders := sqlPlaceholders(len(usernames))
		var rows *sql.Rows
		var err error
		switch conv.Kind {
		case "direct":
			if conv.Peer != nil {
				args := append([]any{conv.Peer.ID}, nameArgs...)
				rows, err = tx.Query(`SELECT id FROM users WHERE id = ? AND username IN (`+namePlaceholders+`)`, args...)
			}
		case "group":
			args := append([]any{conv.TargetUUIDHex}, nameArgs...)
			rows, err = tx.Query(`SELECT u.id FROM users u
				JOIN group_members gm ON gm.user_id = u.id
				WHERE gm.group_id = ? AND u.username IN (`+namePlaceholders+`)`, args...)
		case "channel":
			args := append([]any{conv.TargetUUIDHex}, nameArgs...)
			rows, err = tx.Query(`SELECT u.id FROM users u
				JOIN channel_members cm ON cm.user_id = u.id
				WHERE cm.channel_id = ? AND u.username IN (`+namePlaceholders+`)`, args...)
		}
		if rows != nil {
			for rows.Next() {
				var id int64
				if err := rows.Scan(&id); err != nil {
					rows.Close()
					return nil, err
				}
				result[id] = struct{}{}
			}
			if err := rows.Err(); err != nil {
				rows.Close()
				return nil, err
			}
			rows.Close()
		} else if err != nil {
			return nil, err
		}
	}
	ids := make([]int64, 0, len(result))
	for id := range result {
		ids = append(ids, id)
	}
	sort.Slice(ids, func(i, j int) bool { return ids[i] < ids[j] })
	return ids, nil
}

func (h *restHandler) processMentionsTx(tx *sql.Tx, msg *dbMessage, actorUsername string, conv *restConversation, content string, userID int64, nowStr string) ([]string, error) {
	ids, err := h.parseMentionedUserIDs(tx, conv, content)
	if err != nil {
		return nil, err
	}
	if len(ids) == 0 {
		return nil, nil
	}
	encoded, err := json.Marshal(ids)
	if err != nil {
		return nil, err
	}
	if _, err := tx.Exec(`UPDATE messages SET mentions = ? WHERE id = ?`, string(encoded), msg.ID); err != nil {
		return nil, err
	}
	msg.Mentions = string(encoded)

	runes := []rune(content)
	snippet := content
	if len(runes) > 50 {
		snippet = string(runes[:50])
	}
	title := "Упоминание"
	text := actorUsername + " упомянул вас: " + snippet
	if conv.Kind == "channel" {
		title = "Упоминание в канале"
		text = actorUsername + " упомянул вас в канале: " + snippet
	}
	var url string
	switch conv.Kind {
	case "group":
		url = "/group/" + canonicalUUIDFromHex(conv.TargetUUIDHex) + "/"
	case "channel":
		url = "/channel/" + canonicalUUIDFromHex(conv.TargetUUIDHex) + "/"
	default:
		url = fmt.Sprintf("/?user_id=%d", userID)
	}

	createdIDs := make([]string, 0, len(ids))
	for _, recipientID := range ids {
		if recipientID == userID {
			continue
		}
		noteID := strings.ReplaceAll(uuid.NewString(), "-", "")
		convKey := conversationKeyForUser(msg, recipientID)
		if _, err := tx.Exec(`INSERT INTO notifications
			(id, notification_type, title, message, url, is_read, created_at,
			 related_message_id, user_id, conversation_key, unread_count, updated_at, unread_slot)
			VALUES (?, 'mention', ?, ?, ?, 0, ?, ?, ?, ?, 1, ?, NULL)`,
			noteID, title, text, url, nowStr, msg.ID, recipientID, convKey, nowStr); err != nil {
			return nil, err
		}
		createdIDs = append(createdIDs, noteID)
	}
	return createdIDs, nil
}

func messageRecipientIDsTx(tx *sql.Tx, conv *restConversation) ([]int64, error) {
	switch conv.Kind {
	case "direct":
		if conv.Peer != nil {
			return []int64{conv.Peer.ID}, nil
		}
		return nil, nil
	case "group":
		return queryInt64Column(tx, `SELECT user_id FROM group_members WHERE group_id = ?`, conv.TargetUUIDHex)
	case "channel":
		return queryInt64Column(tx, `SELECT user_id FROM channel_members WHERE channel_id = ?`, conv.TargetUUIDHex)
	}
	return nil, nil
}

func (h *restHandler) notifyMessageRecipientsTx(tx *sql.Tx, msg *dbMessage, senderUsername string, conv *restConversation, userID int64, nowStr string) (string, []int64, error) {
	recipients, err := messageRecipientIDsTx(tx, conv)
	if err != nil {
		return "", nil, err
	}
	filtered := make([]int64, 0, len(recipients))
	seen := map[int64]struct{}{}
	for _, id := range recipients {
		if id == 0 || id == userID {
			continue
		}
		if _, ok := seen[id]; ok {
			continue
		}
		seen[id] = struct{}{}
		filtered = append(filtered, id)
	}
	if len(filtered) == 0 {
		return "", nil, nil
	}
	sort.Slice(filtered, func(i, j int) bool { return filtered[i] < filtered[j] })

	var key, title, url string
	switch conv.Kind {
	case "group":
		uuidStr := canonicalUUIDFromHex(conv.TargetUUIDHex)
		key = "group:" + uuidStr
		title = fmt.Sprintf("Новое сообщение в группе «%s»", conv.GroupName)
		url = "/group/" + uuidStr + "/"
	case "channel":
		uuidStr := canonicalUUIDFromHex(conv.TargetUUIDHex)
		key = "channel:" + uuidStr
		title = fmt.Sprintf("Новый пост в канале «%s»", conv.ChannelName)
		url = "/channel/" + uuidStr + "/"
	default:
		key = fmt.Sprintf("direct:%d", userID)
		title = "Новое сообщение"
		url = fmt.Sprintf("/?user_id=%d", userID)
	}
	preview := messagePreview(msg)
	if preview == "" {
		preview = "вложение"
	}
	text := senderUsername + ": " + preview

	queryArgs := make([]any, 0, len(filtered)+1)
	for _, id := range filtered {
		queryArgs = append(queryArgs, id)
	}
	queryArgs = append(queryArgs, key)
	rows, err := tx.Query(`SELECT user_id FROM notifications
		WHERE user_id IN (`+sqlPlaceholders(len(filtered))+`)
		  AND notification_type = 'message' AND is_read = 0 AND conversation_key = ?`, queryArgs...)
	if err != nil {
		return "", nil, err
	}
	existingSet := map[int64]struct{}{}
	for rows.Next() {
		var id int64
		if err := rows.Scan(&id); err != nil {
			rows.Close()
			return "", nil, err
		}
		existingSet[id] = struct{}{}
	}
	if err := rows.Err(); err != nil {
		rows.Close()
		return "", nil, err
	}
	rows.Close()

	if len(existingSet) > 0 {
		existingIDs := make([]int64, 0, len(existingSet))
		for id := range existingSet {
			existingIDs = append(existingIDs, id)
		}
		sort.Slice(existingIDs, func(i, j int) bool { return existingIDs[i] < existingIDs[j] })
		updateArgs := []any{title, text, url, msg.ID, nowStr}
		for _, id := range existingIDs {
			updateArgs = append(updateArgs, id)
		}
		updateArgs = append(updateArgs, key)
		if _, err := tx.Exec(`UPDATE notifications
			SET unread_count = unread_count + 1, title = ?, message = ?, url = ?,
			    related_message_id = ?, unread_slot = 'open', updated_at = ?
			WHERE user_id IN (`+sqlPlaceholders(len(existingIDs))+`)
			  AND notification_type = 'message' AND is_read = 0 AND conversation_key = ?`,
			updateArgs...); err != nil {
			return "", nil, err
		}
	}

	for _, recipientID := range filtered {
		if _, ok := existingSet[recipientID]; ok {
			continue
		}
		if err := claimMessageNotificationTx(tx, recipientID, key, title, url, text, msg.ID, nowStr); err != nil {
			return "", nil, err
		}
	}
	return key, filtered, nil
}

func claimMessageNotificationTx(tx *sql.Tx, recipientID int64, key, title, url, text, msgID, nowStr string) error {
	update := func() (int64, error) {
		res, err := tx.Exec(`UPDATE notifications
			SET unread_count = unread_count + 1, title = ?, message = ?, url = ?,
			    related_message_id = ?, unread_slot = 'open', updated_at = ?
			WHERE user_id = ? AND notification_type = 'message' AND is_read = 0
			  AND conversation_key = ?`,
			title, text, url, msgID, nowStr, recipientID, key)
		if err != nil {
			return 0, err
		}
		return res.RowsAffected()
	}
	insert := func() error {
		noteID := strings.ReplaceAll(uuid.NewString(), "-", "")
		_, err := tx.Exec(`INSERT INTO notifications
			(id, notification_type, title, message, url, is_read, created_at,
			 related_message_id, user_id, conversation_key, unread_count, updated_at, unread_slot)
			VALUES (?, 'message', ?, ?, ?, 0, ?, ?, ?, ?, 1, ?, 'open')`,
			noteID, title, text, url, nowStr, msgID, recipientID, key, nowStr)
		return err
	}
	for attempt := 0; attempt < 2; attempt++ {
		affected, err := update()
		if err != nil {
			return err
		}
		if affected > 0 {
			return nil
		}
		if err := insert(); err == nil {
			return nil
		}
	}
	_, err := update()
	return err
}

func rememberClientMessageTx(tx *sql.Tx, userID int64, clientKey, msgHex string, now time.Time) error {
	cutoff := now.Add(-time.Duration(clientKeyTTLHours) * time.Hour)
	if _, err := tx.Exec(`INSERT INTO message_client_requests (client_key, created_at, message_id, user_id)
		VALUES (?, ?, ?, ?)`, clientKey, formatDBTime(now), msgHex, userID); err != nil {
		return err
	}
	if _, err := tx.Exec(`DELETE FROM message_client_requests WHERE created_at < ?`, formatDBTime(cutoff)); err != nil {
		return err
	}
	rows, err := tx.Query(`SELECT id FROM message_client_requests WHERE user_id = ?
		ORDER BY created_at DESC, id DESC`, userID)
	if err != nil {
		return err
	}
	var extra []int64
	count := 0
	for rows.Next() {
		var id int64
		if err := rows.Scan(&id); err != nil {
			rows.Close()
			return err
		}
		count++
		if count > clientKeyMaxPerUser {
			extra = append(extra, id)
		}
	}
	if err := rows.Err(); err != nil {
		rows.Close()
		return err
	}
	rows.Close()
	for start := 0; start < len(extra); start += 500 {
		end := start + 500
		if end > len(extra) {
			end = len(extra)
		}
		chunk := extra[start:end]
		args := make([]any, 0, len(chunk))
		for _, id := range chunk {
			args = append(args, id)
		}
		if _, err := tx.Exec(`DELETE FROM message_client_requests WHERE id IN (`+sqlPlaceholders(len(chunk))+`)`, args...); err != nil {
			return err
		}
	}
	return nil
}

type messageCursorValue struct {
	ts    time.Time
	idHex string
	tsStr string
}

func parseMessageCursor(raw, field string) (*messageCursorValue, error) {
	ts, id, err := parsePollCursor(raw)
	if err != nil {
		return nil, restError(http.StatusBadRequest, "invalid_cursor",
			"Некорректный курсор", map[string]any{"field": field}, nil)
	}
	idHex := ""
	if id != "" {
		idHex = strings.ReplaceAll(id, "-", "")
	}
	return &messageCursorValue{
		ts:    ts,
		idHex: idHex,
		tsStr: formatDBTime(ts.UTC()),
	}, nil
}

func (h *restHandler) messageScopeSQL(conv *restConversation, userID int64) (string, []any) {
	switch conv.Kind {
	case "group":
		return " AND m.group_id = ?", []any{conv.TargetUUIDHex}
	case "channel":
		return " AND m.channel_id = ?", []any{conv.TargetUUIDHex}
	default:
		return " AND m.group_id IS NULL AND m.channel_id IS NULL" +
				" AND ((m.sender_id = ? AND m.receiver_id = ?) OR (m.sender_id = ? AND m.receiver_id = ?))",
			[]any{userID, conv.PeerID, conv.PeerID, userID}
	}
}

func queryMessageList(q dbQueryer, query string, args ...any) ([]*dbMessage, error) {
	rows, err := q.Query(query, args...)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var out []*dbMessage
	for rows.Next() {
		msg, err := scanMessage(rows)
		if err != nil {
			return nil, err
		}
		out = append(out, msg)
	}
	return out, rows.Err()
}

func reverseMessages(messages []*dbMessage) {
	for i, j := 0, len(messages)-1; i < j; i, j = i+1, j-1 {
		messages[i], messages[j] = messages[j], messages[i]
	}
}

func (h *restHandler) hydrateMessages(rows []*dbMessage) error {
	if len(rows) == 0 {
		return nil
	}
	loader := newRestLoader(h.store.db)
	for _, msg := range rows {
		if err := loader.hydrate(msg); err != nil {
			return err
		}
	}
	return nil
}

func (h *restHandler) annotateMessages(conv *restConversation, rows []*dbMessage, viewerID int64) error {
	if conv.Kind != "group" || len(rows) == 0 {
		return nil
	}
	return annotateGroupDeleteMessages(h.store.db, rows, viewerID, conv.TargetUUIDHex)
}

func (h *restHandler) markConversationReadIfNeeded(ctx *restContext, conv *restConversation, hasRows bool) {
	if !hasRows {
		return
	}
	if conv.Kind == "channel" && !conv.HasMembership {
		return
	}
	err := h.store.MarkConversationRead(ctx.request.Context(), ctx.userID(), Conversation{
		Kind:         conv.Kind,
		PeerID:       conv.PeerID,
		CanonicalKey: conv.Key,
	})
	if err != nil {
		h.logger.Printf("rest: mark conversation %s read: %v", conv.Key, err)
	}
}

func (h *restHandler) handleSyncMessages(w http.ResponseWriter, ctx *restContext) error {
	rawConversation := queryLast(ctx.request, "conversation_key")
	if rawConversation == "" {
		return validationErr("Параметр conversation_key обязателен", "conversation_key")
	}
	limit, err := parseLimit(ctx.request)
	if err != nil {
		return err
	}
	conv, err := h.resolveConversation(ctx.request.Context(), ctx.userID(), rawConversation, false)
	if err != nil {
		return err
	}
	afterRaw := queryLast(ctx.request, "after")
	var cursor *messageCursorValue
	if afterRaw != "" {
		cursor, err = parseMessageCursor(afterRaw, "after")
		if err != nil {
			return err
		}
	}

	baseWhere, baseArgs := h.messageScopeSQL(conv, ctx.userID())
	var rows []*dbMessage
	hasMore := false
	if cursor != nil {
		where := baseWhere
		args := append([]any{}, baseArgs...)
		if cursor.idHex != "" {
			where += " AND (m.created_at > ? OR (m.created_at = ? AND m.id > ?))"
			args = append(args, cursor.tsStr, cursor.tsStr, cursor.idHex)
		} else {
			where += " AND m.created_at > ?"
			args = append(args, cursor.tsStr)
		}
		args = append(args, limit+1)
		rows, err = queryMessageList(h.store.db,
			`SELECT `+messageColumns+` FROM messages m WHERE m.is_deleted = 0`+where+
				` ORDER BY m.created_at ASC, m.id ASC LIMIT ?`, args...)
		if err != nil {
			return err
		}
		if len(rows) > limit {
			hasMore = true
			rows = rows[:limit]
		}
	} else {
		args := append([]any{}, baseArgs...)
		args = append(args, limit)
		rows, err = queryMessageList(h.store.db,
			`SELECT `+messageColumns+` FROM messages m WHERE m.is_deleted = 0`+baseWhere+
				` ORDER BY m.created_at DESC, m.id DESC LIMIT ?`, args...)
		if err != nil {
			return err
		}
		reverseMessages(rows)
	}

	if err := h.hydrateMessages(rows); err != nil {
		return err
	}
	if err := h.annotateMessages(conv, rows, ctx.userID()); err != nil {
		h.logger.Printf("rest: annotate messages: %v", err)
	}
	h.markConversationReadIfNeeded(ctx, conv, len(rows) > 0)

	items := make([]map[string]any, 0, len(rows))
	for _, msg := range rows {
		items = append(items, serializeMessage(msg, ctx.userID(), ctx.basePath))
	}
	cursorOut := afterRaw
	if len(rows) > 0 {
		cursorOut = messageCursor(rows[len(rows)-1])
	}
	writeJSON(w, http.StatusOK, map[string]any{
		"conversation_key": conv.Key,
		"messages":         items,
		"cursor":           cursorOut,
		"has_more":         hasMore,
	}, nil)
	return nil
}

func (h *restHandler) handleMessageHistory(w http.ResponseWriter, ctx *restContext) error {
	rawConversation := queryLast(ctx.request, "conversation_key")
	if rawConversation == "" {
		return validationErr("Параметр conversation_key обязателен", "conversation_key")
	}
	limit, err := parseLimit(ctx.request)
	if err != nil {
		return err
	}
	conv, err := h.resolveConversation(ctx.request.Context(), ctx.userID(), rawConversation, false)
	if err != nil {
		return err
	}
	beforeRaw := queryLast(ctx.request, "before")
	var cursor *messageCursorValue
	if beforeRaw != "" {
		cursor, err = parseMessageCursor(beforeRaw, "before")
		if err != nil {
			return err
		}
	}

	baseWhere, baseArgs := h.messageScopeSQL(conv, ctx.userID())
	where := baseWhere
	args := append([]any{}, baseArgs...)
	if cursor != nil {
		if cursor.idHex != "" {
			where += " AND (m.created_at < ? OR (m.created_at = ? AND m.id < ?))"
			args = append(args, cursor.tsStr, cursor.tsStr, cursor.idHex)
		} else {
			where += " AND m.created_at < ?"
			args = append(args, cursor.tsStr)
		}
	}
	args = append(args, limit+1)
	rows, err := queryMessageList(h.store.db,
		`SELECT `+messageColumns+` FROM messages m WHERE m.is_deleted = 0`+where+
			` ORDER BY m.created_at DESC, m.id DESC LIMIT ?`, args...)
	if err != nil {
		return err
	}
	hasEarlier := len(rows) > limit
	if hasEarlier {
		rows = rows[:limit]
	}
	reverseMessages(rows)

	if err := h.hydrateMessages(rows); err != nil {
		return err
	}
	if err := h.annotateMessages(conv, rows, ctx.userID()); err != nil {
		h.logger.Printf("rest: annotate messages: %v", err)
	}
	h.markConversationReadIfNeeded(ctx, conv, len(rows) > 0)

	items := make([]map[string]any, 0, len(rows))
	for _, msg := range rows {
		items = append(items, serializeMessage(msg, ctx.userID(), ctx.basePath))
	}
	var earlierCursor, latestCursor any
	if hasEarlier && len(rows) > 0 {
		earlierCursor = messageCursor(rows[0])
	}
	if len(rows) > 0 {
		latestCursor = messageCursor(rows[len(rows)-1])
	}
	writeJSON(w, http.StatusOK, map[string]any{
		"conversation_key": conv.Key,
		"messages":         items,
		"has_earlier":      hasEarlier,
		"earlier_cursor":   earlierCursor,
		"latest_cursor":    latestCursor,
	}, nil)
	return nil
}

func (h *restHandler) handleDeleteMessage(w http.ResponseWriter, ctx *restContext) error {
	parsed, err := uuid.Parse(ctx.param)
	if err != nil {
		return restError(http.StatusBadRequest, "validation_error", "message_id должен быть UUID", nil, nil)
	}
	msgHex := strings.ReplaceAll(parsed.String(), "-", "")
	row := h.store.db.QueryRow(`SELECT `+messageColumns+` FROM messages m WHERE m.id = ? AND m.is_deleted = 0 LIMIT 1`, msgHex)
	msg, err := scanMessage(row)
	if errors.Is(err, sql.ErrNoRows) {
		return restError(http.StatusNotFound, "not_found", "Сообщение не найдено", nil, nil)
	}
	if err != nil {
		return err
	}

	hasGroup := messageHasGroup(msg)
	var groupOwnerID int64
	var actorPerms []string
	if hasGroup {
		err := h.store.db.QueryRow(`SELECT owner_id FROM groups WHERE id = ?`, msg.GroupID.String).Scan(&groupOwnerID)
		if errors.Is(err, sql.ErrNoRows) {
			return restError(http.StatusNotFound, "not_found", "Сообщение не найдено", nil, nil)
		}
		if err != nil {
			return err
		}
		var role, storedPerms string
		err = h.store.db.QueryRow(`SELECT role, permissions FROM group_members WHERE group_id = ? AND user_id = ?`,
			msg.GroupID.String, ctx.userID()).Scan(&role, &storedPerms)
		if errors.Is(err, sql.ErrNoRows) {
			return restError(http.StatusForbidden, "forbidden", "Нет доступа к сообщению", nil, nil)
		}
		if err != nil {
			return err
		}
		actorPerms = groupPermissionsFor(groupOwnerID, ctx.userID(), role, storedPerms)
	}

	allowed := msg.SenderID == ctx.userID()
	if !allowed {
		if !hasGroup {
			allowed = false
		} else if groupOwnerID == ctx.userID() {
			allowed = true
		} else if !containsString(actorPerms, "delete_messages") {
			allowed = false
		} else if msg.SenderID == groupOwnerID {
			allowed = false
		} else {
			var senderRole string
			err := h.store.db.QueryRow(`SELECT role FROM group_members WHERE group_id = ? AND user_id = ?`,
				msg.GroupID.String, msg.SenderID).Scan(&senderRole)
			if errors.Is(err, sql.ErrNoRows) {
				allowed = true
			} else if err != nil {
				return err
			} else if senderRole == "owner" {
				allowed = false
			} else if senderRole == "admin" {
				allowed = containsString(actorPerms, "manage_roles")
			} else {
				allowed = true
			}
		}
	}
	if !allowed {
		return restError(http.StatusForbidden, "forbidden", "Нет прав на удаление этого сообщения", nil, nil)
	}

	nowStr := formatDBTime(ctx.now)
	tx, err := h.store.db.BeginTx(ctx.request.Context(), nil)
	if err != nil {
		return err
	}
	committed := false
	defer func() {
		if !committed {
			_ = tx.Rollback()
		}
	}()
	if _, err := tx.Exec(`UPDATE messages SET is_deleted = 1, updated_at = ? WHERE id = ?`, nowStr, msg.ID); err != nil {
		return err
	}
	if err := syncDirectMessageOnDelete(tx, msg); err != nil {
		return err
	}
	if err := adjustNotificationsAfterDelete(tx, msg, ctx.now); err != nil {
		return err
	}
	if err := tx.Commit(); err != nil {
		return err
	}
	committed = true

	msg.IsDeleted = 1
	msg.UpdatedAt = nowStr
	h.publishMessageDeleted(msg, ctx.now)
	messageID := canonicalMessageID(msg)
	writeJSON(w, http.StatusOK, map[string]any{
		"deleted":    true,
		"message_id": messageID,
		"event_id":   fmt.Sprintf("msg:%s:deleted", messageID),
	}, nil)
	return nil
}

func adjustNotificationsAfterDelete(tx *sql.Tx, msg *dbMessage, now time.Time) error {
	nowStr := formatDBTime(now)
	var baseWhere string
	var baseArgs []any
	if messageHasGroup(msg) {
		key := "group:" + canonicalUUIDFromHex(msg.GroupID.String)
		baseWhere = `notification_type = 'message' AND is_read = 0 AND conversation_key = ?`
		baseArgs = []any{key}
	} else if messageHasChannel(msg) {
		key := "channel:" + canonicalUUIDFromHex(msg.ChannelID.String)
		baseWhere = `notification_type = 'message' AND is_read = 0 AND conversation_key = ?`
		baseArgs = []any{key}
	} else if msg.ReceiverID.Valid {
		key := fmt.Sprintf("direct:%d", msg.SenderID)
		baseWhere = `notification_type = 'message' AND is_read = 0 AND user_id = ? AND conversation_key = ?`
		baseArgs = []any{msg.ReceiverID.Int64, key}
	} else {
		return nil
	}

	rows, err := tx.Query(`SELECT id FROM notifications WHERE `+baseWhere, baseArgs...)
	if err != nil {
		return err
	}
	var affected []string
	for rows.Next() {
		var id string
		if err := rows.Scan(&id); err != nil {
			rows.Close()
			return err
		}
		affected = append(affected, id)
	}
	if err := rows.Err(); err != nil {
		rows.Close()
		return err
	}
	rows.Close()
	if len(affected) == 0 {
		return nil
	}

	var scopeWhere string
	var scopeArgs []any
	if messageHasGroup(msg) {
		scopeWhere = " AND m.group_id = ?"
		scopeArgs = []any{msg.GroupID.String}
	} else if messageHasChannel(msg) {
		scopeWhere = " AND m.channel_id = ?"
		scopeArgs = []any{msg.ChannelID.String}
	} else {
		scopeWhere = " AND m.sender_id = ? AND m.receiver_id = ?"
		scopeArgs = []any{msg.SenderID, msg.ReceiverID.Int64}
	}
	prevArgs := append([]any{msg.ID}, scopeArgs...)
	prevRow := tx.QueryRow(`SELECT `+messageColumns+` FROM messages m
		WHERE m.is_deleted = 0 AND m.id <> ?`+scopeWhere+`
		ORDER BY m.created_at DESC, m.id DESC LIMIT 1`, prevArgs...)
	previous, err := scanMessage(prevRow)
	if errors.Is(err, sql.ErrNoRows) {
		previous = nil
	} else if err != nil {
		return err
	}

	if _, err := tx.Exec(`UPDATE notifications SET unread_count = unread_count - 1
		WHERE `+baseWhere+` AND unread_count > 0`, baseArgs...); err != nil {
		return err
	}
	idArgs := make([]any, 0, len(affected))
	for _, id := range affected {
		idArgs = append(idArgs, id)
	}
	idPlaceholders := sqlPlaceholders(len(affected))
	if _, err := tx.Exec(`UPDATE notifications SET is_read = 1, unread_slot = NULL
		WHERE id IN (`+idPlaceholders+`) AND unread_count = 0`, idArgs...); err != nil {
		return err
	}
	if previous != nil {
		sender, err := loadUserByID(tx, previous.SenderID)
		if err != nil {
			return err
		}
		username := ""
		if sender != nil {
			username = sender.Username
		}
		preview := messagePreview(previous)
		if preview == "" {
			preview = "вложение"
		}
		text := username + ": " + preview
		updateArgs := append([]any{previous.ID, text, nowStr}, idArgs...)
		updateArgs = append(updateArgs, msg.ID)
		if _, err := tx.Exec(`UPDATE notifications SET related_message_id = ?, message = ?, updated_at = ?
			WHERE id IN (`+idPlaceholders+`) AND related_message_id = ?`, updateArgs...); err != nil {
			return err
		}
	} else {
		updateArgs := append([]any{nowStr}, idArgs...)
		updateArgs = append(updateArgs, msg.ID)
		if _, err := tx.Exec(`UPDATE notifications SET is_read = 1, unread_count = 0,
			unread_slot = NULL, updated_at = ?
			WHERE id IN (`+idPlaceholders+`) AND related_message_id = ?`, updateArgs...); err != nil {
			return err
		}
	}
	return nil
}

func annotateGroupDeleteMessages(q dbQueryer, messages []*dbMessage, viewerID int64, groupHex string) error {
	if len(messages) == 0 {
		return nil
	}
	var ownerID int64
	err := q.QueryRow(`SELECT owner_id FROM groups WHERE id = ?`, groupHex).Scan(&ownerID)
	if errors.Is(err, sql.ErrNoRows) {
		for _, msg := range messages {
			msg.CanDelete = msg.SenderID == viewerID
		}
		return nil
	}
	if err != nil {
		return err
	}
	var role, storedPerms string
	err = q.QueryRow(`SELECT role, permissions FROM group_members WHERE group_id = ? AND user_id = ?`,
		groupHex, viewerID).Scan(&role, &storedPerms)
	if errors.Is(err, sql.ErrNoRows) {
		role = ""
		storedPerms = ""
	} else if err != nil {
		return err
	}
	perms := groupPermissionsFor(ownerID, viewerID, role, storedPerms)
	senderRoles := map[int64]string{}
	for _, msg := range messages {
		if msg.SenderID == viewerID {
			msg.CanDelete = true
			continue
		}
		if !messageHasGroup(msg) {
			msg.CanDelete = false
			continue
		}
		if ownerID == viewerID {
			msg.CanDelete = true
			continue
		}
		if !containsString(perms, "delete_messages") {
			msg.CanDelete = false
			continue
		}
		if msg.SenderID == ownerID {
			msg.CanDelete = false
			continue
		}
		senderRole, ok := senderRoles[msg.SenderID]
		if !ok {
			var foundRole string
			e := q.QueryRow(`SELECT role FROM group_members WHERE group_id = ? AND user_id = ?`,
				groupHex, msg.SenderID).Scan(&foundRole)
			if errors.Is(e, sql.ErrNoRows) {
				foundRole = ""
			} else if e != nil {
				return e
			}
			senderRole = foundRole
			senderRoles[msg.SenderID] = foundRole
		}
		switch senderRole {
		case "owner":
			msg.CanDelete = false
		case "admin":
			msg.CanDelete = containsString(perms, "manage_roles")
		default:
			msg.CanDelete = true
		}
	}
	return nil
}

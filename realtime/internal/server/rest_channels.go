package server

import (
	"database/sql"
	"errors"
	"net/http"
	"strings"

	"github.com/google/uuid"
)

type channelRow struct {
	ID          string
	Name        string
	Description string
	OwnerID     int64
	Avatar      string
	IsPrivate   int64
	InviteToken string
	CreatedAt   string
	UpdatedAt   string
}

type channelMemberRow struct {
	ChannelID string
	UserID    int64
	Role      string
	JoinedAt  string
	User      *dbUser
}

func (h *restHandler) loadChannelOr404(channelHex string) (*channelRow, error) {
	if channelHex == "" {
		return nil, restError(http.StatusNotFound, "not_found", "Канал не найден", nil, nil)
	}
	var channel channelRow
	var avatar sql.NullString
	err := h.store.db.QueryRow(`SELECT id, name, description, owner_id, avatar, is_private,
		invite_token, created_at, updated_at
		FROM channels WHERE id = ? LIMIT 1`, channelHex).
		Scan(&channel.ID, &channel.Name, &channel.Description, &channel.OwnerID, &avatar,
			&channel.IsPrivate, &channel.InviteToken, &channel.CreatedAt, &channel.UpdatedAt)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, restError(http.StatusNotFound, "not_found", "Канал не найден", nil, nil)
	}
	if err != nil {
		return nil, err
	}
	channel.Avatar = avatar.String
	return &channel, nil
}

func (h *restHandler) channelMembership(channelHex string, userID int64) (*channelMemberRow, error) {
	var row channelMemberRow
	err := h.store.db.QueryRow(`SELECT channel_id, user_id, role, joined_at
		FROM channel_members WHERE channel_id = ? AND user_id = ? LIMIT 1`, channelHex, userID).
		Scan(&row.ChannelID, &row.UserID, &row.Role, &row.JoinedAt)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	return &row, nil
}

func requestBaseURL(r *http.Request) string {
	scheme := "http"
	if r.TLS != nil {
		scheme = "https"
	}
	if proto := strings.TrimSpace(strings.Split(r.Header.Get("X-Forwarded-Proto"), ",")[0]); proto == "https" || proto == "http" {
		scheme = strings.ToLower(proto)
	}
	host := strings.TrimSpace(r.Host)
	if host == "" {
		host = "localhost"
	}
	return scheme + "://" + host
}

func channelInviteURL(r *http.Request, channel *channelRow, membership *channelMemberRow) any {
	if r == nil || membership == nil {
		return nil
	}
	if membership.Role != "owner" && membership.Role != "admin" {
		return nil
	}
	return requestBaseURL(r) + "/channel/invite/" + canonicalUUIDFromHex(channel.InviteToken) + "/"
}

func serializeChannel(channel *channelRow, membership *channelMemberRow, unread int64, request *http.Request) map[string]any {
	role := any(nil)
	isSubscribed := false
	if membership != nil {
		role = membership.Role
		isSubscribed = true
	}
	return map[string]any{
		"id":            canonicalUUIDFromHex(channel.ID),
		"name":          channel.Name,
		"description":   channel.Description,
		"owner_id":      channel.OwnerID,
		"avatar_url":    avatarURL(channel.Avatar, "channel"),
		"is_private":    channel.IsPrivate != 0,
		"is_subscribed": isSubscribed,
		"role":          role,
		"unread_count":  unread,
		"invite_url":    channelInviteURL(request, channel, membership),
		"created_at":    dbTimeISOString(channel.CreatedAt),
		"updated_at":    dbTimeISOString(channel.UpdatedAt),
	}
}

func (h *restHandler) channelPayload(ctx *restContext, channel *channelRow, membership *channelMemberRow) (map[string]any, error) {
	unread, err := h.unreadMessageCounts(ctx.userID())
	if err != nil {
		return nil, err
	}
	key := "channel:" + canonicalUUIDFromHex(channel.ID)
	return serializeChannel(channel, membership, unread[key], ctx.request), nil
}

func (h *restHandler) handleChannels(w http.ResponseWriter, ctx *restContext) error {
	switch ctx.request.Method {
	case http.MethodGet:
		return h.handleListChannels(w, ctx)
	case http.MethodPost:
		return h.handleCreateChannel(w, ctx)
	default:
		return restError(http.StatusMethodNotAllowed, "method_not_allowed", "Метод не поддерживается", nil, nil)
	}
}

func (h *restHandler) handleListChannels(w http.ResponseWriter, ctx *restContext) error {
	rows, err := h.store.db.Query(`
		SELECT c.id, c.name, c.description, c.owner_id, c.avatar, c.is_private,
		       c.invite_token, c.created_at, c.updated_at, cm.role, cm.joined_at
		FROM channel_members cm
		JOIN channels c ON c.id = cm.channel_id
		WHERE cm.user_id = ?
		ORDER BY c.name
		LIMIT 100
	`, ctx.userID())
	if err != nil {
		return err
	}
	unread, err := h.unreadMessageCounts(ctx.userID())
	if err != nil {
		rows.Close()
		return err
	}
	subscribed := []map[string]any{}
	subscribedIDs := map[string]struct{}{}
	channels := []*channelRow{}
	memberships := []*channelMemberRow{}
	for rows.Next() {
		var channel channelRow
		var avatar sql.NullString
		var membership channelMemberRow
		if err := rows.Scan(&channel.ID, &channel.Name, &channel.Description, &channel.OwnerID,
			&avatar, &channel.IsPrivate, &channel.InviteToken, &channel.CreatedAt,
			&channel.UpdatedAt, &membership.Role, &membership.JoinedAt); err != nil {
			rows.Close()
			return err
		}
		channel.Avatar = avatar.String
		membership.ChannelID = channel.ID
		membership.UserID = ctx.userID()
		channels = append(channels, &channel)
		memberships = append(memberships, &membership)
		subscribedIDs[channel.ID] = struct{}{}
	}
	if err := rows.Err(); err != nil {
		rows.Close()
		return err
	}
	rows.Close()
	for i, channel := range channels {
		key := "channel:" + canonicalUUIDFromHex(channel.ID)
		subscribed = append(subscribed, serializeChannel(channel, memberships[i], unread[key], ctx.request))
	}

	discoverRows, err := h.store.db.Query(`
		SELECT id, name, description, owner_id, avatar, is_private, invite_token, created_at, updated_at
		FROM channels
		WHERE is_private = 0
		ORDER BY name
		LIMIT 200
	`)
	if err != nil {
		return err
	}
	discover := []map[string]any{}
	for discoverRows.Next() {
		var channel channelRow
		var avatar sql.NullString
		if err := discoverRows.Scan(&channel.ID, &channel.Name, &channel.Description,
			&channel.OwnerID, &avatar, &channel.IsPrivate, &channel.InviteToken,
			&channel.CreatedAt, &channel.UpdatedAt); err != nil {
			discoverRows.Close()
			return err
		}
		channel.Avatar = avatar.String
		if _, ok := subscribedIDs[channel.ID]; ok {
			continue
		}
		discover = append(discover, serializeChannel(&channel, nil, 0, ctx.request))
		if len(discover) >= 100 {
			break
		}
	}
	if err := discoverRows.Err(); err != nil {
		discoverRows.Close()
		return err
	}
	discoverRows.Close()
	writeJSON(w, http.StatusOK, map[string]any{
		"subscribed": subscribed,
		"discover":   discover,
	}, nil)
	return nil
}

func (h *restHandler) handleCreateChannel(w http.ResponseWriter, ctx *restContext) error {
	payload, err := parseJSONBody(ctx.request, true)
	if err != nil {
		return err
	}
	nameRaw, ok := payload["name"].(string)
	if !ok {
		return validationErr("name должен быть строкой", "name")
	}
	descriptionRaw := ""
	if raw, exists := payload["description"]; exists && raw != nil {
		value, isString := raw.(string)
		if !isString {
			return validationErr("description должен быть строкой", "description")
		}
		descriptionRaw = value
	}
	isPrivate, err := payloadBool(payload, "is_private", false)
	if err != nil {
		return err
	}
	name, err := normalizeConversationName(nameRaw)
	if err != nil {
		return err
	}
	description, err := normalizeDescriptionField(descriptionRaw)
	if err != nil {
		return err
	}
	var owned int64
	if err := h.store.db.QueryRow(`SELECT COUNT(*) FROM channels WHERE owner_id = ?`, ctx.userID()).Scan(&owned); err != nil {
		return err
	}
	if owned >= maxChannelsPerUser {
		return restError(http.StatusConflict, "channel_limit_reached",
			"Достигнут лимит каналов (50)", nil, nil)
	}
	now := formatDBTime(ctx.now.UTC())
	idHex := strings.ReplaceAll(uuid.NewString(), "-", "")
	inviteHex := strings.ReplaceAll(uuid.NewString(), "-", "")
	privateValue := 0
	if isPrivate {
		privateValue = 1
	}
	tx, err := h.store.db.BeginTx(ctx.request.Context(), nil)
	if err != nil {
		return err
	}
	defer func() { _ = tx.Rollback() }()
	if _, err := tx.Exec(`INSERT INTO channels
		(id, name, description, is_private, created_at, updated_at, owner_id, invite_token, avatar)
		VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL)`,
		idHex, name, description, privateValue, now, now, ctx.userID(), inviteHex); err != nil {
		return err
	}
	if _, err := tx.Exec(`INSERT INTO channel_members (channel_id, user_id, role, joined_at)
		VALUES (?, ?, 'owner', ?)`, idHex, ctx.userID(), now); err != nil {
		return err
	}
	if err := tx.Commit(); err != nil {
		return err
	}
	channel := &channelRow{ID: idHex, Name: name, Description: description,
		OwnerID: ctx.userID(), IsPrivate: int64(privateValue), InviteToken: inviteHex,
		CreatedAt: now, UpdatedAt: now}
	membership := &channelMemberRow{ChannelID: idHex, UserID: ctx.userID(), Role: "owner", JoinedAt: now}
	body, err := h.channelPayload(ctx, channel, membership)
	if err != nil {
		return err
	}
	writeJSON(w, http.StatusCreated, map[string]any{"channel": body}, nil)
	return nil
}

func (h *restHandler) handleChannelDetail(w http.ResponseWriter, ctx *restContext) error {
	channelHex := uuidParamHex(ctx.param)
	channel, err := h.loadChannelOr404(channelHex)
	if err != nil {
		return err
	}
	membership, err := h.channelMembership(channelHex, ctx.userID())
	if err != nil {
		return err
	}
	switch ctx.request.Method {
	case http.MethodGet:
		if channel.IsPrivate != 0 && membership == nil {
			return restError(http.StatusForbidden, "forbidden", "Вы не участник приватного канала", nil, nil)
		}
		body, err := h.channelPayload(ctx, channel, membership)
		if err != nil {
			return err
		}
		writeJSON(w, http.StatusOK, map[string]any{"channel": body}, nil)
		return nil
	case http.MethodPatch:
		if membership == nil || (membership.Role != "owner" && membership.Role != "admin") {
			return restError(http.StatusForbidden, "forbidden", "Нет прав на изменение канала", nil, nil)
		}
		return h.handleUpdateChannel(w, ctx, channel, membership)
	case http.MethodDelete:
		if channel.OwnerID != ctx.userID() {
			return restError(http.StatusForbidden, "forbidden", "Удалить канал может только владелец", nil, nil)
		}
		if err := h.deleteChannelCascade(ctx, channelHex); err != nil {
			return err
		}
		writeJSON(w, http.StatusOK, map[string]any{
			"deleted": true,
			"id":      canonicalUUIDFromHex(channelHex),
		}, nil)
		return nil
	default:
		return restError(http.StatusMethodNotAllowed, "method_not_allowed", "Метод не поддерживается", nil, nil)
	}
}

func (h *restHandler) handleUpdateChannel(w http.ResponseWriter, ctx *restContext, channel *channelRow, membership *channelMemberRow) error {
	payload, err := parseJSONBody(ctx.request, true)
	if err != nil {
		return err
	}
	sets := []string{}
	args := []any{}
	if raw, ok := payload["name"]; ok {
		name, err := payloadString(raw, "name")
		if err != nil {
			return err
		}
		normalized, err := normalizeConversationName(name)
		if err != nil {
			return err
		}
		channel.Name = normalized
		sets = append(sets, "name = ?")
		args = append(args, normalized)
	}
	if raw, ok := payload["description"]; ok {
		if raw == nil {
			raw = ""
		}
		description, err := payloadString(raw, "description")
		if err != nil {
			return err
		}
		normalized, err := normalizeDescriptionField(description)
		if err != nil {
			return err
		}
		channel.Description = normalized
		sets = append(sets, "description = ?")
		args = append(args, normalized)
	}
	if _, ok := payload["is_private"]; ok {
		isPrivate, err := payloadBool(payload, "is_private", false)
		if err != nil {
			return err
		}
		if isPrivate {
			channel.IsPrivate = 1
		} else {
			channel.IsPrivate = 0
		}
		sets = append(sets, "is_private = ?")
		args = append(args, channel.IsPrivate)
	}
	removeAvatar, err := payloadBool(payload, "remove_avatar", false)
	if err != nil {
		return err
	}
	oldAvatar := channel.Avatar
	if removeAvatar && strings.TrimSpace(channel.Avatar) != "" {
		channel.Avatar = ""
		sets = append(sets, "avatar = NULL")
	}
	if len(sets) == 0 {
		now := formatDBTime(ctx.now.UTC())
		if _, err := h.store.db.Exec(`UPDATE channels SET updated_at = ? WHERE id = ?`, now, channel.ID); err != nil {
			return err
		}
		channel.UpdatedAt = now
	} else {
		now := formatDBTime(ctx.now.UTC())
		sets = append(sets, "updated_at = ?")
		args = append(args, now, channel.ID)
		if _, err := h.store.db.Exec(`UPDATE channels SET `+strings.Join(sets, ", ")+` WHERE id = ?`, args...); err != nil {
			return err
		}
		channel.UpdatedAt = now
		if removeAvatar && oldAvatar != "" {
			h.deleteMediaFile(oldAvatar)
		}
	}
	body, err := h.channelPayload(ctx, channel, membership)
	if err != nil {
		return err
	}
	writeJSON(w, http.StatusOK, map[string]any{"channel": body}, nil)
	return nil
}

func (h *restHandler) handleChannelAvatar(w http.ResponseWriter, ctx *restContext) error {
	// Django проверяет наличие/формат файла до загрузки канала и прав.
	data, extension, err := h.parseAvatarUpload(ctx)
	if err != nil {
		return err
	}
	channelHex := uuidParamHex(ctx.param)
	channel, err := h.loadChannelOr404(channelHex)
	if err != nil {
		return err
	}
	membership, err := h.channelMembership(channelHex, ctx.userID())
	if err != nil {
		return err
	}
	if membership == nil || (membership.Role != "owner" && membership.Role != "admin") {
		return restError(http.StatusForbidden, "forbidden", "Нет прав на изменение канала", nil, nil)
	}
	rel, err := h.storeAvatar("channel_avatars", data, extension)
	if err != nil {
		return err
	}
	old := channel.Avatar
	now := formatDBTime(ctx.now.UTC())
	if _, err := h.store.db.Exec(`UPDATE channels SET avatar = ?, updated_at = ? WHERE id = ?`,
		rel, now, channel.ID); err != nil {
		h.deleteMediaFile(rel)
		return err
	}
	if old != "" && old != rel {
		h.deleteMediaFile(old)
	}
	channel.Avatar = rel
	channel.UpdatedAt = now
	body, err := h.channelPayload(ctx, channel, membership)
	if err != nil {
		return err
	}
	writeJSON(w, http.StatusOK, map[string]any{"channel": body}, nil)
	return nil
}

func (h *restHandler) joinChannelTx(ctx *restContext, channel *channelRow, existing *channelMemberRow) (map[string]any, error) {
	if existing != nil {
		body, err := h.channelPayload(ctx, channel, existing)
		if err != nil {
			return nil, err
		}
		return map[string]any{"joined": false, "channel": body}, nil
	}
	now := formatDBTime(ctx.now.UTC())
	if _, err := h.store.db.Exec(`INSERT INTO channel_members (channel_id, user_id, role, joined_at)
		VALUES (?, ?, 'subscriber', ?)`, channel.ID, ctx.userID(), now); err != nil {
		if isUniqueViolation(err) {
			membership, lookupErr := h.channelMembership(channel.ID, ctx.userID())
			if lookupErr != nil {
				return nil, lookupErr
			}
			body, bodyErr := h.channelPayload(ctx, channel, membership)
			if bodyErr != nil {
				return nil, bodyErr
			}
			return map[string]any{"joined": false, "channel": body}, nil
		}
		return nil, err
	}
	membership := &channelMemberRow{ChannelID: channel.ID, UserID: ctx.userID(), Role: "subscriber", JoinedAt: now}
	body, err := h.channelPayload(ctx, channel, membership)
	if err != nil {
		return nil, err
	}
	return map[string]any{"joined": true, "channel": body}, nil
}

func (h *restHandler) handleChannelJoin(w http.ResponseWriter, ctx *restContext) error {
	channelHex := uuidParamHex(ctx.param)
	channel, err := h.loadChannelOr404(channelHex)
	if err != nil {
		return err
	}
	if channel.IsPrivate != 0 {
		return restError(http.StatusForbidden, "invite_required", "Это приватный канал - нужно приглашение", nil, nil)
	}
	existing, err := h.channelMembership(channelHex, ctx.userID())
	if err != nil {
		return err
	}
	body, err := h.joinChannelTx(ctx, channel, existing)
	if err != nil {
		return err
	}
	writeJSON(w, http.StatusOK, body, nil)
	return nil
}

func (h *restHandler) handleChannelJoinByInvite(w http.ResponseWriter, ctx *restContext) error {
	tokenHex := uuidParamHex(ctx.param)
	if tokenHex == "" {
		return restError(http.StatusNotFound, "not_found", "Приглашение не найдено", nil, nil)
	}
	var channelHex string
	err := h.store.db.QueryRow(`SELECT id FROM channels WHERE invite_token = ? LIMIT 1`, tokenHex).Scan(&channelHex)
	if errors.Is(err, sql.ErrNoRows) {
		// На случай если токен сохранён в каноническом виде.
		err = h.store.db.QueryRow(`SELECT id FROM channels WHERE invite_token = ? LIMIT 1`,
			canonicalUUIDFromHex(tokenHex)).Scan(&channelHex)
	}
	if errors.Is(err, sql.ErrNoRows) {
		return restError(http.StatusNotFound, "not_found", "Приглашение не найдено", nil, nil)
	}
	if err != nil {
		return err
	}
	channel, err := h.loadChannelOr404(channelHex)
	if err != nil {
		return err
	}
	existing, err := h.channelMembership(channel.ID, ctx.userID())
	if err != nil {
		return err
	}
	body, err := h.joinChannelTx(ctx, channel, existing)
	if err != nil {
		return err
	}
	writeJSON(w, http.StatusOK, body, nil)
	return nil
}

func (h *restHandler) handleChannelLeave(w http.ResponseWriter, ctx *restContext) error {
	channelHex := uuidParamHex(ctx.param)
	channel, err := h.loadChannelOr404(channelHex)
	if err != nil {
		return err
	}
	if channel.OwnerID == ctx.userID() {
		return validationErr("Владелец не может покинуть канал", "channel_id")
	}
	membership, err := h.channelMembership(channelHex, ctx.userID())
	if err != nil {
		return err
	}
	if membership != nil {
		tx, err := h.store.db.BeginTx(ctx.request.Context(), nil)
		if err != nil {
			return err
		}
		defer func() { _ = tx.Rollback() }()
		if _, err := tx.Exec(`UPDATE notifications SET is_read = 1, unread_slot = NULL
			WHERE user_id = ? AND conversation_key = ? AND is_read = 0`,
			ctx.userID(), "channel:"+canonicalUUIDFromHex(channel.ID)); err != nil {
			return err
		}
		if _, err := tx.Exec(`DELETE FROM channel_members WHERE channel_id = ? AND user_id = ?`,
			channel.ID, ctx.userID()); err != nil {
			return err
		}
		if err := tx.Commit(); err != nil {
			return err
		}
	}
	writeJSON(w, http.StatusOK, map[string]any{
		"left":       true,
		"channel_id": canonicalUUIDFromHex(channel.ID),
	}, nil)
	return nil
}

func (h *restHandler) handleChannelInviteRegenerate(w http.ResponseWriter, ctx *restContext) error {
	channelHex := uuidParamHex(ctx.param)
	channel, err := h.loadChannelOr404(channelHex)
	if err != nil {
		return err
	}
	if channel.OwnerID != ctx.userID() {
		return restError(http.StatusForbidden, "forbidden", "Перевыпустить приглашение может только владелец", nil, nil)
	}
	inviteHex := strings.ReplaceAll(uuid.NewString(), "-", "")
	now := formatDBTime(ctx.now.UTC())
	if _, err := h.store.db.Exec(`UPDATE channels SET invite_token = ?, updated_at = ? WHERE id = ?`, inviteHex, now, channel.ID); err != nil {
		return err
	}
	channel.InviteToken = inviteHex
	channel.UpdatedAt = now
	membership, err := h.channelMembership(channel.ID, ctx.userID())
	if err != nil {
		return err
	}
	body, err := h.channelPayload(ctx, channel, membership)
	if err != nil {
		return err
	}
	writeJSON(w, http.StatusOK, map[string]any{"channel": body}, nil)
	return nil
}

func (h *restHandler) handleChannelMembers(w http.ResponseWriter, ctx *restContext) error {
	channelHex := uuidParamHex(ctx.param)
	channel, err := h.loadChannelOr404(channelHex)
	if err != nil {
		return err
	}
	membership, err := h.channelMembership(channelHex, ctx.userID())
	if err != nil {
		return err
	}
	if channel.IsPrivate != 0 && membership == nil {
		return restError(http.StatusForbidden, "forbidden", "Вы не участник приватного канала", nil, nil)
	}
	rows, err := h.store.db.Query(`SELECT cm.channel_id, cm.user_id, cm.role, cm.joined_at
		FROM channel_members cm
		JOIN users u ON u.id = cm.user_id
		WHERE cm.channel_id = ?
		ORDER BY cm.role DESC, u.username ASC`, channelHex)
	if err != nil {
		return err
	}
	members := []*channelMemberRow{}
	ids := map[int64]struct{}{}
	for rows.Next() {
		row := &channelMemberRow{}
		if err := rows.Scan(&row.ChannelID, &row.UserID, &row.Role, &row.JoinedAt); err != nil {
			rows.Close()
			return err
		}
		members = append(members, row)
		ids[row.UserID] = struct{}{}
	}
	if err := rows.Err(); err != nil {
		rows.Close()
		return err
	}
	rows.Close()
	users, err := loadUsersByIDs(h.store.db, ids)
	if err != nil {
		return err
	}
	out := make([]map[string]any, 0, len(members))
	for _, row := range members {
		user := users[row.UserID]
		if user == nil {
			continue
		}
		out = append(out, map[string]any{
			"user":      serializeUserBrief(user),
			"role":      row.Role,
			"joined_at": dbTimeISOString(row.JoinedAt),
			"is_self":   row.UserID == ctx.userID(),
		})
	}
	writeJSON(w, http.StatusOK, map[string]any{"members": out}, nil)
	return nil
}

func (h *restHandler) deleteChannelCascade(ctx *restContext, channelHex string) error {
	tx, err := h.store.db.BeginTx(ctx.request.Context(), nil)
	if err != nil {
		return err
	}
	defer func() { _ = tx.Rollback() }()
	if err := deleteConversationMessagesTx(tx, "channel_id", channelHex); err != nil {
		return err
	}
	if _, err := tx.Exec(`DELETE FROM channel_members WHERE channel_id = ?`, channelHex); err != nil {
		return err
	}
	if _, err := tx.Exec(`DELETE FROM channels WHERE id = ?`, channelHex); err != nil {
		return err
	}
	if _, err := tx.Exec(`UPDATE notifications SET is_read = 1, unread_slot = NULL
		WHERE conversation_key = ? AND is_read = 0`, "channel:"+canonicalUUIDFromHex(channelHex)); err != nil {
		return err
	}
	return tx.Commit()
}

func (h *restHandler) handleChannelPost(w http.ResponseWriter, ctx *restContext) error {
	channelHex := uuidParamHex(ctx.param)
	if channelHex == "" {
		return restError(http.StatusNotFound, "not_found", "Канал не найден", nil, nil)
	}
	return h.handleSendMessageWithConversation(w, ctx, "channel:"+canonicalUUIDFromHex(channelHex))
}

package server

import (
	"database/sql"
	"encoding/json"
	"errors"
	"net/http"
	"sort"
	"strings"
	"time"
	"unicode/utf8"
)

var groupPermissionKeys = []string{
	"add_members", "delete_messages", "edit_group",
	"manage_roles", "mute_members", "remove_members",
}

func (h *restHandler) handleMe(w http.ResponseWriter, ctx *restContext) error {
	q := h.store.db
	if ctx.identity.IsBot {
		bot, err := loadUserByID(q, ctx.userID())
		if err != nil {
			return err
		}
		if bot == nil {
			return restError(http.StatusUnauthorized, "invalid_token", "Неверный или отсутствующий ключ бота", map[string]any{}, nil)
		}
		var owner any
		if bot.BotOwnerID.Valid {
			ownerUser, err := loadUserByID(q, bot.BotOwnerID.Int64)
			if err != nil {
				return err
			}
			if ownerUser != nil {
				owner = serializeUser(ownerUser, ctx.now)
			}
		}
		writeJSON(w, http.StatusOK, map[string]any{
			"bot":   serializeBot(bot),
			"owner": owner,
			"auth": map[string]any{
				"kind":      "bot",
				"scopes":    []string{"openapi"},
				"device_id": nil,
			},
		}, nil)
		return nil
	}
	user, err := loadUserByID(q, ctx.userID())
	if err != nil {
		return err
	}
	if user == nil {
		return restError(http.StatusUnauthorized, "invalid_token", "Неверный или отсутствующий токен устройства", map[string]any{}, nil)
	}
	scopes := append([]string{}, ctx.identity.Scopes...)
	sort.Strings(scopes)
	writeJSON(w, http.StatusOK, map[string]any{
		"user": serializeUser(user, ctx.now),
		"auth": map[string]any{
			"kind":      "device",
			"scopes":    scopes,
			"device_id": ctx.identity.DeviceID,
		},
	}, nil)
	return nil
}

func (h *restHandler) handleSearchUsers(w http.ResponseWriter, ctx *restContext) error {
	q := strings.TrimSpace(queryLast(ctx.request, "q"))
	if utf8.RuneCountInString(q) > 100 {
		runes := []rune(q)
		q = string(runes[:100])
	}
	lowerQ := strings.ToLower(q)
	rows, err := h.store.db.Query(`
		SELECT `+userColumns+`
		FROM users u
		WHERE u.is_active = 1 AND u.banned_at IS NULL AND u.id <> ?
		ORDER BY u.username
	`, ctx.userID())
	if err != nil {
		return err
	}
	defer rows.Close()
	users := make([]map[string]any, 0, 10)
	for rows.Next() {
		user, err := scanUser(rows)
		if err != nil {
			return err
		}
		if lowerQ != "" {
			if !strings.Contains(strings.ToLower(user.Username), lowerQ) &&
				!strings.Contains(strings.ToLower(user.Nick), lowerQ) {
				continue
			}
		}
		users = append(users, serializeUser(user, ctx.now))
		if len(users) >= 50 {
			break
		}
	}
	if err := rows.Err(); err != nil {
		return err
	}
	writeJSON(w, http.StatusOK, map[string]any{"users": users}, nil)
	return nil
}

func groupPermissionsFor(ownerID, userID int64, role string, storedPermissions string) []string {
	if ownerID == userID || role == "owner" {
		out := append([]string{}, groupPermissionKeys...)
		sort.Strings(out)
		return out
	}
	if role != "admin" {
		return []string{}
	}
	var granted []string
	if strings.TrimSpace(storedPermissions) != "" {
		_ = json.Unmarshal([]byte(storedPermissions), &granted)
	}
	allowed := map[string]struct{}{}
	for _, key := range groupPermissionKeys {
		allowed[key] = struct{}{}
	}
	out := []string{}
	for _, value := range granted {
		if _, ok := allowed[value]; ok {
			out = append(out, value)
		}
	}
	return sortedUnique(out)
}

type conversationListEntry struct {
	item      map[string]any
	hasLastAt bool
	lastAt    time.Time
	title     string
}

func (h *restHandler) unreadMessageCounts(userID int64) (map[string]int64, error) {
	out := map[string]int64{}
	rows, err := h.store.db.Query(`
		SELECT conversation_key, COALESCE(SUM(unread_count), 0)
		FROM notifications
		WHERE user_id = ? AND notification_type = 'message' AND is_read = 0
		GROUP BY conversation_key
	`, userID)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	for rows.Next() {
		var key string
		var total int64
		if err := rows.Scan(&key, &total); err != nil {
			return nil, err
		}
		if key != "" {
			out[key] = total
		}
	}
	return out, rows.Err()
}

func (h *restHandler) latestGroupMessage(loader *restLoader, groupID string) (*dbMessage, error) {
	row := loader.q.QueryRow(`SELECT `+messageColumns+` FROM messages m
		WHERE m.group_id = ? AND m.is_deleted = 0
		ORDER BY m.created_at DESC, m.id DESC LIMIT 1`, groupID)
	msg, err := scanMessage(row)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	if err := loader.hydrate(msg); err != nil {
		return nil, err
	}
	return msg, nil
}

func (h *restHandler) latestChannelMessage(loader *restLoader, channelID string) (*dbMessage, error) {
	row := loader.q.QueryRow(`SELECT `+messageColumns+` FROM messages m
		WHERE m.channel_id = ? AND m.is_deleted = 0
		ORDER BY m.created_at DESC, m.id DESC LIMIT 1`, channelID)
	msg, err := scanMessage(row)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	if err := loader.hydrate(msg); err != nil {
		return nil, err
	}
	return msg, nil
}

func latestMessageMeta(last *dbMessage) (any, string, any) {
	if last == nil {
		return nil, "", nil
	}
	var at any
	if ts, ok := parseDBTime(last.CreatedAt); ok {
		at = isoUTC(ts)
	}
	return canonicalMessageID(last), messagePreview(last), at
}

func (h *restHandler) handleConversations(w http.ResponseWriter, ctx *restContext) error {
	q := h.store.db
	loader := newRestLoader(q)
	activeKey := queryLast(ctx.request, "active_conversation_key")
	unread, err := h.unreadMessageCounts(ctx.userID())
	if err != nil {
		return err
	}
	entries := []conversationListEntry{}
	addItem := func(item map[string]any, last *dbMessage) {
		entry := conversationListEntry{item: item, title: item["title"].(string)}
		if last != nil {
			if ts, ok := parseDBTime(last.CreatedAt); ok {
				entry.hasLastAt = true
				entry.lastAt = ts
			}
		}
		entries = append(entries, entry)
	}
	buildItem := func(kind string, targetID string, key, title, avatar string,
		peer *dbUser, role any, permissions []string, last *dbMessage) map[string]any {
		lastID, lastPreview, lastAt := latestMessageMeta(last)
		if permissions == nil {
			permissions = []string{}
		}
		var directPeer any
		if peer != nil {
			directPeer = serializeUserBrief(peer)
		}
		return map[string]any{
			"conversation_key":     key,
			"kind":                 kind,
			"id":                   targetID,
			"title":                title,
			"avatar_url":           avatar,
			"direct_peer":          directPeer,
			"role":                 role,
			"permissions":          permissions,
			"unread_count":         unread[key],
			"last_message_id":      lastID,
			"last_message_preview": lastPreview,
			"last_message_at":      lastAt,
			"is_active":            activeKey != "" && activeKey == key,
		}
	}

	// Личные чаты из индекса последнего сообщения.
	rows, err := q.Query(`
		SELECT dc.user_low_id, dc.user_high_id, dc.last_message_id
		FROM direct_conversations dc
		WHERE (dc.user_low_id = ? OR dc.user_high_id = ?)
		  AND dc.last_message_id IS NOT NULL AND dc.last_at IS NOT NULL
		ORDER BY dc.last_at DESC, dc.last_message_id DESC
		LIMIT 100
	`, ctx.userID(), ctx.userID())
	if err != nil {
		return err
	}
	type directRow struct {
		low, high int64
		lastMsgID string
	}
	directRows := []directRow{}
	for rows.Next() {
		var row directRow
		var lastID sql.NullString
		if err := rows.Scan(&row.low, &row.high, &lastID); err != nil {
			rows.Close()
			return err
		}
		row.lastMsgID = lastID.String
		directRows = append(directRows, row)
	}
	if err := rows.Err(); err != nil {
		rows.Close()
		return err
	}
	rows.Close()
	for _, row := range directRows {
		peerID := row.high
		if row.low != ctx.userID() {
			peerID = row.low
		}
		peer, err := loader.user(peerID)
		if err != nil {
			return err
		}
		if peer == nil {
			continue
		}
		last, err := loader.reply(row.lastMsgID)
		if err != nil {
			return err
		}
		if last == nil {
			continue
		}
		key := "direct:" + int64String(peer.ID)
		item := buildItem("direct", int64String(peer.ID), key,
			peer.displayName(), avatarURL(peer.Avatar, "user"), peer, nil, nil, last)
		addItem(item, last)
	}

	// Группы, где пользователь состоит.
	groupRows, err := q.Query(`
		SELECT g.id, g.name, g.owner_id, g.avatar, gm.role, gm.permissions
		FROM group_members gm
		JOIN groups g ON g.id = gm.group_id
		WHERE gm.user_id = ?
		ORDER BY g.name
		LIMIT 100
	`, ctx.userID())
	if err != nil {
		return err
	}
	type groupRow struct {
		id, name, avatar, role, permissions string
		ownerID                             int64
	}
	groupList := []groupRow{}
	for groupRows.Next() {
		var row groupRow
		var avatar, permissions sql.NullString
		if err := groupRows.Scan(&row.id, &row.name, &row.ownerID, &avatar, &row.role, &permissions); err != nil {
			groupRows.Close()
			return err
		}
		row.avatar = avatar.String
		row.permissions = permissions.String
		groupList = append(groupList, row)
	}
	if err := groupRows.Err(); err != nil {
		groupRows.Close()
		return err
	}
	groupRows.Close()
	for _, row := range groupList {
		groupID := canonicalUUIDFromHex(row.id)
		last, err := h.latestGroupMessage(loader, row.id)
		if err != nil {
			return err
		}
		key := "group:" + groupID
		perms := groupPermissionsFor(row.ownerID, ctx.userID(), row.role, row.permissions)
		item := buildItem("group", groupID, key, row.name,
			avatarURL(row.avatar, "group"), nil, row.role, perms, last)
		addItem(item, last)
	}

	// Каналы, на которые пользователь подписан.
	channelRows, err := q.Query(`
		SELECT c.id, c.name, c.avatar, cm.role
		FROM channel_members cm
		JOIN channels c ON c.id = cm.channel_id
		WHERE cm.user_id = ?
		ORDER BY c.name
		LIMIT 100
	`, ctx.userID())
	if err != nil {
		return err
	}
	type channelRow struct {
		id, name, avatar, role string
	}
	channelList := []channelRow{}
	for channelRows.Next() {
		var row channelRow
		var avatar sql.NullString
		if err := channelRows.Scan(&row.id, &row.name, &avatar, &row.role); err != nil {
			channelRows.Close()
			return err
		}
		row.avatar = avatar.String
		channelList = append(channelList, row)
	}
	if err := channelRows.Err(); err != nil {
		channelRows.Close()
		return err
	}
	channelRows.Close()
	for _, row := range channelList {
		channelID := canonicalUUIDFromHex(row.id)
		last, err := h.latestChannelMessage(loader, row.id)
		if err != nil {
			return err
		}
		key := "channel:" + channelID
		item := buildItem("channel", channelID, key, row.name,
			avatarURL(row.avatar, "channel"), nil, row.role, nil, last)
		addItem(item, last)
	}

	sort.SliceStable(entries, func(i, j int) bool {
		a, b := entries[i], entries[j]
		if a.hasLastAt != b.hasLastAt {
			return a.hasLastAt
		}
		if a.hasLastAt && !a.lastAt.Equal(b.lastAt) {
			return a.lastAt.After(b.lastAt)
		}
		return strings.ToLower(a.title) > strings.ToLower(b.title)
	})
	items := make([]map[string]any, 0, len(entries))
	var unreadTotal int64
	for _, entry := range entries {
		items = append(items, entry.item)
		unreadTotal += entry.item["unread_count"].(int64)
	}
	writeJSON(w, http.StatusOK, map[string]any{
		"items":        items,
		"unread_total": unreadTotal,
	}, nil)
	return nil
}

func int64String(v int64) string {
	return strconvFormatInt(v)
}

func strconvFormatInt(v int64) string {
	if v == 0 {
		return "0"
	}
	neg := v < 0
	if neg {
		v = -v
	}
	var buf [24]byte
	i := len(buf)
	for v > 0 {
		i--
		buf[i] = byte('0' + v%10)
		v /= 10
	}
	if neg {
		i--
		buf[i] = '-'
	}
	return string(buf[i:])
}

func (h *restHandler) handlePollNotifications(w http.ResponseWriter, ctx *restContext) error {
	cursorNow := ctx.now
	var since *time.Time
	if raw := queryLast(ctx.request, "since"); raw != "" {
		parsed, naive, err := parseDateTimeAny(raw)
		if err != nil {
			return restError(http.StatusBadRequest, "invalid_cursor",
				"since должен быть ISO-8601 датой-временем",
				map[string]any{"field": "since"}, nil)
		}
		if naive {
			parsed = parsed.UTC()
		} else {
			parsed = parsed.UTC()
		}
		since = &parsed
	}
	events := []map[string]any{}
	if since != nil {
		rows, err := h.store.db.Query(`
			SELECT n.id, n.notification_type, n.title, n.message, n.url,
			       n.is_read, n.created_at, n.updated_at, n.conversation_key,
			       n.unread_count, n.user_id, n.related_message_id, n.unread_slot
			FROM notifications n
			WHERE n.user_id = ? AND n.is_read = 0
			  AND n.updated_at > ? AND n.updated_at <= ?
			ORDER BY n.updated_at DESC
			LIMIT 20
		`, ctx.userID(), formatDBTime(*since), formatDBTime(cursorNow))
		if err != nil {
			return err
		}
		notes := []notificationRow{}
		for rows.Next() {
			var note notificationRow
			var createdAt, updatedAt, key sql.NullString
			if err := rows.Scan(&note.ID, &note.Type, &note.Title, &note.Message,
				&note.URL, &note.IsRead, &createdAt, &updatedAt, &key,
				&note.UnreadCount, &note.UserID, &note.RelatedMsgID, &note.UnreadSlot); err != nil {
				rows.Close()
				return err
			}
			note.CreatedAt = createdAt.String
			note.UpdatedAt = updatedAt.String
			note.Key = key.String
			notes = append(notes, note)
		}
		if err := rows.Err(); err != nil {
			rows.Close()
			return err
		}
		rows.Close()
		for _, group := range groupNotifications(notes) {
			events = append(events, serializeNotificationGroup(group))
		}
	}
	summary, err := unreadSummary(h.store.db, ctx.userID())
	if err != nil {
		return err
	}
	writeJSON(w, http.StatusOK, map[string]any{
		"events":                     events,
		"cursor":                     isoUTC(cursorNow),
		"unread_messages_count":      summary["direct"],
		"unread_groups_count":        summary["groups"],
		"unread_channels_count":      summary["channels"],
		"unread_notifications_count": summary["notifications"],
	}, nil)
	return nil
}

func unreadSummary(q dbQueryer, userID int64) (map[string]int64, error) {
	rows, err := q.Query(`
		SELECT conversation_key, notification_type, unread_count
		FROM notifications
		WHERE user_id = ? AND is_read = 0
	`, userID)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var direct, groups, channels, individual int64
	keyed := map[string]struct{}{}
	for rows.Next() {
		var key, noteType sql.NullString
		var count int64
		if err := rows.Scan(&key, &noteType, &count); err != nil {
			return nil, err
		}
		k := key.String
		if k == "" {
			individual++
		} else {
			keyed[k] = struct{}{}
		}
		if noteType.String != "message" {
			continue
		}
		switch {
		case strings.HasPrefix(k, "direct:"):
			direct += count
		case strings.HasPrefix(k, "group:"):
			groups += count
		case strings.HasPrefix(k, "channel:"):
			channels += count
		}
	}
	if err := rows.Err(); err != nil {
		return nil, err
	}
	return map[string]int64{
		"direct":        direct,
		"groups":        groups,
		"channels":      channels,
		"notifications": int64(len(keyed)) + individual,
	}, nil
}

func (h *restHandler) handleReadAllNotifications(w http.ResponseWriter, ctx *restContext) error {
	now := ctx.now
	tx, err := h.store.db.BeginTx(ctx.request.Context(), nil)
	if err != nil {
		return err
	}
	defer func() { _ = tx.Rollback() }()
	resNotes, err := tx.Exec(`
		UPDATE notifications
		SET is_read = 1, unread_slot = NULL, updated_at = ?
		WHERE user_id = ? AND is_read = 0
	`, formatDBTime(now), ctx.userID())
	if err != nil {
		return err
	}
	notesUpdated, _ := resNotes.RowsAffected()
	resMessages, err := tx.Exec(`
		UPDATE messages
		SET is_read = 1
		WHERE receiver_id = ? AND is_read = 0 AND is_deleted = 0
	`, ctx.userID())
	if err != nil {
		return err
	}
	messagesUpdated, _ := resMessages.RowsAffected()
	if err := tx.Commit(); err != nil {
		return err
	}
	writeJSON(w, http.StatusOK, map[string]any{
		"notifications_updated": notesUpdated,
		"messages_updated":      messagesUpdated,
		"cursor":                isoUTC(now),
	}, nil)
	return nil
}

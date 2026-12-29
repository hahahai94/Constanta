package server

import (
	"database/sql"
	"encoding/json"
	"errors"
	"io"
	"mime/multipart"
	"net/http"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"unicode/utf8"

	"github.com/google/uuid"
)

const (
	maxGroupsPerUser       = 50
	maxChannelsPerUser     = 50
	maxGroupMembers        = 500
	maxDescriptionLength   = 1000
	maxConversationNameLen = 100
)

func uuidParamHex(raw string) string {
	cleaned := strings.ReplaceAll(strings.ToLower(strings.TrimSpace(raw)), "-", "")
	if len(cleaned) != 32 {
		return ""
	}
	if strings.Trim(cleaned, "0123456789abcdef") != "" {
		return ""
	}
	return cleaned
}

func normalizeConversationName(raw string) (string, error) {
	name := strings.TrimSpace(raw)
	if name == "" {
		return "", validationErr("Название не может быть пустым", "name")
	}
	if utf8.RuneCountInString(name) > maxConversationNameLen {
		return "", validationErr("Название не может быть длиннее 100 символов", "name")
	}
	return name, nil
}

func normalizeDescriptionField(raw string) (string, error) {
	description := strings.TrimSpace(raw)
	if utf8.RuneCountInString(description) > maxDescriptionLength {
		return "", validationErr("Описание не может превышать 1000 символов", "description")
	}
	return description, nil
}

func payloadBool(payload map[string]any, field string, fallback bool) (bool, error) {
	raw, ok := payload[field]
	if !ok {
		return fallback, nil
	}
	value, ok := raw.(bool)
	if !ok {
		return false, validationErr(field+" должен быть boolean", field)
	}
	return value, nil
}

func payloadString(raw any, field string) (string, error) {
	value, ok := raw.(string)
	if !ok {
		return "", validationErr(field+" должен быть строкой", field)
	}
	return value, nil
}

func (h *restHandler) mediaRootAbs() string {
	rootRaw := h.cfg.MediaRoot
	if strings.TrimSpace(rootRaw) == "" {
		rootRaw = resolveMediaRoot()
	}
	rootAbs, err := filepath.Abs(rootRaw)
	if err != nil {
		return rootRaw
	}
	return rootAbs
}

func (h *restHandler) deleteMediaFile(rel string) {
	if strings.TrimSpace(rel) == "" {
		return
	}
	pathValue := filepath.FromSlash(strings.ReplaceAll(rel, "\\", "/"))
	if !filepath.IsAbs(pathValue) {
		pathValue = filepath.Join(h.mediaRootAbs(), pathValue)
	}
	if err := os.Remove(pathValue); err != nil && !errors.Is(err, os.ErrNotExist) {
		h.logger.Printf("rest: delete media %s: %v", rel, err)
	}
}

func (h *restHandler) readAvatarFile(file *multipart.FileHeader) ([]byte, string, error) {
	handle, err := file.Open()
	if err != nil {
		return nil, "", err
	}
	defer handle.Close()
	limit := h.cfg.MaxUploadBytes
	if limit <= 0 {
		limit = 10 * 1024 * 1024
	}
	data, err := io.ReadAll(io.LimitReader(handle, limit+1))
	if err != nil {
		return nil, "", err
	}
	if int64(len(data)) > limit {
		return nil, "", uploadErr("Файл слишком большой")
	}
	format, err := validateImageBytes(data, maxImagePixels)
	if err != nil {
		return nil, "", err
	}
	extension, ok := imageExtensions[strings.ToUpper(format)]
	if !ok {
		return nil, "", uploadErr("Неподдерживаемый формат изображения")
	}
	return data, extension, nil
}

func (h *restHandler) storeAvatar(subdir string, data []byte, extension string) (string, error) {
	rel := filepath.ToSlash(filepath.Join(subdir, strings.ReplaceAll(uuid.NewString(), "-", "")+extension))
	abs := filepath.Join(h.mediaRootAbs(), filepath.FromSlash(rel))
	if err := os.MkdirAll(filepath.Dir(abs), 0o755); err != nil {
		return "", err
	}
	if err := os.WriteFile(abs, data, 0o644); err != nil {
		return "", err
	}
	return rel, nil
}

func (h *restHandler) parseAvatarUpload(ctx *restContext) ([]byte, string, error) {
	if baseContentType(ctx.request) != "multipart/form-data" {
		return nil, "", restError(http.StatusUnsupportedMediaType, "unsupported_media_type",
			"Ожидается Content-Type: multipart/form-data", nil, nil)
	}
	payload, err := parsePayload(ctx.request, true, h.cfg.MaxUploadBytes)
	if err != nil {
		return nil, "", err
	}
	file := payload.Files["avatar"]
	if file == nil {
		return nil, "", validationErr("Поле avatar обязательно", "avatar")
	}
	data, extension, err := h.readAvatarFile(file)
	if err != nil {
		return nil, "", restError(http.StatusBadRequest, "invalid_avatar", err.Error(), nil, nil)
	}
	return data, extension, nil
}

// --- Группы ---------------------------------------------------------------

type groupRow struct {
	ID          string
	Name        string
	Description string
	OwnerID     int64
	Avatar      string
	CreatedAt   string
	UpdatedAt   string
}

type groupMemberRow struct {
	GroupID     string
	UserID      int64
	Role        string
	Permissions string
	JoinedAt    string
	User        *dbUser
}

func (h *restHandler) loadGroupOr404(groupHex string) (*groupRow, error) {
	if groupHex == "" {
		return nil, restError(http.StatusNotFound, "not_found", "Группа не найдена", nil, nil)
	}
	var group groupRow
	var avatar sql.NullString
	err := h.store.db.QueryRow(`SELECT id, name, description, owner_id, avatar, created_at, updated_at
		FROM groups WHERE id = ? LIMIT 1`, groupHex).
		Scan(&group.ID, &group.Name, &group.Description, &group.OwnerID, &avatar,
			&group.CreatedAt, &group.UpdatedAt)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, restError(http.StatusNotFound, "not_found", "Группа не найдена", nil, nil)
	}
	if err != nil {
		return nil, err
	}
	group.Avatar = avatar.String
	return &group, nil
}

func (h *restHandler) groupMembership(groupHex string, userID int64) (*groupMemberRow, error) {
	var row groupMemberRow
	var permissions sql.NullString
	err := h.store.db.QueryRow(`SELECT group_id, user_id, role, permissions, joined_at
		FROM group_members WHERE group_id = ? AND user_id = ? LIMIT 1`, groupHex, userID).
		Scan(&row.GroupID, &row.UserID, &row.Role, &permissions, &row.JoinedAt)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	row.Permissions = permissions.String
	return &row, nil
}

func (h *restHandler) requireGroupMember(groupHex string, userID int64) (*groupMemberRow, error) {
	membership, err := h.groupMembership(groupHex, userID)
	if err != nil {
		return nil, err
	}
	if membership == nil {
		return nil, restError(http.StatusForbidden, "forbidden", "Вы не участник этой группы", nil, nil)
	}
	return membership, nil
}

func serializeGroup(g *groupRow, ownerID, viewerID int64, membership *groupMemberRow,
	unread int64, memberCount int64) map[string]any {
	role := any(nil)
	perms := []string{}
	if membership != nil {
		role = membership.Role
		perms = groupPermissionsFor(ownerID, viewerID, membership.Role, membership.Permissions)
	}
	return map[string]any{
		"id":           canonicalUUIDFromHex(g.ID),
		"name":         g.Name,
		"description":  g.Description,
		"owner_id":     g.OwnerID,
		"avatar_url":   avatarURL(g.Avatar, "group"),
		"role":         role,
		"permissions":  perms,
		"unread_count": unread,
		"member_count": memberCount,
		"created_at":   dbTimeISOString(g.CreatedAt),
		"updated_at":   dbTimeISOString(g.UpdatedAt),
	}
}

func (h *restHandler) groupPayload(group *groupRow, viewerID int64, membership *groupMemberRow, memberCount int64) (map[string]any, error) {
	if memberCount < 0 {
		if err := h.store.db.QueryRow(`SELECT COUNT(*) FROM group_members WHERE group_id = ?`, group.ID).Scan(&memberCount); err != nil {
			return nil, err
		}
	}
	unread, err := h.unreadMessageCounts(viewerID)
	if err != nil {
		return nil, err
	}
	key := "group:" + canonicalUUIDFromHex(group.ID)
	return serializeGroup(group, group.OwnerID, viewerID, membership, unread[key], memberCount), nil
}

func (h *restHandler) handleGroups(w http.ResponseWriter, ctx *restContext) error {
	switch ctx.request.Method {
	case http.MethodGet:
		return h.handleListGroups(w, ctx)
	case http.MethodPost:
		return h.handleCreateGroup(w, ctx)
	default:
		return restError(http.StatusMethodNotAllowed, "method_not_allowed", "Метод не поддерживается", nil, nil)
	}
}

func (h *restHandler) handleListGroups(w http.ResponseWriter, ctx *restContext) error {
	rows, err := h.store.db.Query(`
		SELECT g.id, g.name, g.description, g.owner_id, g.avatar, g.created_at, g.updated_at,
		       gm.role, gm.permissions, gm.joined_at,
		       (SELECT COUNT(*) FROM group_members c WHERE c.group_id = g.id)
		FROM group_members gm
		JOIN groups g ON g.id = gm.group_id
		WHERE gm.user_id = ?
		ORDER BY g.name
		LIMIT 100
	`, ctx.userID())
	if err != nil {
		return err
	}
	defer rows.Close()
	unread, err := h.unreadMessageCounts(ctx.userID())
	if err != nil {
		return err
	}
	groups := []map[string]any{}
	for rows.Next() {
		var g groupRow
		var avatar, permissions sql.NullString
		var membership groupMemberRow
		var memberCount int64
		if err := rows.Scan(&g.ID, &g.Name, &g.Description, &g.OwnerID, &avatar,
			&g.CreatedAt, &g.UpdatedAt, &membership.Role, &permissions,
			&membership.JoinedAt, &memberCount); err != nil {
			return err
		}
		g.Avatar = avatar.String
		membership.GroupID = g.ID
		membership.UserID = ctx.userID()
		membership.Permissions = permissions.String
		key := "group:" + canonicalUUIDFromHex(g.ID)
		groups = append(groups, serializeGroup(&g, g.OwnerID, ctx.userID(), &membership,
			unread[key], memberCount))
	}
	if err := rows.Err(); err != nil {
		return err
	}
	writeJSON(w, http.StatusOK, map[string]any{"groups": groups}, nil)
	return nil
}

func (h *restHandler) handleCreateGroup(w http.ResponseWriter, ctx *restContext) error {
	payload, err := parseJSONBody(ctx.request, true)
	if err != nil {
		return err
	}
	if raw, ok := payload["name"]; !ok || raw == nil {
		return validationErr("name должен быть строкой", "name")
	} else if _, ok := raw.(string); !ok {
		return validationErr("name должен быть строкой", "name")
	}
	if raw, ok := payload["description"]; ok {
		if _, ok := raw.(string); !ok {
			return validationErr("description должен быть строкой", "description")
		}
	}
	nameRaw, _ := payload["name"].(string)
	name, err := normalizeConversationName(nameRaw)
	if err != nil {
		return err
	}
	descriptionRaw, _ := payload["description"].(string)
	description, err := normalizeDescriptionField(descriptionRaw)
	if err != nil {
		return err
	}
	var owned int64
	if err := h.store.db.QueryRow(`SELECT COUNT(*) FROM groups WHERE owner_id = ?`, ctx.userID()).Scan(&owned); err != nil {
		return err
	}
	if owned >= maxGroupsPerUser {
		return restError(http.StatusConflict, "group_limit_reached",
			"Достигнут лимит групп (50)", nil, nil)
	}
	now := formatDBTime(ctx.now.UTC())
	idHex := strings.ReplaceAll(uuid.NewString(), "-", "")
	tx, err := h.store.db.BeginTx(ctx.request.Context(), nil)
	if err != nil {
		return err
	}
	defer func() { _ = tx.Rollback() }()
	if _, err := tx.Exec(`INSERT INTO groups (id, name, description, owner_id, avatar, created_at, updated_at)
		VALUES (?, ?, ?, ?, NULL, ?, ?)`, idHex, name, description, ctx.userID(), now, now); err != nil {
		return err
	}
	if _, err := tx.Exec(`INSERT INTO group_members (group_id, user_id, role, permissions, joined_at)
		VALUES (?, ?, 'owner', '[]', ?)`, idHex, ctx.userID(), now); err != nil {
		return err
	}
	if err := tx.Commit(); err != nil {
		return err
	}
	group := &groupRow{ID: idHex, Name: name, Description: description,
		OwnerID: ctx.userID(), CreatedAt: now, UpdatedAt: now}
	membership := &groupMemberRow{GroupID: idHex, UserID: ctx.userID(), Role: "owner", JoinedAt: now}
	body, err := h.groupPayload(group, ctx.userID(), membership, 1)
	if err != nil {
		return err
	}
	writeJSON(w, http.StatusCreated, map[string]any{"group": body}, nil)
	return nil
}

func (h *restHandler) handleGroupDetail(w http.ResponseWriter, ctx *restContext) error {
	groupHex := uuidParamHex(ctx.param)
	group, err := h.loadGroupOr404(groupHex)
	if err != nil {
		return err
	}
	if ctx.request.Method == http.MethodDelete {
		if group.OwnerID != ctx.userID() {
			return restError(http.StatusForbidden, "forbidden", "Удалить группу может только владелец", nil, nil)
		}
		if err := h.deleteGroupCascade(ctx, groupHex, canonicalUUIDFromHex(groupHex)); err != nil {
			return err
		}
		writeJSON(w, http.StatusOK, map[string]any{
			"deleted": true,
			"id":      canonicalUUIDFromHex(groupHex),
		}, nil)
		return nil
	}
	membership, err := h.requireGroupMember(groupHex, ctx.userID())
	if err != nil {
		return err
	}
	switch ctx.request.Method {
	case http.MethodGet:
		body, err := h.groupPayload(group, ctx.userID(), membership, -1)
		if err != nil {
			return err
		}
		writeJSON(w, http.StatusOK, map[string]any{"group": body}, nil)
		return nil
	case http.MethodPatch:
		return h.handleUpdateGroup(w, ctx, group, membership)
	default:
		return restError(http.StatusMethodNotAllowed, "method_not_allowed", "Метод не поддерживается", nil, nil)
	}
}

func (h *restHandler) handleUpdateGroup(w http.ResponseWriter, ctx *restContext, group *groupRow, membership *groupMemberRow) error {
	perms := groupPermissionsFor(group.OwnerID, ctx.userID(), membership.Role, membership.Permissions)
	if !containsString(perms, "edit_group") {
		return restError(http.StatusForbidden, "forbidden", "Нет прав на изменение группы", nil, nil)
	}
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
		group.Name = normalized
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
		group.Description = normalized
		sets = append(sets, "description = ?")
		args = append(args, normalized)
	}
	removeAvatar, err := payloadBool(payload, "remove_avatar", false)
	if err != nil {
		return err
	}
	oldAvatar := group.Avatar
	if removeAvatar && strings.TrimSpace(group.Avatar) != "" {
		group.Avatar = ""
		sets = append(sets, "avatar = NULL")
	}
	if len(sets) == 0 {
		if _, err := h.store.db.Exec(`UPDATE groups SET updated_at = ? WHERE id = ?`,
			formatDBTime(ctx.now.UTC()), group.ID); err != nil {
			return err
		}
		group.UpdatedAt = formatDBTime(ctx.now.UTC())
	} else {
		now := formatDBTime(ctx.now.UTC())
		sets = append(sets, "updated_at = ?")
		args = append(args, now, group.ID)
		if _, err := h.store.db.Exec(`UPDATE groups SET `+strings.Join(sets, ", ")+` WHERE id = ?`, args...); err != nil {
			return err
		}
		group.UpdatedAt = now
		if removeAvatar && oldAvatar != "" {
			h.deleteMediaFile(oldAvatar)
		}
	}
	body, err := h.groupPayload(group, ctx.userID(), membership, -1)
	if err != nil {
		return err
	}
	writeJSON(w, http.StatusOK, map[string]any{"group": body}, nil)
	return nil
}

func (h *restHandler) handleGroupAvatar(w http.ResponseWriter, ctx *restContext) error {
	// Django проверяет наличие/формат файла до загрузки группы и прав.
	data, extension, err := h.parseAvatarUpload(ctx)
	if err != nil {
		return err
	}
	groupHex := uuidParamHex(ctx.param)
	group, err := h.loadGroupOr404(groupHex)
	if err != nil {
		return err
	}
	membership, err := h.requireGroupMember(groupHex, ctx.userID())
	if err != nil {
		return err
	}
	perms := groupPermissionsFor(group.OwnerID, ctx.userID(), membership.Role, membership.Permissions)
	if !containsString(perms, "edit_group") {
		return restError(http.StatusForbidden, "forbidden", "Нет прав на изменение группы", nil, nil)
	}
	rel, err := h.storeAvatar("group_avatars", data, extension)
	if err != nil {
		return err
	}
	old := group.Avatar
	now := formatDBTime(ctx.now.UTC())
	if _, err := h.store.db.Exec(`UPDATE groups SET avatar = ?, updated_at = ? WHERE id = ?`,
		rel, now, group.ID); err != nil {
		h.deleteMediaFile(rel)
		return err
	}
	if old != "" && old != rel {
		h.deleteMediaFile(old)
	}
	group.Avatar = rel
	group.UpdatedAt = now
	body, err := h.groupPayload(group, ctx.userID(), membership, -1)
	if err != nil {
		return err
	}
	writeJSON(w, http.StatusOK, map[string]any{"group": body}, nil)
	return nil
}

func (h *restHandler) deleteGroupCascade(ctx *restContext, groupHex, groupCanonical string) error {
	tx, err := h.store.db.BeginTx(ctx.request.Context(), nil)
	if err != nil {
		return err
	}
	defer func() { _ = tx.Rollback() }()
	if err := deleteConversationMessagesTx(tx, "group_id", groupHex); err != nil {
		return err
	}
	if _, err := tx.Exec(`DELETE FROM group_members WHERE group_id = ?`, groupHex); err != nil {
		return err
	}
	if _, err := tx.Exec(`DELETE FROM groups WHERE id = ?`, groupHex); err != nil {
		return err
	}
	if _, err := tx.Exec(`UPDATE notifications SET is_read = 1, unread_slot = NULL
		WHERE conversation_key = ? AND is_read = 0`, "group:"+groupCanonical); err != nil {
		return err
	}
	return tx.Commit()
}

func deleteConversationMessagesTx(tx *sql.Tx, column, value string) error {
	rows, err := tx.Query(`SELECT id FROM messages WHERE `+column+` = ?`, value)
	if err != nil {
		return err
	}
	ids := []string{}
	for rows.Next() {
		var id string
		if err := rows.Scan(&id); err != nil {
			rows.Close()
			return err
		}
		ids = append(ids, id)
	}
	if err := rows.Err(); err != nil {
		rows.Close()
		return err
	}
	rows.Close()
	for _, id := range ids {
		if _, err := tx.Exec(`UPDATE messages SET reply_to_id = NULL WHERE reply_to_id = ?`, id); err != nil {
			return err
		}
		if _, err := tx.Exec(`DELETE FROM notifications WHERE related_message_id = ?`, id); err != nil {
			return err
		}
		if _, err := tx.Exec(`DELETE FROM message_client_requests WHERE message_id = ?`, id); err != nil {
			return err
		}
	}
	if _, err := tx.Exec(`DELETE FROM messages WHERE `+column+` = ?`, value); err != nil {
		return err
	}
	return nil
}

// --- Участники группы -----------------------------------------------------

func permissionKeysJSON() string {
	data, _ := json.Marshal(groupPermissionKeys)
	return string(data)
}

func intersectPermissionKeys(stored string) []string {
	out := []string{}
	if strings.TrimSpace(stored) == "" {
		return out
	}
	var values []string
	if err := json.Unmarshal([]byte(stored), &values); err != nil {
		return out
	}
	for _, value := range values {
		if containsString(groupPermissionKeys, value) && !containsString(out, value) {
			out = append(out, value)
		}
	}
	return out
}

func serializeGroupMember(m *groupMemberRow, actorID int64, group *groupRow, actorPerms []string) map[string]any {
	permissions := []string{}
	if m.Role == "admin" {
		permissions = intersectPermissionKeys(m.Permissions)
	}
	sort.Strings(permissions)
	flags := memberActionFlags(actorID, group, actorPerms, m)
	return map[string]any{
		"user":            serializeUserBrief(m.User),
		"role":            m.Role,
		"permissions":     permissions,
		"joined_at":       dbTimeISOString(m.JoinedAt),
		"can_manage_role": flags["role"],
		"can_mute":        flags["mute"],
		"can_remove":      flags["remove"],
	}
}

func memberActionFlags(actorID int64, group *groupRow, actorPerms []string, target *groupMemberRow) map[string]bool {
	none := map[string]bool{"role": false, "mute": false, "remove": false}
	if target.UserID == group.OwnerID || target.Role == "owner" || target.UserID == actorID {
		return none
	}
	actorIsOwner := group.OwnerID == actorID
	targetPerms := intersectPermissionKeys(target.Permissions)
	actorSet := map[string]bool{}
	for _, perm := range actorPerms {
		actorSet[perm] = true
	}
	canRole := false
	if actorIsOwner {
		canRole = target.Role == "member" || target.Role == "admin"
	} else if containsString(actorPerms, "manage_roles") {
		if target.Role == "member" {
			canRole = true
		} else if target.Role == "admin" {
			canRole = true
			for _, perm := range targetPerms {
				if !actorSet[perm] {
					canRole = false
					break
				}
			}
		}
	}
	canMute := (target.Role == "member" || target.Role == "muted") &&
		(actorIsOwner || containsString(actorPerms, "mute_members"))
	canRemove := actorIsOwner ||
		(containsString(actorPerms, "remove_members") &&
			(target.Role == "member" || target.Role == "muted"))
	return map[string]bool{"role": canRole, "mute": canMute, "remove": canRemove}
}

func (h *restHandler) handleGroupMembers(w http.ResponseWriter, ctx *restContext) error {
	groupHex := uuidParamHex(ctx.param)
	group, err := h.loadGroupOr404(groupHex)
	if err != nil {
		return err
	}
	actor, err := h.requireGroupMember(groupHex, ctx.userID())
	if err != nil {
		return err
	}
	actorPerms := groupPermissionsFor(group.OwnerID, ctx.userID(), actor.Role, actor.Permissions)
	rows, err := h.store.db.Query(`SELECT gm.user_id, gm.role, gm.permissions, gm.joined_at
		FROM group_members gm
		JOIN users u ON u.id = gm.user_id
		WHERE gm.group_id = ?
		ORDER BY gm.role DESC, u.username ASC`, groupHex)
	if err != nil {
		return err
	}
	members := []*groupMemberRow{}
	ids := map[int64]struct{}{}
	for rows.Next() {
		m := &groupMemberRow{GroupID: groupHex}
		var permissions sql.NullString
		if err := rows.Scan(&m.UserID, &m.Role, &permissions, &m.JoinedAt); err != nil {
			rows.Close()
			return err
		}
		m.Permissions = permissions.String
		members = append(members, m)
		ids[m.UserID] = struct{}{}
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
	for _, m := range members {
		m.User = users[m.UserID]
		if m.User == nil {
			continue
		}
		out = append(out, serializeGroupMember(m, ctx.userID(), group, actorPerms))
	}
	writeJSON(w, http.StatusOK, map[string]any{"members": out}, nil)
	return nil
}

func (h *restHandler) resolveTargetUser(payload map[string]any) (*dbUser, error) {
	rawID, hasID := payload["user_id"]
	if hasID && rawID != nil {
		if text, ok := rawID.(string); ok && strings.TrimSpace(text) == "" {
			hasID = false
		}
	}
	if hasID && rawID != nil {
		if _, isBool := rawID.(bool); isBool {
			return nil, validationErr("user_id должен быть числом", "user_id")
		}
		var pk int64
		switch value := rawID.(type) {
		case json.Number:
			parsed, err := strconv.ParseInt(value.String(), 10, 64)
			if err != nil {
				return nil, validationErr("user_id должен быть числом", "user_id")
			}
			pk = parsed
		case float64:
			if value != float64(int64(value)) {
				return nil, validationErr("user_id должен быть числом", "user_id")
			}
			pk = int64(value)
		case string:
			parsed, err := strconv.ParseInt(strings.TrimSpace(value), 10, 64)
			if err != nil {
				return nil, validationErr("user_id должен быть числом", "user_id")
			}
			pk = parsed
		default:
			return nil, validationErr("user_id должен быть числом", "user_id")
		}
		target, err := loadUserByID(h.store.db, pk)
		if err != nil {
			return nil, err
		}
		if target == nil || target.IsActive == 0 || (target.BannedAt.Valid && strings.TrimSpace(target.BannedAt.String) != "") {
			return nil, restError(http.StatusNotFound, "not_found", "Пользователь не найден или заблокирован", nil, nil)
		}
		return target, nil
	}
	username, _ := payload["username"].(string)
	username = strings.TrimSpace(username)
	if username == "" {
		return nil, validationErr("Укажите user_id или username", "user_id")
	}
	var targetID int64
	err := h.store.db.QueryRow(`SELECT id FROM users WHERE username = ? LIMIT 1`, username).Scan(&targetID)
	if errors.Is(err, sql.ErrNoRows) {
		return nil, restError(http.StatusNotFound, "not_found", "Пользователь не найден или заблокирован", nil, nil)
	}
	if err != nil {
		return nil, err
	}
	target, err := loadUserByID(h.store.db, targetID)
	if err != nil {
		return nil, err
	}
	if target == nil || target.IsActive == 0 || (target.BannedAt.Valid && strings.TrimSpace(target.BannedAt.String) != "") {
		return nil, restError(http.StatusNotFound, "not_found", "Пользователь не найден или заблокирован", nil, nil)
	}
	return target, nil
}

func (h *restHandler) handleGroupMembersAdd(w http.ResponseWriter, ctx *restContext) error {
	groupHex := uuidParamHex(ctx.param)
	group, err := h.loadGroupOr404(groupHex)
	if err != nil {
		return err
	}
	actor, err := h.requireGroupMember(groupHex, ctx.userID())
	if err != nil {
		return err
	}
	actorPerms := groupPermissionsFor(group.OwnerID, ctx.userID(), actor.Role, actor.Permissions)
	if !containsString(actorPerms, "add_members") {
		return restError(http.StatusForbidden, "forbidden", "Нет прав приглашать участников", nil, nil)
	}
	payload, err := parseJSONBody(ctx.request, true)
	if err != nil {
		return err
	}
	target, err := h.resolveTargetUser(payload)
	if err != nil {
		return err
	}
	tx, err := h.store.db.BeginTx(ctx.request.Context(), nil)
	if err != nil {
		return err
	}
	defer func() { _ = tx.Rollback() }()
	var count int64
	if err := tx.QueryRow(`SELECT COUNT(*) FROM group_members WHERE group_id = ?`, groupHex).Scan(&count); err != nil {
		return err
	}
	if count >= maxGroupMembers {
		return restError(http.StatusConflict, "group_full", "Достигнут лимит участников группы (500)", nil, nil)
	}
	var exists int
	err = tx.QueryRow(`SELECT 1 FROM group_members WHERE group_id = ? AND user_id = ? LIMIT 1`,
		groupHex, target.ID).Scan(&exists)
	if err == nil {
		return restError(http.StatusConflict, "already_member", "Пользователь уже в группе", nil, nil)
	}
	if !errors.Is(err, sql.ErrNoRows) {
		return err
	}
	now := formatDBTime(ctx.now.UTC())
	if _, err := tx.Exec(`INSERT INTO group_members (group_id, user_id, role, permissions, joined_at)
		VALUES (?, ?, 'member', ?, ?)`, groupHex, target.ID, permissionKeysJSON(), now); err != nil {
		return err
	}
	if err := tx.Commit(); err != nil {
		return err
	}
	member := &groupMemberRow{GroupID: groupHex, UserID: target.ID, Role: "member",
		Permissions: permissionKeysJSON(), JoinedAt: now, User: target}
	body := serializeGroupMember(member, ctx.userID(), group, actorPerms)
	writeJSON(w, http.StatusCreated, map[string]any{"member": body}, nil)
	return nil
}

func parseGroupMemberParam(raw string) (string, int64, bool) {
	parts := strings.Split(raw, "|")
	if len(parts) != 2 {
		return "", 0, false
	}
	pk, err := strconv.ParseInt(parts[1], 10, 64)
	if err != nil {
		return "", 0, false
	}
	return uuidParamHex(parts[0]), pk, true
}

func (h *restHandler) loadGroupTargetMember(groupHex string, userID int64) (*dbUser, *groupMemberRow, error) {
	target, err := loadUserByID(h.store.db, userID)
	if err != nil {
		return nil, nil, err
	}
	if target == nil {
		return nil, nil, restError(http.StatusNotFound, "not_found", "Участник не найден", nil, nil)
	}
	member, err := h.groupMembership(groupHex, userID)
	if err != nil {
		return nil, nil, err
	}
	if member == nil {
		return target, nil, restError(http.StatusNotFound, "not_found", "Участник не найден в группе", nil, nil)
	}
	member.User = target
	return target, member, nil
}

func (h *restHandler) handleGroupMemberDetail(w http.ResponseWriter, ctx *restContext) error {
	groupHex, targetID, ok := parseGroupMemberParam(ctx.param)
	if !ok {
		return restError(http.StatusNotFound, "not_found", "Участник не найден", nil, nil)
	}
	group, err := h.loadGroupOr404(groupHex)
	if err != nil {
		return err
	}
	actor, err := h.requireGroupMember(groupHex, ctx.userID())
	if err != nil {
		return err
	}
	actorPerms := groupPermissionsFor(group.OwnerID, ctx.userID(), actor.Role, actor.Permissions)
	switch ctx.request.Method {
	case http.MethodPatch:
		return h.handleUpdateGroupMember(w, ctx, group, actor, actorPerms, targetID)
	case http.MethodDelete:
		return h.handleRemoveGroupMember(w, ctx, group, actor, actorPerms, targetID)
	default:
		return restError(http.StatusMethodNotAllowed, "method_not_allowed", "Метод не поддерживается", nil, nil)
	}
}

func (h *restHandler) handleRemoveGroupMember(w http.ResponseWriter, ctx *restContext, group *groupRow,
	actor *groupMemberRow, actorPerms []string, targetID int64) error {
	if !containsString(actorPerms, "remove_members") {
		return restError(http.StatusForbidden, "forbidden", "Нет прав исключать участников", nil, nil)
	}
	target, member, err := h.loadGroupTargetMember(group.ID, targetID)
	if err != nil {
		return err
	}
	if target.ID == group.OwnerID {
		return validationErr("Владельца нельзя исключить", "user_id")
	}
	if actor.Role != "owner" && member.Role != "member" && member.Role != "muted" {
		return restError(http.StatusForbidden, "forbidden", "Нельзя исключить администратора", nil, nil)
	}
	tx, err := h.store.db.BeginTx(ctx.request.Context(), nil)
	if err != nil {
		return err
	}
	defer func() { _ = tx.Rollback() }()
	if _, err := tx.Exec(`UPDATE notifications SET is_read = 1, unread_slot = NULL
		WHERE user_id = ? AND conversation_key = ? AND is_read = 0`,
		target.ID, "group:"+canonicalUUIDFromHex(group.ID)); err != nil {
		return err
	}
	if _, err := tx.Exec(`DELETE FROM group_members WHERE group_id = ? AND user_id = ?`,
		group.ID, target.ID); err != nil {
		return err
	}
	if err := tx.Commit(); err != nil {
		return err
	}
	writeJSON(w, http.StatusOK, map[string]any{"removed": true, "user_id": target.ID}, nil)
	return nil
}

func normalizePermissionsPayload(raw any) ([]string, bool) {
	if raw == nil {
		return []string{}, true
	}
	var values []any
	switch typed := raw.(type) {
	case string:
		values = []any{typed}
	case []any:
		values = typed
	default:
		return nil, false
	}
	out := []string{}
	for _, item := range values {
		value, ok := item.(string)
		if !ok || !containsString(groupPermissionKeys, value) {
			return nil, false
		}
		if !containsString(out, value) {
			out = append(out, value)
		}
	}
	return out, true
}

func (h *restHandler) handleUpdateGroupMember(w http.ResponseWriter, ctx *restContext, group *groupRow,
	actor *groupMemberRow, actorPerms []string, targetID int64) error {
	if !containsString(actorPerms, "manage_roles") {
		return restError(http.StatusForbidden, "forbidden", "Нет прав управлять ролями", nil, nil)
	}
	target, member, err := h.loadGroupTargetMember(group.ID, targetID)
	if err != nil {
		return err
	}
	if target.ID == group.OwnerID {
		return validationErr("Нельзя менять роль владельца", "role")
	}
	if target.ID == ctx.userID() {
		return validationErr("Нельзя менять свою роль", "role")
	}
	payload, err := parseJSONBody(ctx.request, true)
	if err != nil {
		return err
	}
	newRole := member.Role
	if raw, ok := payload["role"]; ok {
		role, ok := raw.(string)
		if !ok || (role != "admin" && role != "member" && role != "muted") {
			return validationErr("Недопустимая роль", "role")
		}
		newRole = role
	}
	var requestedPerms []string
	hasRequestedPerms := false
	if raw, ok := payload["permissions"]; ok {
		perms, valid := normalizePermissionsPayload(raw)
		if !valid {
			return validationErr("Недопустимый список прав", "permissions")
		}
		requestedPerms = perms
		hasRequestedPerms = true
	}
	actorIsOwner := group.OwnerID == ctx.userID()
	actorSet := map[string]bool{}
	for _, perm := range actorPerms {
		actorSet[perm] = true
	}
	targetPerms := intersectPermissionKeys(member.Permissions)
	if !actorIsOwner {
		if member.Role == "admin" {
			for _, perm := range targetPerms {
				if !actorSet[perm] {
					return restError(http.StatusForbidden, "forbidden",
						"Недостаточно прав для управления этим администратором", nil, nil)
				}
			}
		}
		if newRole == "admin" {
			wanted := requestedPerms
			if !hasRequestedPerms {
				wanted = actorPerms
			}
			for _, perm := range wanted {
				if !actorSet[perm] && containsString(groupPermissionKeys, perm) {
					return restError(http.StatusForbidden, "forbidden",
						"Нельзя выдавать права, которых нет у вас", nil, nil)
				}
			}
		}
		if member.Role == "muted" && newRole != "muted" && !containsString(actorPerms, "mute_members") {
			return restError(http.StatusForbidden, "forbidden", "Нет прав размутировать участника", nil, nil)
		}
		if newRole == "muted" && !containsString(actorPerms, "mute_members") {
			return restError(http.StatusForbidden, "forbidden", "Нет прав мутить участников", nil, nil)
		}
	}
	var newPermissions []string
	if newRole == "admin" {
		if hasRequestedPerms {
			newPermissions = requestedPerms
		} else if actorIsOwner {
			newPermissions = append([]string{}, groupPermissionKeys...)
		} else {
			for _, perm := range actorPerms {
				if containsString(groupPermissionKeys, perm) {
					newPermissions = append(newPermissions, perm)
				}
			}
			sort.Strings(newPermissions)
		}
	} else {
		newPermissions = []string{}
	}
	data, err := json.Marshal(newPermissions)
	if err != nil {
		return err
	}
	if _, err := h.store.db.Exec(`UPDATE group_members SET role = ?, permissions = ?
		WHERE group_id = ? AND user_id = ?`, newRole, string(data), group.ID, target.ID); err != nil {
		return err
	}
	member.Role = newRole
	member.Permissions = string(data)
	body := serializeGroupMember(member, ctx.userID(), group, actorPerms)
	writeJSON(w, http.StatusOK, map[string]any{"member": body}, nil)
	return nil
}

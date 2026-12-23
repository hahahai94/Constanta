package server

import (
	"database/sql"
	"errors"
	"mime"
	"net/http"
	"os"
	"path/filepath"
	"strings"
)

func (h *restHandler) handleAttachment(w http.ResponseWriter, ctx *restContext) error {
	idHex := strings.ReplaceAll(ctx.param, "-", "")
	var (
		senderID   int64
		receiverID sql.NullInt64
		groupID    sql.NullString
		channelID  sql.NullString
		attType    string
		attachment sql.NullString
		attHash    string
		attOrig    string
	)
	err := h.store.db.QueryRow(`SELECT sender_id, receiver_id, group_id, channel_id,
		attachment_type, attachment, attachment_hash, attachment_original_name
		FROM messages WHERE id = ? AND is_deleted = 0 LIMIT 1`, idHex).
		Scan(&senderID, &receiverID, &groupID, &channelID, &attType, &attachment, &attHash, &attOrig)
	if errors.Is(err, sql.ErrNoRows) {
		return restError(http.StatusNotFound, "not_found", "Сообщение не найдено", map[string]any{}, nil)
	}
	if err != nil {
		return err
	}
	allowed, err := h.userCanAccessAttachmentMessage(ctx.userID(), senderID, receiverID, groupID, channelID)
	if err != nil {
		return err
	}
	if !allowed {
		return restError(http.StatusForbidden, "forbidden", "Нет доступа к вложению", map[string]any{}, nil)
	}
	if !attachment.Valid || strings.TrimSpace(attachment.String) == "" {
		return restError(http.StatusNotFound, "attachment_not_found", "У сообщения нет вложения", map[string]any{}, nil)
	}
	rootRaw := h.cfg.MediaRoot
	if rootRaw == "" {
		rootRaw = resolveMediaRoot()
	}
	rootAbs, absErr := filepath.Abs(rootRaw)
	if absErr != nil {
		rootAbs = rootRaw
	}
	rel := filepath.FromSlash(strings.ReplaceAll(attachment.String, "\\", "/"))
	filePath := rel
	if !filepath.IsAbs(rel) {
		filePath = filepath.Join(rootAbs, rel)
	}
	originalName := strings.TrimSpace(attOrig)
	if originalName == "" {
		originalName = filepath.Base(filePath)
	}
	inline := queryLast(ctx.request, "inline") == "1" && (attType == "image" || attType == "voice")
	var contentType string
	if inline {
		contentType = guessContentType(originalName)
		if !strings.HasPrefix(contentType, "image/") &&
			!strings.HasPrefix(contentType, "audio/") &&
			!strings.HasPrefix(contentType, "video/") {
			inline = false
			contentType = ""
		}
	}
	if inline && queryLast(ctx.request, "thumb") == "1" && attType == "image" {
		previewPath, previewErr := imagePreviewPath(rootAbs, filePath, previewKey(attHash, idHex))
		if previewErr != nil {
			if !errors.Is(previewErr, os.ErrNotExist) {
				h.logger.Printf("rest: preview build failed for %s: %v", idHex, previewErr)
			}
			return restError(http.StatusNotFound, "preview_unavailable", "Превью недоступно", map[string]any{}, nil)
		}
		serveAttachmentFile(w, ctx.request, previewPath, "image/jpeg", "inline", "preview.jpg")
		return nil
	}
	f, err := os.Open(filePath)
	if err != nil {
		return restError(http.StatusNotFound, "attachment_not_found", "Файл не найден", map[string]any{}, nil)
	}
	info, statErr := f.Stat()
	if statErr != nil || info.IsDir() {
		_ = f.Close()
		return restError(http.StatusNotFound, "attachment_not_found", "Файл не найден", map[string]any{}, nil)
	}
	defer f.Close()
	if contentType == "" {
		contentType = guessContentType(filePath)
	}
	if contentType == "" {
		contentType = "application/octet-stream"
	}
	disposition := "attachment"
	if inline {
		disposition = "inline"
	}
	w.Header().Set("Content-Type", contentType)
	w.Header().Set("Content-Disposition", contentDispositionHeader(originalName, disposition))
	w.Header().Set("X-Content-Type-Options", "nosniff")
	w.Header().Set("Cache-Control", "no-store")
	http.ServeContent(w, ctx.request, filepath.Base(filePath), info.ModTime(), f)
	return nil
}

func (h *restHandler) userCanAccessAttachmentMessage(userID, senderID int64, receiverID sql.NullInt64, groupID, channelID sql.NullString) (bool, error) {
	if senderID == userID || (receiverID.Valid && receiverID.Int64 == userID) {
		return true, nil
	}
	q := h.store.db
	if groupID.Valid && strings.TrimSpace(groupID.String) != "" {
		var found int
		err := q.QueryRow(`SELECT 1 FROM group_members WHERE group_id = ? AND user_id = ? LIMIT 1`,
			groupID.String, userID).Scan(&found)
		if err == nil {
			return true, nil
		}
		if !errors.Is(err, sql.ErrNoRows) {
			return false, err
		}
	}
	if channelID.Valid && strings.TrimSpace(channelID.String) != "" {
		var isPrivate int64
		err := q.QueryRow(`SELECT is_private FROM channels WHERE id = ? LIMIT 1`,
			channelID.String).Scan(&isPrivate)
		if err == nil && isPrivate == 0 {
			return true, nil
		}
		if err != nil && !errors.Is(err, sql.ErrNoRows) {
			return false, err
		}
		// Публичный канал проверяем целиком; для остальных (и отсутствующего
		// канала) Django проверяет членство в channel_members.
		var found int
		err = q.QueryRow(`SELECT 1 FROM channel_members WHERE channel_id = ? AND user_id = ? LIMIT 1`,
			channelID.String, userID).Scan(&found)
		if err == nil {
			return true, nil
		}
		if !errors.Is(err, sql.ErrNoRows) {
			return false, err
		}
	}
	return false, nil
}

func serveAttachmentFile(w http.ResponseWriter, r *http.Request, filePath, contentType, disposition, downloadName string) {
	f, err := os.Open(filePath)
	if err != nil {
		writeRESTError(w, restError(http.StatusNotFound, "preview_unavailable", "Превью недоступно", map[string]any{}, nil))
		return
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil || info.IsDir() {
		writeRESTError(w, restError(http.StatusNotFound, "preview_unavailable", "Превью недоступно", map[string]any{}, nil))
		return
	}
	w.Header().Set("Content-Type", contentType)
	w.Header().Set("Content-Disposition", contentDispositionHeader(downloadName, disposition))
	w.Header().Set("X-Content-Type-Options", "nosniff")
	w.Header().Set("Cache-Control", "no-store")
	http.ServeContent(w, r, filepath.Base(filePath), info.ModTime(), f)
}

func guessContentType(name string) string {
	ext := strings.ToLower(filepath.Ext(name))
	if ext == "" {
		return ""
	}
	ct := mime.TypeByExtension(ext)
	if i := strings.Index(ct, ";"); i >= 0 {
		ct = ct[:i]
	}
	return strings.ToLower(strings.TrimSpace(ct))
}

func previewKey(hashValue, fallback string) string {
	raw := hashValue
	if strings.TrimSpace(raw) == "" {
		raw = fallback
	}
	var b strings.Builder
	for _, r := range raw {
		if (r >= '0' && r <= '9') || (r >= 'A' && r <= 'Z') || (r >= 'a' && r <= 'z') || r == '_' || r == '-' {
			b.WriteRune(r)
		}
		if b.Len() >= 80 {
			break
		}
	}
	if b.Len() == 0 {
		return "preview"
	}
	return b.String()
}

// safeFilename повторяет chat.views.api._safe_filename: имя без управляющих
// символов и кавычек, без крайних пробелов и точек.
func safeFilename(name string) string {
	if name == "" {
		name = "file"
	}
	var b strings.Builder
	for _, r := range name {
		if r == '\r' || r == '\n' || r == '"' {
			continue
		}
		if r < 0x20 || (r >= 0x7F && r <= 0x9F) || r > 0xFFFF {
			continue
		}
		b.WriteRune(r)
	}
	safe := strings.TrimSpace(b.String())
	safe = strings.Trim(safe, ".")
	if safe == "" {
		return "file"
	}
	return safe
}

func asciiWithReplacement(value string) string {
	var b strings.Builder
	for _, r := range value {
		if r < 0x80 {
			b.WriteRune(r)
		} else {
			b.WriteByte('?')
		}
	}
	return b.String()
}

func quoteFilename(value string) string {
	const hexDigits = "0123456789ABCDEF"
	var b strings.Builder
	for i := 0; i < len(value); i++ {
		c := value[i]
		if (c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') ||
			c == '-' || c == '_' || c == '.' || c == '~' || c == '/' {
			b.WriteByte(c)
			continue
		}
		b.WriteByte('%')
		b.WriteByte(hexDigits[c>>4])
		b.WriteByte(hexDigits[c&0x0F])
	}
	return b.String()
}

// contentDispositionHeader повторяет chat.views.api._content_disposition_header.
func contentDispositionHeader(filename, disposition string) string {
	safe := safeFilename(filename)
	ascii := asciiWithReplacement(safe)
	if ascii == safe {
		return disposition + `; filename="` + safe + `"`
	}
	return disposition + `; filename="` + ascii + `"; filename*=UTF-8''` + quoteFilename(safe)
}

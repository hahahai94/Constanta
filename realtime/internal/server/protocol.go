package server

import (
	"encoding/json"
	"fmt"
	"strings"
	"time"

	"github.com/google/uuid"
)

var vladivostokLocation = time.FixedZone("Asia/Vladivostok", 10*60*60)

func formatPythonTimestamp(ts time.Time, sep, tzSuffix string) string {
	ts = ts.UTC()
	out := ts.Format("2006-01-02" + sep + "15:04:05")
	if us := ts.Nanosecond() / 1000; us != 0 {
		out += fmt.Sprintf(".%06d", us)
	}
	return out + tzSuffix
}

// isoUTC повторяет chat.serializers.iso_utc: Python isoformat() в UTC с
// суффиксом Z; микросекунды опускаются, если они нулевые.
func isoUTC(t time.Time) string {
	if t.IsZero() {
		return ""
	}
	return formatPythonTimestamp(t, "T", "Z")
}

// formatPollCursor повторяет chat.utils.cursors.format_poll_cursor.
func formatPollCursor(ts time.Time, id string) string {
	return formatPythonTimestamp(ts, "T", "+00:00") + "|" + id
}

func formatDBTime(t time.Time) string {
	return formatPythonTimestamp(t, " ", "")
}

// formatCursorFromDB форматирует созданное в Django время из БД.
func formatCursorFromDB(rawTime, idHex string) (string, error) {
	ts, ok := parseDBTime(rawTime)
	if !ok {
		return "", fmt.Errorf("не удалось разобрать created_at: %q", rawTime)
	}
	canonical := canonicalUUIDFromHex(idHex)
	return formatPollCursor(ts, canonical), nil
}

// parseDateTimeAny разбирает ISO-8601 дату-время как Django parse_datetime.
// Возвращает время и признак наивности (без часового пояса).
func parseDateTimeAny(raw string) (time.Time, bool, error) {
	raw = strings.TrimSpace(raw)
	if raw == "" {
		return time.Time{}, false, fmt.Errorf("пустая дата")
	}
	layoutsWithZone := []string{
		time.RFC3339Nano,
		"2006-01-02 15:04:05.999999999-07:00",
		"2006-01-02 15:04:05.999999999Z07:00",
		"2006-01-02T15:04:05.999999999-07:00",
		"2006-01-02T15:04:05.999999999Z07:00",
		"2006-01-02 15:04:05.999999999Z",
		"2006-01-02T15:04:05.999999999Z",
		"2006-01-02 15:04Z07:00",
		"2006-01-02T15:04Z07:00",
		"2006-01-02T15:04-07:00",
		"2006-01-02 15:04-07:00",
	}
	for _, layout := range layoutsWithZone {
		if parsed, err := time.Parse(layout, raw); err == nil {
			return parsed, false, nil
		}
	}
	naiveLayouts := []string{
		"2006-01-02 15:04:05.999999999",
		"2006-01-02T15:04:05.999999999",
		"2006-01-02 15:04:05",
		"2006-01-02T15:04:05",
		"2006-01-02 15:04",
		"2006-01-02T15:04",
		"2006-01-02",
	}
	for _, layout := range naiveLayouts {
		if parsed, err := time.ParseInLocation(layout, raw, time.UTC); err == nil {
			return parsed, true, nil
		}
	}
	return time.Time{}, false, fmt.Errorf("некорректная дата")
}

// parsePollCursor повторяет parse_poll_cursor: «ISO|[uuid]» или просто
// «ISO»; при наличии «|» uuid обязателен. Наивное время считается временем
// проекта (Asia/Vladivostok), как Django make_aware.
func parsePollCursor(raw string) (time.Time, string, error) {
	timestampPart, idPart, hasSep := strings.Cut(raw, "|")
	ts, naive, err := parseDateTimeAny(timestampPart)
	if err != nil {
		return time.Time{}, "", fmt.Errorf("некорректное время курсора")
	}
	if naive {
		v := ts.UTC()
		ts = time.Date(v.Year(), v.Month(), v.Day(), v.Hour(), v.Minute(), v.Second(), v.Nanosecond(), vladivostokLocation)
	}
	id := ""
	if hasSep {
		parsed, err := uuid.Parse(strings.TrimSpace(idPart))
		if err != nil {
			return time.Time{}, "", fmt.Errorf("некорректный uuid курсора")
		}
		id = parsed.String()
	}
	return ts, id, nil
}

// cursorValid ==
func cursorValid(raw string) bool {
	_, _, err := parseCursor(raw)
	return err == nil
}


// Envelope — конверт серверного события v1.
type Envelope struct {
	EventID string `json:"event_id"`
	Type    string `json:"type"`
	TS      string `json:"ts"`
	Data    any    `json:"data"`
}

func newEnvelope(eventID, eventType string, data any) Envelope {
	return Envelope{
		EventID: eventID,
		Type:    eventType,
		TS:      isoUTC(time.Now()),
		Data:    data,
	}
}

func isoUTC(t time.Time) string {
	return t.UTC().Format("2006-01-02T15:04:05.999999Z07:00")
}

// Record — запись в Redis pub/sub (публикует Django или сам Go-сервис).
type Record struct {
	TargetUserID   int64           `json:"target_user_id"`
	Audience       string          `json:"audience"`
	Event          json.RawMessage `json:"event"`
	ExcludeUserIDs []int64         `json:"exclude_user_ids"`
	ExcludeUserID  int64           `json:"exclude_user_id"`
	Control        *Control        `json:"control"`
}

type Control struct {
	Action    string `json:"action"`
	TokenHash string `json:"token_hash"`
	UserID    int64  `json:"user_id"`
	Code      int    `json:"code"`
	Reason    string `json:"reason"`
}

type eventMeta struct {
	EventID         string `json:"event_id"`
	Type            string `json:"type"`
	TS              string `json:"ts"`
	Data            struct {
		ConversationKey string `json:"conversation_key"`
		MessageID       string `json:"message_id"`
	} `json:"data"`
}

func parseEventMeta(raw json.RawMessage) (eventMeta, error) {
	var meta eventMeta
	if err := json.Unmarshal(raw, &meta); err != nil {
		return meta, err
	}
	return meta, nil
}

// logEntry — элемент журнала resume, который пишет Django:
// {"event": <конверт>, "cursor": "<ISO-8601>|<uuid>"}.
type logEntry struct {
	Event  json.RawMessage `json:"event"`
	Cursor string          `json:"cursor"`
	meta   eventMeta
}

func parseCursor(raw string) (time.Time, string, error) {
	raw = strings.TrimSpace(raw)
	if raw == "" {
		return time.Time{}, "", fmt.Errorf("пустой курсор")
	}
	idx := strings.LastIndex(raw, "|")
	if idx <= 0 || idx == len(raw)-1 {
		return time.Time{}, "", fmt.Errorf("курсор должен иметь вид ISO-8601|uuid")
	}
	timePart := strings.TrimSpace(raw[:idx])
	idPart := strings.TrimSpace(raw[idx+1:])
	ts, ok := parseDBTime(timePart)
	if !ok {
		return time.Time{}, "", fmt.Errorf("некорректное время курсора")
	}
	parsed, err := uuid.Parse(idPart)
	if err != nil {
		return time.Time{}, "", fmt.Errorf("некорректный uuid курсора")
	}
	return ts, parsed.String(), nil
}

func cursorValid(raw string) bool {
	_, _, err := parseCursor(raw)
	return err == nil
}

// cursorAfter сообщает, что a строго позже b.
func cursorAfter(a, b string) (bool, error) {
	aTS, aID, err := parseCursor(a)
	if err != nil {
		return false, err
	}
	bTS, bID, err := parseCursor(b)
	if err != nil {
		return false, nil
	}
	if !aTS.Equal(bTS) {
		return aTS.After(bTS), nil
	}
	return aID > bID, nil
}

func logKey(userID int64, conversationKey string) string {
	return fmt.Sprintf("constanta:ws:log:%d:%s", userID, conversationKey)
}

func marshalJSON(value any) ([]byte, error) {
	return json.Marshal(value)
}

// activeUserInfo — краткие данные пользователя для сериализации событий.
type activeUserInfo struct {
	DisplayName string
}

func userDisplayName(nick, username string) string {
	if strings.TrimSpace(nick) != "" {
		return nick
	}
	return username
}

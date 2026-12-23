package server

import (
	"encoding/json"
	"fmt"
	"strings"
	"time"

	"github.com/google/uuid"
)

const EventsChannel = "constanta:events"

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

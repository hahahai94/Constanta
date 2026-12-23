package server

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

const (
	testUUID1 = "11111111-1111-1111-1111-111111111111"
	testUUID2 = "22222222-2222-2222-2222-222222222222"
	testUUID3 = "33333333-3333-3333-3333-333333333333"
)

func testCursor(ts time.Time, id string) string {
	return ts.UTC().Format(time.RFC3339Nano) + "|" + id
}

func TestParseConversationKey(t *testing.T) {
	cases := []struct {
		raw       string
		wantKind  string
		wantKey   string
		wantUUID  string
		wantError string
	}{
		{raw: "direct:42", wantKind: "direct", wantKey: "direct:42"},
		{raw: "DIRECT:7", wantKind: "direct", wantKey: "direct:7"},
		{raw: "group:" + testUUID1, wantKind: "group",
			wantKey: "group:" + testUUID1, wantUUID: testUUID1},
		{raw: " channel:" + strings.ToUpper(testUUID2) + " ",
			wantKind: "channel", wantKey: "channel:" + testUUID2,
			wantUUID: testUUID2},
		{raw: "channel:" + strings.ReplaceAll(testUUID3, "-", ""),
			wantKind: "channel", wantKey: "channel:" + testUUID3,
			wantUUID: testUUID3},
		{raw: "direct:0", wantError: "invalid_conversation_key"},
		{raw: "direct:abc", wantError: "invalid_conversation_key"},
		{raw: "group:not-a-uuid", wantError: "invalid_conversation_key"},
		{raw: "secret:1", wantError: "invalid_conversation_key"},
		{raw: "", wantError: "invalid_conversation_key"},
		{raw: "group", wantError: "invalid_conversation_key"},
	}
	for _, tc := range cases {
		conv, apiErr := parseConversationKey(tc.raw)
		if tc.wantError != "" {
			if apiErr == nil || apiErr.Code != tc.wantError {
				t.Fatalf("%q: expected error %s, got %+v", tc.raw, tc.wantError, apiErr)
			}
			continue
		}
		if apiErr != nil {
			t.Fatalf("%q: unexpected error %+v", tc.raw, apiErr)
		}
		if conv.Kind != tc.wantKind || conv.CanonicalKey != tc.wantKey ||
			conv.UUID != tc.wantUUID {
			t.Fatalf("%q: got %+v", tc.raw, conv)
		}
		if conv.UUID != "" && conv.UUIDHex != strings.ReplaceAll(conv.UUID, "-", "") {
			t.Fatalf("%q: bad UUIDHex %q", tc.raw, conv.UUIDHex)
		}
	}
}

func TestCursorParsingAndOrdering(t *testing.T) {
	t0 := time.Date(2026, 12, 20, 10, 0, 0, 0, time.UTC)
	c1 := testCursor(t0, testUUID1)
	c1Later := testCursor(t0, testUUID2)
	c2 := testCursor(t0.Add(time.Microsecond), testUUID3)

	if !cursorValid(c1) || !cursorValid(c1Later) || !cursorValid(c2) {
		t.Fatal("valid cursors rejected")
	}
	for _, bad := range []string{
		"", "garbage", "2026-12-20T10:00:00Z", testUUID1,
		"not-a-time|" + testUUID1, "2026-12-20T10:00:00Z|not-uuid",
	} {
		if cursorValid(bad) {
			t.Fatalf("invalid cursor accepted: %q", bad)
		}
	}
	ts, id, err := parseCursor(c1)
	if err != nil || !ts.Equal(t0) || id != testUUID1 {
		t.Fatalf("parseCursor: %v %v %v", ts, id, err)
	}
	// Курсор из БД (Django SQLite) разбирается и форматируется обратно.
	if _, _, err := parseCursor(
		"2026-12-20 08:33:46.911786+00:00|" + testUUID1); err != nil {
		t.Fatalf("DB cursor rejected: %v", err)
	}

	after, err := cursorAfter(c1Later, c1)
	if err != nil || !after {
		t.Fatalf("same timestamp: higher uuid must be later (%v, %v)", after, err)
	}
	after, err = cursorAfter(c1, c1Later)
	if err != nil || after {
		t.Fatalf("same timestamp: lower uuid must not be later (%v, %v)", after, err)
	}
	after, err = cursorAfter(c2, c1Later)
	if err != nil || !after {
		t.Fatalf("newer timestamp must be later (%v, %v)", after, err)
	}
	after, err = cursorAfter(c1, c1)
	if err != nil || after {
		t.Fatalf("equal cursor must not be later (%v, %v)", after, err)
	}
	if after, err = cursorAfter(c1, "broken"); err != nil || after {
		t.Fatalf("broken second cursor: after=%v err=%v", after, err)
	}
	if _, err = cursorAfter("broken", c1); err == nil {
		t.Fatal("broken first cursor must fail")
	}
}

func makeLogEntry(eventID, cursor string) logEntry {
	raw, _ := json.Marshal(map[string]any{
		"event_id": eventID,
		"type":     "message.created",
		"ts":       "2026-12-20T10:00:00Z",
		"data":     map[string]any{"conversation_key": "direct:2"},
	})
	entry := logEntry{Event: raw, Cursor: cursor}
	meta, err := parseEventMeta(raw)
	if err == nil {
		entry.meta = meta
	}
	return entry
}

func replayIDs(events [][]byte) []string {
	ids := make([]string, 0, len(events))
	for _, raw := range events {
		meta, err := parseEventMeta(raw)
		if err != nil {
			ids = append(ids, "<invalid>")
			continue
		}
		ids = append(ids, meta.EventID)
	}
	return ids
}

func TestComputeReplay(t *testing.T) {
	t0 := time.Date(2026, 12, 20, 10, 0, 0, 0, time.UTC)
	c1 := testCursor(t0, testUUID1)
	c2 := testCursor(t0.Add(time.Second), testUUID2)
	c3 := testCursor(t0.Add(2*time.Second), testUUID3)
	cOld := testCursor(t0.Add(-time.Hour), testUUID1)
	// Журнал хранит новые записи первыми.
	entries := []logEntry{
		makeLogEntry("e3", c3),
		makeLogEntry("e2", c2),
		makeLogEntry("e1", c1),
	}

	events, resync, err := computeReplay(entries, c1, "")
	if err != nil || resync {
		t.Fatalf("after c1: resync=%v err=%v", resync, err)
	}
	if got := strings.Join(replayIDs(events), ","); got != "e2,e3" {
		t.Fatalf("after c1: got %q, want e2,e3", got)
	}

	events, resync, err = computeReplay(entries, "", "e2")
	if err != nil || resync {
		t.Fatalf("after_event_id e2: resync=%v err=%v", resync, err)
	}
	if got := strings.Join(replayIDs(events), ","); got != "e3" {
		t.Fatalf("after_event_id e2: got %q, want e3", got)
	}

	events, resync, err = computeReplay(entries, "", "e3")
	if err != nil || resync || len(events) != 0 {
		t.Fatalf("after_event_id newest: events=%v resync=%v err=%v", events, resync, err)
	}

	// after_event_id не найден → требуется HTTP resync.
	if events, resync, err = computeReplay(entries, "", "missing"); err != nil ||
		!resync || len(events) != 0 {
		t.Fatalf("unknown after_event_id: events=%v resync=%v err=%v", events, resync, err)
	}

	// Курсор старше самой старой записи журнала → resync, без досылки.
	if events, resync, err = computeReplay(entries, cOld, ""); err != nil ||
		!resync || len(events) != 0 {
		t.Fatalf("old cursor: events=%v resync=%v err=%v", events, resync, err)
	}

	// Пустой журнал при заданном курсоре → resync (нельзя гарантировать
	// отсутствие пропусков).
	if events, resync, err = computeReplay(nil, c1, ""); err != nil ||
		!resync || len(events) != 0 {
		t.Fatalf("empty log: events=%v resync=%v err=%v", events, resync, err)
	}

	// Без курсора и after_event_id досылка не нужна.
	if events, resync, err = computeReplay(entries, "", ""); err != nil ||
		resync || len(events) != 0 {
		t.Fatalf("no cursor: events=%v resync=%v err=%v", events, resync, err)
	}

	// Некорректный курсор — ошибка.
	if _, _, err = computeReplay(entries, "garbage", ""); err == nil {
		t.Fatal("invalid cursor must return error")
	}

	// Курсор между записями.
	events, resync, err = computeReplay(entries, c2, "")
	if err != nil || resync || strings.Join(replayIDs(events), ",") != "e3" {
		t.Fatalf("after c2: %v %v %v", replayIDs(events), resync, err)
	}

	// Удаление старого сообщения получает курсор времени удаления и не
	// обрывает replay: после c1 должны прийти m2.created и m1.deleted.
	cDel := testCursor(t0.Add(3*time.Second), testUUID1)
	withDelete := []logEntry{
		makeLogEntry("m1:deleted", cDel),
		makeLogEntry("m2:created", c2),
		makeLogEntry("m1:created", c1),
	}
	events, resync, err = computeReplay(withDelete, c1, "")
	if err != nil || resync {
		t.Fatalf("delete replay: resync=%v err=%v", resync, err)
	}
	if got := strings.Join(replayIDs(events), ","); got != "m2:created,m1:deleted" {
		t.Fatalf("delete replay: got %q, want m2:created,m1:deleted", got)
	}
}

func TestAllowCommand(t *testing.T) {
	hub := &Hub{cfg: Config{
		MaxSubscriptions:   50,
		SendQueueSize:      4,
		MaxCommandsPerSec:  2,
		RateLimitHardClose: 4,
	}}
	conn := newConn("c1", nil, hub, &AuthIdentity{UserID: 1}, nil)
	now := time.Now()
	for i := 0; i < 2; i++ {
		allowed, hard := conn.allowCommand(now)
		if !allowed || hard {
			t.Fatalf("call %d: allowed=%v hard=%v", i+1, allowed, hard)
		}
	}
	for _, wantHard := range []bool{false, false, true} {
		allowed, hard := conn.allowCommand(now)
		if allowed || hard != wantHard {
			t.Fatalf("over limit: allowed=%v hard=%v, want hard=%v",
				allowed, hard, wantHard)
		}
	}
	// Через секунду окно очищается.
	allowed, hard := conn.allowCommand(now.Add(1500 * time.Millisecond))
	if !allowed || hard {
		t.Fatalf("after window: allowed=%v hard=%v", allowed, hard)
	}
}

func TestPeekRequestID(t *testing.T) {
	cases := map[string]string{
		`{"type":"ping","request_id":"r-1"}`:               "r-1",
		`{"type":"ping"}`:                                  "",
		`{"type":"ping","request_id":null}`:                "",
		`{"type":"ping","request_id":12}`:                  "",
		`{bad json`:                                        "",
		`{"request_id":"` + strings.Repeat("x", 65) + `"}`: "",
	}
	for frame, want := range cases {
		if got := peekRequestID([]byte(frame)); got != want {
			t.Fatalf("peekRequestID(%s) = %q, want %q", frame, got, want)
		}
	}
}

func TestExtractCredentialsAndCheckOrigin(t *testing.T) {
	r := httptest.NewRequest(http.MethodGet, "http://host/ws/v1/", nil)
	r.Header.Set("Authorization", "Bearer ctd_from_header")
	creds := extractCredentials(r)
	if creds.Token != "ctd_from_header" || creds.viaCookie {
		t.Fatalf("header creds: %+v", creds)
	}

	r = httptest.NewRequest(http.MethodGet, "http://host/ws/v1/", nil)
	r.Header.Set("Sec-WebSocket-Protocol", "constanta.v1, bearer.ctd_from_proto")
	creds = extractCredentials(r)
	if creds.Token != "ctd_from_proto" || creds.Subprotocol != "constanta.v1" {
		t.Fatalf("subprotocol creds: %+v", creds)
	}

	r = httptest.NewRequest(http.MethodGet, "http://host/ws/v1/", nil)
	r.Header.Set("Sec-WebSocket-Protocol", "constanta.v1")
	r.AddCookie(&http.Cookie{Name: "sessionid", Value: "sess123"})
	creds = extractCredentials(r)
	if creds.Token != "" || creds.SessionID != "sess123" || !creds.viaCookie {
		t.Fatalf("cookie creds: %+v", creds)
	}

	// Приоритет: заголовок Authorization важнее субпротокола и cookie.
	r = httptest.NewRequest(http.MethodGet, "http://host/ws/v1/", nil)
	r.Header.Set("Authorization", "Bearer ctd_header")
	r.Header.Set("Sec-WebSocket-Protocol", "bearer.ctd_proto")
	r.AddCookie(&http.Cookie{Name: "sessionid", Value: "sess"})
	if creds = extractCredentials(r); creds.Token != "ctd_header" {
		t.Fatalf("priority: %+v", creds)
	}

	// Origin: токен — любой Origin (если не задан allowlist), cookie —
	// только same-origin.
	r = httptest.NewRequest(http.MethodGet, "http://constanta.example/ws/v1/", nil)
	r.Header.Set("Origin", "https://evil.example")
	tokenCreds := credentials{Token: "ctd_x"}
	cookieCreds := credentials{SessionID: "s", viaCookie: true}
	if !checkOrigin(r, tokenCreds, nil) {
		t.Fatal("token origin must be allowed without allowlist")
	}
	if checkOrigin(r, cookieCreds, nil) {
		t.Fatal("cookie cross-origin must be rejected")
	}
	r.Header.Set("Origin", "https://constanta.example")
	if !checkOrigin(r, cookieCreds, nil) {
		t.Fatal("cookie same-origin must be allowed")
	}
	r.Header.Set("Origin", "https://evil.example")
	if checkOrigin(r, tokenCreds, []string{"https://app.example"}) {
		t.Fatal("allowlist must reject other origin")
	}
	r.Header.Set("Origin", "https://app.example")
	if !checkOrigin(r, tokenCreds, []string{"https://app.example"}) {
		t.Fatal("allowlist must accept listed origin")
	}
	r.Header.Del("Origin")
	if !checkOrigin(r, cookieCreds, []string{"https://app.example"}) {
		t.Fatal("empty origin must be allowed")
	}
}

func TestBuildDSN(t *testing.T) {
	driver, dsn, err := buildDSN("sqlite:///db.sqlite3")
	if err != nil || driver != "sqlite" || !strings.HasPrefix(dsn, "file:db.sqlite3?") {
		t.Fatalf("sqlite relative: %q %q %v", driver, dsn, err)
	}
	driver, dsn, err = buildDSN(`sqlite:///C:\data\constanta.sqlite3`)
	if err != nil || driver != "sqlite" || dsn != "file:/C:/data/constanta.sqlite3?_pragma=busy_timeout(5000)&_pragma=foreign_keys(1)" {
		t.Fatalf("sqlite windows: %q %q %v", driver, dsn, err)
	}
	driver, dsn, err = buildDSN("mysql://user:pass@db.example/constanta")
	if err != nil || driver != "mysql" || !strings.Contains(dsn, "tcp(db.example:3306)/constanta") ||
		!strings.Contains(dsn, "charset=utf8mb4") {
		t.Fatalf("mysql: %q %q %v", driver, dsn, err)
	}
	driver, dsn, err = buildDSN("mysql+pymysql://user:pass@127.0.0.1:3307/db?charset=utf8mb4")
	if err != nil || driver != "mysql" || !strings.Contains(dsn, "tcp(127.0.0.1:3307)/db") {
		t.Fatalf("mysql+pymysql: %q %q %v", driver, dsn, err)
	}
	if _, _, err = buildDSN("sqlite:db.sqlite3"); err == nil {
		t.Fatal("sqlite: must be rejected")
	}
	if _, _, err = buildDSN("postgres://u:p@localhost/db"); err == nil {
		t.Fatal("postgres must be rejected")
	}
}

func TestAuthCloseCodeAndHelpers(t *testing.T) {
	cases := []struct {
		err  *APIError
		code int
	}{
		{nil, 0},
		{&APIError{Status: 401, Code: "invalid_token"}, 4401},
		{&APIError{Status: 401, Code: "token_revoked"}, 4401},
		{&APIError{Status: 403, Code: "forbidden"}, 4403},
		{&APIError{Status: 500, Code: "internal_error"}, 1011},
		{&APIError{Status: 503, Code: "internal_error"}, 1011},
	}
	for _, tc := range cases {
		if got := authCloseCode(tc.err); got != tc.code {
			t.Fatalf("authCloseCode(%+v) = %d, want %d", tc.err, got, tc.code)
		}
	}
	body := authErrorBody(&APIError{Status: 403, Code: "forbidden", Message: "no"})
	errObj, ok := body["error"].(map[string]any)
	if !ok || errObj["code"] != "forbidden" || errObj["message"] != "no" {
		t.Fatalf("authErrorBody: %#v", body)
	}
	if got := logKey(7, "direct:2"); got != "constanta:ws:log:7:direct:2" {
		t.Fatalf("logKey: %s", got)
	}
}

func TestFormatCursorFromDB(t *testing.T) {
	got, err := formatCursorFromDB(
		"2026-12-20 08:33:46.911786",
		strings.ReplaceAll(strings.ToUpper(testUUID1), "-", ""),
	)
	if err != nil {
		t.Fatalf("formatCursorFromDB: %v", err)
	}
	want := "2026-12-20T08:33:46.911786+00:00|" + testUUID1
	if got != want {
		t.Fatalf("cursor = %q, want %q", got, want)
	}
	got, err = formatCursorFromDB("2026-12-20 08:33:46", strings.ReplaceAll(testUUID2, "-", ""))
	if err != nil || got != "2026-12-20T08:33:46+00:00|"+testUUID2 {
		t.Fatalf("cursor without fraction = %q (%v)", got, err)
	}
	if _, err = formatCursorFromDB("not-a-date", testUUID1); err == nil {
		t.Fatal("bad DB time must fail")
	}
}

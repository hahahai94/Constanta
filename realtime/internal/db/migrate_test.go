package db

import (
	"context"
	"database/sql"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func openSQLite(t *testing.T) *sql.DB {
	t.Helper()
	path := filepath.Join(t.TempDir(), "migrate-test.sqlite3")
	db, driver, err := Open("sqlite:///" + filepath.ToSlash(path))
	if err != nil {
		t.Fatalf("open sqlite: %v", err)
	}
	if driver != "sqlite" {
		t.Fatalf("driver = %q", driver)
	}
	t.Cleanup(func() { _ = db.Close() })
	return db
}

func seedUsersAndMessage(t *testing.T, db *sql.DB) {
	t.Helper()
	for _, stmt := range []string{
		`INSERT INTO users (id, password, is_superuser, username, first_name, last_name,
			email, is_staff, is_active, date_joined, bio, ban_reason, api_key_prefix, is_bot)
			VALUES (1, 'hash1', 0, 'alice', '', '', '', 0, 1,
			'2026-12-20 08:00:00', '', '', '', 0)`,
		`INSERT INTO users (id, password, is_superuser, username, first_name, last_name,
			email, is_staff, is_active, date_joined, bio, ban_reason, api_key_prefix, is_bot)
			VALUES (2, 'hash2', 0, 'bob', '', '', '', 0, 1,
			'2026-12-20 08:00:00', '', '', '', 0)`,
		`INSERT INTO messages (id, mentions, content, attachment_type, attachment_hash,
			attachment_original_name, attachment_size, is_read, is_deleted, created_at,
			updated_at, receiver_id, sender_id)
			VALUES ('aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', '[]', 'kept across upgrade', 'none',
			'', '', 0, 0, 0, '2026-12-20 09:00:00', '2026-12-20 09:00:00', 2, 1)`,
	} {
		if _, err := db.Exec(stmt); err != nil {
			t.Fatalf("seed %q: %v", stmt, err)
		}
	}
}

func TestSplitSQLStatements(t *testing.T) {
	raw := `
		-- comment; ignored
		CREATE TABLE t (id INT, note TEXT DEFAULT 'a;b');
		/* block; comment */
		INSERT INTO t VALUES (1, 'it''s;fine');
	`
	statements, err := splitSQLStatements(raw)
	if err != nil {
		t.Fatal(err)
	}
	if len(statements) != 2 {
		t.Fatalf("statements = %d: %#v", len(statements), statements)
	}
	if !strings.Contains(statements[1], "it''s;fine") {
		t.Fatalf("quoted semicolon split: %q", statements[1])
	}
}

func TestSQLiteMigrationUpgradePreservesData(t *testing.T) {
	ctx := context.Background()
	db := openSQLite(t)

	migrations, err := Migrations()
	if err != nil {
		t.Fatalf("migrations: %v", err)
	}
	if len(migrations) < 2 {
		t.Fatalf("want at least 2 migrations, got %d", len(migrations))
	}

	applied, err := Apply(ctx, db, "sqlite", Options{TargetVersion: 1})
	if err != nil {
		t.Fatalf("apply v1: %v", err)
	}
	if len(applied) != 1 || applied[0].Version != 1 {
		t.Fatalf("applied = %+v", applied)
	}
	statuses, err := Status(ctx, db, "sqlite")
	if err != nil {
		t.Fatal(err)
	}
	if !statuses[0].Applied || statuses[1].Applied {
		t.Fatalf("status after v1 = %+v", statuses)
	}

	seedUsersAndMessage(t, db)
	var count int
	if err := db.QueryRow(`SELECT COUNT(*) FROM sqlite_master WHERE type='index'
		AND name='idx_go_messages_sender_created'`).Scan(&count); err != nil {
		t.Fatal(err)
	}
	if count != 0 {
		t.Fatalf("v2 index exists before v2")
	}

	applied, err = Apply(ctx, db, "sqlite", Options{})
	if err != nil {
		t.Fatalf("apply v2: %v", err)
	}
	if len(applied) != 1 || applied[0].Version != 2 {
		t.Fatalf("applied = %+v", applied)
	}
	var content string
	if err := db.QueryRow(`SELECT COUNT(*) FROM users`).Scan(&count); err != nil {
		t.Fatal(err)
	}
	if count != 2 {
		t.Fatalf("users after upgrade = %d", count)
	}
	if err := db.QueryRow(`SELECT content FROM messages WHERE id = 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'`).
		Scan(&content); err != nil {
		t.Fatal(err)
	}
	if content != "kept across upgrade" {
		t.Fatalf("message content = %q", content)
	}
	if err := db.QueryRow(`SELECT COUNT(*) FROM sqlite_master WHERE type='index'
		AND name='idx_go_messages_sender_created'`).Scan(&count); err != nil {
		t.Fatal(err)
	}
	if count != 1 {
		t.Fatalf("v2 index count = %d", count)
	}
	// Index is usable and still returns the preserved row.
	if err := db.QueryRow(`SELECT COUNT(*) FROM messages INDEXED BY idx_go_messages_sender_created
		WHERE sender_id = 1`).Scan(&count); err != nil {
		t.Fatal(err)
	}
	if count != 1 {
		t.Fatalf("indexed sender rows = %d", count)
	}

	// Second run is a no-op and status reports all migrations applied with
	// checksums matching the embedded files.
	applied, err = Apply(ctx, db, "sqlite", Options{})
	if err != nil {
		t.Fatalf("re-apply: %v", err)
	}
	if len(applied) != 0 {
		t.Fatalf("re-apply = %+v", applied)
	}
	statuses, err = Status(ctx, db, "sqlite")
	if err != nil {
		t.Fatal(err)
	}
	for _, item := range statuses {
		if !item.Applied {
			t.Fatalf("migration %d pending after apply", item.Version)
		}
	}
	for i, migration := range migrations {
		if statuses[i].Checksum != migration.Checksum || statuses[i].Name != migration.Name {
			t.Fatalf("status mismatch at %d: %+v vs %+v", i, statuses[i], migration)
		}
	}
	var storedChecksum string
	if err := db.QueryRow(`SELECT checksum FROM go_schema_migrations WHERE version = 2`).
		Scan(&storedChecksum); err != nil {
		t.Fatal(err)
	}
	if storedChecksum != migrations[1].Checksum {
		t.Fatalf("stored checksum = %q, want %q", storedChecksum, migrations[1].Checksum)
	}
	// The checksum guard rejects a modified tracking row.
	if _, err := db.Exec(`UPDATE go_schema_migrations SET checksum = 'tampered' WHERE version = 1`); err != nil {
		t.Fatal(err)
	}
	if _, err := Apply(ctx, db, "sqlite", Options{}); err == nil || !strings.Contains(err.Error(), "checksum mismatch") {
		t.Fatalf("checksum tamper error = %v", err)
	}
}

func TestMySQLMigrationUpgradePreservesData(t *testing.T) {
	rawURL := strings.TrimSpace(os.Getenv("TEST_MYSQL_URL"))
	if rawURL == "" {
		t.Skip("TEST_MYSQL_URL is not set")
	}
	ctx := context.Background()
	db, driver, err := Open(rawURL)
	if err != nil {
		t.Fatalf("open mysql: %v", err)
	}
	defer db.Close()
	if driver != "mysql" {
		t.Fatalf("driver = %q", driver)
	}
	// Dedicated disposable test database: reset owned tables only.
	tables := []string{
		"message_client_requests", "notifications", "direct_conversations",
		"channel_members", "group_members", "messages", "channels", "groups",
		"device_tokens", "django_session", "users_bannedip", "users",
		"go_schema_migrations",
	}
	if _, err := db.Exec(`SET FOREIGN_KEY_CHECKS=0`); err != nil {
		t.Fatal(err)
	}
	for _, table := range tables {
		if _, err := db.Exec(`DROP TABLE IF EXISTS ` + table); err != nil {
			t.Fatalf("drop %s: %v", table, err)
		}
	}
	if _, err := db.Exec(`SET FOREIGN_KEY_CHECKS=1`); err != nil {
		t.Fatal(err)
	}
	if _, err := Apply(ctx, db, driver, Options{TargetVersion: 1}); err != nil {
		t.Fatalf("apply v1: %v", err)
	}
	seedUsersAndMessage(t, db)
	if _, err := Apply(ctx, db, driver, Options{}); err != nil {
		t.Fatalf("apply v2: %v", err)
	}
	var count int
	var content string
	if err := db.QueryRow(`SELECT COUNT(*) FROM users`).Scan(&count); err != nil {
		t.Fatal(err)
	}
	if count != 2 {
		t.Fatalf("users after upgrade = %d", count)
	}
	if err := db.QueryRow(`SELECT content FROM messages WHERE id = 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'`).
		Scan(&content); err != nil {
		t.Fatal(err)
	}
	if content != "kept across upgrade" {
		t.Fatalf("message content = %q", content)
	}
	if err := db.QueryRow(`SELECT COUNT(*) FROM information_schema.statistics
		WHERE table_schema = DATABASE() AND table_name = 'messages'
		AND index_name = 'idx_go_messages_sender_created'`).Scan(&count); err != nil {
		t.Fatal(err)
	}
	if count == 0 {
		t.Fatal("v2 index missing in mysql")
	}
	applied, err := Apply(ctx, db, driver, Options{})
	if err != nil {
		t.Fatalf("re-apply: %v", err)
	}
	if len(applied) != 0 {
		t.Fatalf("re-apply = %+v", applied)
	}
	statuses, err := Status(ctx, db, driver)
	if err != nil {
		t.Fatal(err)
	}
	for _, item := range statuses {
		if !item.Applied {
			t.Fatalf("mysql migration %d pending", item.Version)
		}
	}
}

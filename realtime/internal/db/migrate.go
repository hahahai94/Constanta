package db

import (
	"context"
	"crypto/sha256"
	"database/sql"
	"embed"
	"encoding/hex"
	"errors"
	"fmt"
	"io/fs"
	"log"
	"sort"
	"strconv"
	"strings"
	"time"
)

//go:embed sql/sqlite/*.sql sql/mysql/*.sql
var migrationFiles embed.FS

const migrationsLockName = "constanta_go_schema_migrations"

// Migration is one versioned schema step with separate SQL statements for
// SQLite and MySQL. Checksum covers both dialects so an edited migration is
// rejected after it has been applied.
type Migration struct {
	Version  int64
	Name     string
	Checksum string
	sqlite   []string
	mysql    []string
}

// MigrationStatus describes one migration and whether it is applied.
type MigrationStatus struct {
	Version     int64
	Name        string
	Checksum    string
	Applied     bool
	AppliedAt   string
	ExecutionMS int64
}

// Options controls Apply. TargetVersion=0 applies every pending migration;
// a positive target stops after that version.
type Options struct {
	TargetVersion int64
	Logger        *log.Logger
}

// AppliedMigration reports a migration completed by this Apply call.
type AppliedMigration struct {
	Version     int64
	Name        string
	ExecutionMS int64
}

// Migrations returns the embedded migrations ordered by version.
func Migrations() ([]Migration, error) {
	sqlite, err := loadDialect("sqlite")
	if err != nil {
		return nil, err
	}
	mysql, err := loadDialect("mysql")
	if err != nil {
		return nil, err
	}
	versions := make(map[int64]bool, len(sqlite))
	for version := range sqlite {
		versions[version] = true
	}
	for version := range mysql {
		if !versions[version] {
			return nil, fmt.Errorf("migration %d exists for mysql but not sqlite", version)
		}
	}
	ordered := make([]int64, 0, len(versions))
	for version := range versions {
		ordered = append(ordered, version)
	}
	sort.Slice(ordered, func(i, j int) bool { return ordered[i] < ordered[j] })
	out := make([]Migration, 0, len(ordered))
	for _, version := range ordered {
		left := sqlite[version]
		right, ok := mysql[version]
		if !ok {
			return nil, fmt.Errorf("migration %d exists for sqlite but not mysql", version)
		}
		if left.Name != right.Name {
			return nil, fmt.Errorf(
				"migration %d name mismatch: sqlite=%q mysql=%q",
				version, left.Name, right.Name)
		}
		checksum := migrationChecksum(left, right)
		out = append(out, Migration{
			Version:  version,
			Name:     left.Name,
			Checksum: checksum,
			sqlite:   left.Statements,
			mysql:    right.Statements,
		})
	}
	return out, nil
}

type dialectSource struct {
	Name       string
	Statements []string
	Raw        string
}

func loadDialect(dialect string) (map[int64]dialectSource, error) {
	dir := "sql/" + dialect
	entries, err := fs.ReadDir(migrationFiles, dir)
	if err != nil {
		return nil, fmt.Errorf("read embedded %s migrations: %w", dialect, err)
	}
	out := make(map[int64]dialectSource, len(entries))
	for _, entry := range entries {
		if entry.IsDir() || !strings.HasSuffix(entry.Name(), ".sql") {
			continue
		}
		base := strings.TrimSuffix(entry.Name(), ".sql")
		versionPart, name, ok := strings.Cut(base, "_")
		if !ok || name == "" {
			return nil, fmt.Errorf("bad migration filename %s/%s", dir, entry.Name())
		}
		version, err := strconv.ParseInt(versionPart, 10, 64)
		if err != nil || version <= 0 {
			return nil, fmt.Errorf("bad migration version in %s/%s", dir, entry.Name())
		}
		if _, exists := out[version]; exists {
			return nil, fmt.Errorf("duplicate migration version %d for %s", version, dialect)
		}
		raw, err := migrationFiles.ReadFile(dir + "/" + entry.Name())
		if err != nil {
			return nil, fmt.Errorf("read %s/%s: %w", dir, entry.Name(), err)
		}
		statements, err := splitSQLStatements(string(raw))
		if err != nil {
			return nil, fmt.Errorf("%s/%s: %w", dir, entry.Name(), err)
		}
		out[version] = dialectSource{Name: name, Raw: string(raw), Statements: statements}
	}
	if len(out) == 0 {
		return nil, fmt.Errorf("no embedded %s migrations", dialect)
	}
	return out, nil
}

func migrationChecksum(sqlite, mysql dialectSource) string {
	h := sha256.New()
	_, _ = h.Write([]byte("sqlite\x00"))
	_, _ = h.Write([]byte(normalizeForChecksum(sqlite.Raw)))
	_, _ = h.Write([]byte("\x00mysql\x00"))
	_, _ = h.Write([]byte(normalizeForChecksum(mysql.Raw)))
	return hex.EncodeToString(h.Sum(nil))
}

func normalizeForChecksum(raw string) string {
	raw = strings.ReplaceAll(raw, "\r\n", "\n")
	return strings.TrimSpace(raw)
}

// splitSQLStatements splits a migration file into statements while ignoring
// comments and semicolons inside strings/identifiers. The migration files are
// simple DDL, so this intentionally supports only the common SQL quoting rules.
func splitSQLStatements(raw string) ([]string, error) {
	var (
		out          []string
		current      strings.Builder
		quote        byte
		lineComment  bool
		blockComment bool
	)
	flush := func() error {
		statement := strings.TrimSpace(current.String())
		current.Reset()
		if statement == "" {
			return nil
		}
		out = append(out, statement)
		return nil
	}
	for i := 0; i < len(raw); i++ {
		ch := raw[i]
		if lineComment {
			if ch == '\n' {
				lineComment = false
			}
			continue
		}
		if blockComment {
			if ch == '*' && i+1 < len(raw) && raw[i+1] == '/' {
				blockComment = false
				i++
			}
			continue
		}
		if quote != 0 {
			current.WriteByte(ch)
			if ch == quote {
				if i+1 < len(raw) && raw[i+1] == quote {
					current.WriteByte(raw[i+1])
					i++
					continue
				}
				if ch != '`' || true {
					quote = 0
				}
			} else if ch == '\\' && quote != '`' && i+1 < len(raw) {
				current.WriteByte(raw[i+1])
				i++
			}
			continue
		}
		if ch == '-' && i+1 < len(raw) && raw[i+1] == '-' {
			lineComment = true
			i++
			continue
		}
		if ch == '/' && i+1 < len(raw) && raw[i+1] == '*' {
			blockComment = true
			i++
			continue
		}
		if ch == '\'' || ch == '"' || ch == '`' {
			quote = ch
			current.WriteByte(ch)
			continue
		}
		if ch == ';' {
			if err := flush(); err != nil {
				return nil, err
			}
			continue
		}
		current.WriteByte(ch)
	}
	if quote != 0 {
		return nil, errors.New("unterminated SQL quote")
	}
	if err := flush(); err != nil {
		return nil, err
	}
	return out, nil
}

func isMySQL(driver string) bool {
	switch strings.ToLower(strings.TrimSpace(driver)) {
	case "mysql", "mariadb":
		return true
	default:
		return false
	}
}

func isSQLite(driver string) bool {
	switch strings.ToLower(strings.TrimSpace(driver)) {
	case "sqlite", "sqlite3":
		return true
	default:
		return false
	}
}

func versionTableSQL(driver string) string {
	if isMySQL(driver) {
		return `CREATE TABLE IF NOT EXISTS go_schema_migrations (
			version BIGINT NOT NULL PRIMARY KEY,
			name VARCHAR(255) NOT NULL,
			checksum CHAR(64) NOT NULL,
			applied_at DATETIME(6) NOT NULL,
			execution_ms BIGINT NOT NULL
		) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci`
	}
	return `CREATE TABLE IF NOT EXISTS go_schema_migrations (
		version BIGINT NOT NULL PRIMARY KEY,
		name VARCHAR(255) NOT NULL,
		checksum CHAR(64) NOT NULL,
		applied_at DATETIME NOT NULL,
		execution_ms BIGINT NOT NULL
	)`
}

// Apply runs pending migrations against db. It works on both an existing
// Django-created database (baseline DDL is IF NOT EXISTS and preserves all
// rows) and a fresh database owned by the Go service.
func Apply(ctx context.Context, db *sql.DB, driver string, opts Options) ([]AppliedMigration, error) {
	if db == nil {
		return nil, errors.New("nil database")
	}
	if !isMySQL(driver) && !isSQLite(driver) {
		return nil, fmt.Errorf("unsupported migration driver %q", driver)
	}
	migrations, err := Migrations()
	if err != nil {
		return nil, err
	}
	conn, err := db.Conn(ctx)
	if err != nil {
		return nil, fmt.Errorf("acquire migration connection: %w", err)
	}
	defer conn.Close()

	if isMySQL(driver) {
		var acquired sql.NullInt64
		if err := conn.QueryRowContext(ctx, `SELECT GET_LOCK(?, 30)`, migrationsLockName).Scan(&acquired); err != nil {
			return nil, fmt.Errorf("acquire mysql migration lock: %w", err)
		}
		if !acquired.Valid || acquired.Int64 != 1 {
			return nil, errors.New("timed out waiting for mysql migration lock")
		}
		defer func() {
			_, _ = conn.ExecContext(context.Background(), `SELECT RELEASE_LOCK(?)`, migrationsLockName)
		}()
	}

	if _, err := conn.ExecContext(ctx, versionTableSQL(driver)); err != nil {
		return nil, fmt.Errorf("create go_schema_migrations: %w", err)
	}
	applied, err := loadApplied(ctx, conn)
	if err != nil {
		return nil, err
	}
	known := make(map[int64]string, len(migrations))
	for _, migration := range migrations {
		known[migration.Version] = migration.Name
	}
	for version, row := range applied {
		name, ok := known[version]
		if !ok {
			return nil, fmt.Errorf(
				"database has applied migration %d (%s) unknown to this binary",
				version, row.Name)
		}
		if row.Name != name {
			return nil, fmt.Errorf(
				"migration %d name mismatch: database=%q binary=%q",
				version, row.Name, name)
		}
	}
	for _, migration := range migrations {
		if row, ok := applied[migration.Version]; ok {
			if row.Checksum != migration.Checksum {
				return nil, fmt.Errorf(
					"migration %d checksum mismatch: database=%s binary=%s",
					migration.Version, row.Checksum, migration.Checksum)
			}
		}
	}

	completed := make([]AppliedMigration, 0, len(migrations))
	for _, migration := range migrations {
		if opts.TargetVersion > 0 && migration.Version > opts.TargetVersion {
			break
		}
		if _, ok := applied[migration.Version]; ok {
			continue
		}
		started := time.Now()
		if opts.Logger != nil {
			opts.Logger.Printf("applying migration %04d_%s", migration.Version, migration.Name)
		}
		if err := applyOne(ctx, conn, driver, migration); err != nil {
			return completed, fmt.Errorf(
				"migration %04d_%s failed: %w", migration.Version, migration.Name, err)
		}
		elapsed := time.Since(started).Milliseconds()
		if elapsed < 0 {
			elapsed = 0
		}
		if _, err := conn.ExecContext(ctx, `INSERT INTO go_schema_migrations
			(version, name, checksum, applied_at, execution_ms) VALUES (?, ?, ?, ?, ?)`,
			migration.Version, migration.Name, migration.Checksum,
			formatMigrationTime(time.Now().UTC()), elapsed); err != nil {
			return completed, fmt.Errorf("record migration %d: %w", migration.Version, err)
		}
		completed = append(completed, AppliedMigration{
			Version:     migration.Version,
			Name:        migration.Name,
			ExecutionMS: elapsed,
		})
	}
	return completed, nil
}

type appliedRow struct {
	Name     string
	Checksum string
}

func loadApplied(ctx context.Context, conn *sql.Conn) (map[int64]appliedRow, error) {
	rows, err := conn.QueryContext(ctx, `SELECT version, name, checksum FROM go_schema_migrations`)
	if err != nil {
		return nil, fmt.Errorf("read go_schema_migrations: %w", err)
	}
	defer rows.Close()
	out := make(map[int64]appliedRow)
	for rows.Next() {
		var version int64
		var row appliedRow
		if err := rows.Scan(&version, &row.Name, &row.Checksum); err != nil {
			return nil, fmt.Errorf("scan go_schema_migrations: %w", err)
		}
		out[version] = row
	}
	if err := rows.Err(); err != nil {
		return nil, fmt.Errorf("iterate go_schema_migrations: %w", err)
	}
	return out, nil
}

func applyOne(ctx context.Context, conn *sql.Conn, driver string, migration Migration) error {
	statements := migration.sqlite
	if isMySQL(driver) {
		statements = migration.mysql
	}
	if isSQLite(driver) {
		tx, err := conn.BeginTx(ctx, nil)
		if err != nil {
			return fmt.Errorf("begin sqlite migration tx: %w", err)
		}
		for idx, statement := range statements {
			if _, err := tx.ExecContext(ctx, statement); err != nil {
				_ = tx.Rollback()
				return fmt.Errorf("statement %d: %w", idx+1, err)
			}
		}
		if err := tx.Commit(); err != nil {
			return fmt.Errorf("commit sqlite migration: %w", err)
		}
		return nil
	}
	for idx, statement := range statements {
		if err := executeMySQLStatement(ctx, conn, statement); err != nil {
			return fmt.Errorf("statement %d: %w", idx+1, err)
		}
	}
	return nil
}

func executeMySQLStatement(ctx context.Context, conn *sql.Conn, statement string) error {
	trimmed := strings.TrimSpace(statement)
	upper := strings.ToUpper(strings.Join(strings.Fields(trimmed), " "))
	if strings.HasPrefix(upper, "CREATE INDEX ") || strings.HasPrefix(upper, "CREATE UNIQUE INDEX ") {
		indexName, tableName, ok := parseCreateIndexHeader(trimmed)
		if ok {
			exists, err := mysqlIndexExists(ctx, conn, tableName, indexName)
			if err != nil {
				return err
			}
			if exists {
				return nil
			}
		}
		trimmed = stripIfNotExists(trimmed)
	}
	_, err := conn.ExecContext(ctx, trimmed)
	return err
}

// parseCreateIndexHeader parses CREATE [UNIQUE] INDEX [IF NOT EXISTS] name ON table ...
func parseCreateIndexHeader(statement string) (indexName, tableName string, ok bool) {
	fields := strings.Fields(statement)
	i := 0
	if i >= len(fields) || !strings.EqualFold(fields[i], "CREATE") {
		return "", "", false
	}
	i++
	if i < len(fields) && strings.EqualFold(fields[i], "UNIQUE") {
		i++
	}
	if i >= len(fields) || !strings.EqualFold(fields[i], "INDEX") {
		return "", "", false
	}
	i++
	if i+2 < len(fields) && strings.EqualFold(fields[i], "IF") &&
		strings.EqualFold(fields[i+1], "NOT") && strings.EqualFold(fields[i+2], "EXISTS") {
		i += 3
	}
	if i >= len(fields) {
		return "", "", false
	}
	indexName = strings.Trim(fields[i], "`\"")
	i++
	if i >= len(fields) || !strings.EqualFold(fields[i], "ON") {
		return "", "", false
	}
	i++
	if i >= len(fields) {
		return "", "", false
	}
	tableName = strings.Trim(fields[i], "`\"")
	return indexName, tableName, indexName != "" && tableName != ""
}

func stripIfNotExists(statement string) string {
	fields := strings.Fields(statement)
	if len(fields) < 6 {
		return statement
	}
	start := 0
	if strings.EqualFold(fields[start], "CREATE") {
		start++
	}
	if start < len(fields) && strings.EqualFold(fields[start], "UNIQUE") {
		start++
	}
	if start < len(fields) && strings.EqualFold(fields[start], "INDEX") {
		start++
	}
	if start+2 < len(fields) && strings.EqualFold(fields[start], "IF") &&
		strings.EqualFold(fields[start+1], "NOT") &&
		strings.EqualFold(fields[start+2], "EXISTS") {
		// Preserve original formatting outside the keyword slice.
		prefix := strings.Join(fields[:start], " ")
		rest := strings.Join(fields[start+3:], " ")
		return prefix + " " + rest
	}
	return statement
}

func mysqlIndexExists(ctx context.Context, conn *sql.Conn, tableName, indexName string) (bool, error) {
	var count int
	err := conn.QueryRowContext(ctx, `SELECT COUNT(*)
		FROM information_schema.statistics
		WHERE table_schema = DATABASE() AND table_name = ? AND index_name = ?`,
		tableName, indexName).Scan(&count)
	if err != nil {
		return false, fmt.Errorf("check mysql index %s on %s: %w", indexName, tableName, err)
	}
	return count > 0, nil
}

func formatMigrationTime(t time.Time) string {
	return t.UTC().Format("2006-01-02 15:04:05.000000")
}

// Status returns every embedded migration with its applied state. It is
// read-only with respect to application tables; the tracking table is only
// created when Apply runs, so Status on an empty database simply reports all
// migrations as pending.
func Status(ctx context.Context, db *sql.DB, driver string) ([]MigrationStatus, error) {
	if db == nil {
		return nil, errors.New("nil database")
	}
	migrations, err := Migrations()
	if err != nil {
		return nil, err
	}
	exists, err := tableExists(ctx, db, driver, "go_schema_migrations")
	if err != nil {
		return nil, err
	}
	applied := map[int64]struct {
		Checksum    string
		AppliedAt   string
		ExecutionMS int64
	}{}
	if exists {
		rows, err := db.QueryContext(ctx, `SELECT version, checksum, applied_at, execution_ms
			FROM go_schema_migrations`)
		if err != nil {
			return nil, fmt.Errorf("read go_schema_migrations: %w", err)
		}
		for rows.Next() {
			var version, executionMS int64
			var checksum, appliedAt string
			if err := rows.Scan(&version, &checksum, &appliedAt, &executionMS); err != nil {
				rows.Close()
				return nil, fmt.Errorf("scan go_schema_migrations: %w", err)
			}
			applied[version] = struct {
				Checksum    string
				AppliedAt   string
				ExecutionMS int64
			}{Checksum: checksum, AppliedAt: appliedAt, ExecutionMS: executionMS}
		}
		if err := rows.Err(); err != nil {
			rows.Close()
			return nil, fmt.Errorf("iterate go_schema_migrations: %w", err)
		}
		rows.Close()
	}
	out := make([]MigrationStatus, 0, len(migrations))
	for _, migration := range migrations {
		item := MigrationStatus{
			Version:  migration.Version,
			Name:     migration.Name,
			Checksum: migration.Checksum,
		}
		if row, ok := applied[migration.Version]; ok {
			item.Applied = true
			item.AppliedAt = row.AppliedAt
			item.ExecutionMS = row.ExecutionMS
		}
		out = append(out, item)
	}
	return out, nil
}

func tableExists(ctx context.Context, db *sql.DB, driver, table string) (bool, error) {
	var count int
	if isMySQL(driver) {
		if err := db.QueryRowContext(ctx, `SELECT COUNT(*) FROM information_schema.tables
			WHERE table_schema = DATABASE() AND table_name = ?`, table).Scan(&count); err != nil {
			return false, fmt.Errorf("check mysql table %s: %w", table, err)
		}
		return count > 0, nil
	}
	if err := db.QueryRowContext(ctx, `SELECT COUNT(*) FROM sqlite_master
		WHERE type = 'table' AND name = ?`, table).Scan(&count); err != nil {
		return false, fmt.Errorf("check sqlite table %s: %w", table, err)
	}
	return count > 0, nil
}

// ApplyURL opens DATABASE_URL, applies migrations and closes the connection.
// It is used by the migrate CLI and MIGRATE_ON_START.
func ApplyURL(ctx context.Context, databaseURL string, opts Options) ([]AppliedMigration, error) {
	db, driver, err := Open(databaseURL)
	if err != nil {
		return nil, err
	}
	defer db.Close()
	return Apply(ctx, db, driver, opts)
}

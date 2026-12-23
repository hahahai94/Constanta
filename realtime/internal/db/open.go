package db

import (
	"context"
	"database/sql"
	"errors"
	"fmt"
	"net/url"
	"strings"
	"time"

	gomysql "github.com/go-sql-driver/mysql"
	_ "modernc.org/sqlite"
)

// BuildDSN converts DATABASE_URL into a database/sql driver name and DSN.
// It accepts the same forms as Django's dj-database-url for the two backends
// used by the project: sqlite:///path and mysql://user:pass@host:port/db.
func BuildDSN(raw string) (string, string, error) {
	raw = strings.TrimSpace(raw)
	switch {
	case strings.HasPrefix(raw, "sqlite:///"):
		path := strings.TrimPrefix(raw, "sqlite:///")
		if queryIdx := strings.Index(path, "?"); queryIdx >= 0 {
			path = path[:queryIdx]
		}
		if path == "" {
			return "", "", errors.New("empty SQLite path in DATABASE_URL")
		}
		if path == ":memory:" {
			return "sqlite", ":memory:", nil
		}
		dsn := "file:" + filepathSlash(path) +
			"?_pragma=busy_timeout(5000)&_pragma=foreign_keys(1)"
		return "sqlite", dsn, nil
	case strings.HasPrefix(raw, "sqlite:"):
		return "", "", fmt.Errorf("unsupported SQLite URL: %s", raw)
	case strings.HasPrefix(raw, "mysql://"), strings.HasPrefix(raw, "mysql+pymysql://"):
		normalized := strings.Replace(raw, "mysql+pymysql://", "mysql://", 1)
		parsed, err := url.Parse(normalized)
		if err != nil {
			return "", "", fmt.Errorf("invalid DATABASE_URL: %w", err)
		}
		password, _ := parsed.User.Password()
		host := parsed.Host
		if !strings.Contains(host, ":") {
			host += ":3306"
		}
		cfg := gomysql.NewConfig()
		cfg.User = parsed.User.Username()
		cfg.Passwd = password
		cfg.Net = "tcp"
		cfg.Addr = host
		cfg.DBName = strings.TrimPrefix(parsed.Path, "/")
		cfg.Params = map[string]string{"charset": "utf8mb4"}
		cfg.Loc = time.UTC
		cfg.ParseTime = false
		cfg.Timeout = 5 * time.Second
		cfg.ReadTimeout = 10 * time.Second
		cfg.WriteTimeout = 10 * time.Second
		return "mysql", cfg.FormatDSN(), nil
	default:
		return "", "", fmt.Errorf(
			"unsupported DATABASE_URL (use sqlite:/// or mysql://)")
	}
}

func filepathSlash(path string) string {
	path = strings.ReplaceAll(path, "\\", "/")
	if len(path) >= 2 && path[1] == ':' {
		return "/" + path
	}
	return path
}

// Open opens and pings the database selected by DATABASE_URL. SQLite gets a
// busy timeout and foreign-key enforcement matching the Django connection.
func Open(databaseURL string) (*sql.DB, string, error) {
	driver, dsn, err := BuildDSN(databaseURL)
	if err != nil {
		return nil, "", err
	}
	db, err := sql.Open(driver, dsn)
	if err != nil {
		return nil, "", fmt.Errorf("open database: %w", err)
	}
	db.SetMaxOpenConns(8)
	db.SetMaxIdleConns(4)
	db.SetConnMaxLifetime(5 * time.Minute)
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	if err := db.PingContext(ctx); err != nil {
		db.Close()
		return nil, "", fmt.Errorf("ping database: %w", err)
	}
	if driver == "sqlite" {
		_, _ = db.ExecContext(ctx, "PRAGMA busy_timeout = 5000")
	}
	return db, driver, nil
}

package server

import (
	"bufio"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"time"
)

// Config — настройки realtime-сервиса. Значения читаются из окружения;
// для локального запуска дополнительно подхватывается .env из корня
// проекта (переменные окружения имеют приоритет).
type Config struct {
	Addr                string
	DatabaseURL         string
	RedisURL            string
	DjangoInternalURL   string
	InternalSecret      string
	AllowedOrigins      []string
	Heartbeat           time.Duration
	PongTimeout         time.Duration
	RevalidateInterval  time.Duration
	MaxSubscriptions    int
	MaxFrameBytes       int64
	MaxCommandsPerSec   int
	RateLimitHardClose  int
	SendQueueSize       int
	ReadLimitBytes      int64
	TrimmedLogMaxLength int
	MaxMessageLength    int
	MediaRoot           string
	MaxUploadBytes      int64
	WSEventsEnabled     bool
	WSEventLogMax       int
	WSEventLogTTL       int
	UseXForwardedFor    bool
	TrustedProxies      []string
	DjangoSecretKey     string
	RateLimitRedisURL   string
	RateLimitKeyPrefix  string
	MigrateOnStart      bool
}

func LoadConfig() (Config, error) {
	loadDotEnv()

	cfg := Config{
		Addr:                envOr("WS_ADDR", "127.0.0.1:8081"),
		DatabaseURL:         envOr("DATABASE_URL", "sqlite:///db.sqlite3"),
		RedisURL:            firstEnv("WS_REDIS_URL", "REDIS_URL", "redis://127.0.0.1:6379/0"),
		DjangoInternalURL:   strings.TrimRight(envOr("DJANGO_INTERNAL_URL", "http://127.0.0.1:8000"), "/"),
		InternalSecret:      firstEnv("WS_INTERNAL_SECRET", "SECRET_KEY", ""),
		Heartbeat:           durationOrDefault("WS_HEARTBEAT_SECONDS", 25, time.Second),
		PongTimeout:         durationOrDefault("WS_PONG_TIMEOUT_SECONDS", 60, time.Second),
		RevalidateInterval:  durationOrDefault("WS_REVALIDATE_SECONDS", 10, time.Second),
		MaxSubscriptions:    intOrDefault("WS_MAX_SUBSCRIPTIONS", 50),
		MaxFrameBytes:       int64OrDefault("WS_MAX_FRAME_BYTES", 64*1024),
		MaxCommandsPerSec:   intOrDefault("WS_MAX_COMMANDS_PER_SECOND", 20),
		RateLimitHardClose:  intOrDefault("WS_RATE_LIMIT_HARD_CLOSE", 50),
		SendQueueSize:       intOrDefault("WS_SEND_QUEUE", 256),
		TrimmedLogMaxLength: intOrDefault("WS_EVENT_LOG_MAX", 200),
		MaxMessageLength:    intOrDefault("MAX_MESSAGE_LENGTH", 2000),
		MediaRoot:           envOr("MEDIA_ROOT", ""),
		MaxUploadBytes:      int64OrDefault("FILE_UPLOAD_MAX_MEMORY_SIZE", 10*1024*1024),
		WSEventsEnabled:     boolOrDefault("WS_EVENTS_ENABLED", true),
		WSEventLogMax:       intOrDefault("WS_EVENT_LOG_MAX", 200),
		WSEventLogTTL:       intOrDefault("WS_EVENT_LOG_TTL", 86400),
		UseXForwardedFor:    boolOrDefault("USE_X_FORWARDED_FOR", false),
		DjangoSecretKey:     firstEnv("DJANGO_SECRET_KEY", "SECRET_KEY", ""),
		RateLimitKeyPrefix:  envOr("RATE_LIMIT_KEY_PREFIX", ":1:ratelimit:"),
		MigrateOnStart:      boolOrDefault("MIGRATE_ON_START", false),
	}
	// Общий с Django кэш лимитов: при django_redis берём CACHE_LOCATION;
	// явный RATE_LIMIT_REDIS_URL имеет приоритет.
	if explicit := strings.TrimSpace(os.Getenv("RATE_LIMIT_REDIS_URL")); explicit != "" {
		cfg.RateLimitRedisURL = explicit
	} else if strings.Contains(strings.ToLower(os.Getenv("CACHE_BACKEND")), "redis") {
		cfg.RateLimitRedisURL = strings.TrimSpace(os.Getenv("CACHE_LOCATION"))
	}
	if raw := os.Getenv("TRUSTED_PROXIES"); strings.TrimSpace(raw) != "" {
		for _, part := range strings.Split(raw, ",") {
			if proxy := strings.TrimSpace(part); proxy != "" {
				cfg.TrustedProxies = append(cfg.TrustedProxies, proxy)
			}
		}
	}
	if raw := os.Getenv("WS_ALLOWED_ORIGINS"); strings.TrimSpace(raw) != "" {
		for _, part := range strings.Split(raw, ",") {
			if origin := strings.TrimSpace(part); origin != "" {
				cfg.AllowedOrigins = append(cfg.AllowedOrigins, origin)
			}
		}
	}
	if cfg.Addr == "" {
		return Config{}, errors.New("WS_ADDR не должен быть пустым")
	}
	if cfg.MaxSubscriptions <= 0 {
		return Config{}, errors.New("WS_MAX_SUBSCRIPTIONS должен быть > 0")
	}
	if cfg.MaxFrameBytes <= 0 {
		cfg.MaxFrameBytes = 64 * 1024
	}
	// Жёсткий лимит чтения gorilla выше контрактного, чтобы мы сами
	// успевали ответить кодом 4409 вместо автоматического 1009.
	cfg.ReadLimitBytes = cfg.MaxFrameBytes * 16
	if cfg.MaxCommandsPerSec <= 0 {
		cfg.MaxCommandsPerSec = 20
	}
	if cfg.RateLimitHardClose <= cfg.MaxCommandsPerSec {
		cfg.RateLimitHardClose = cfg.MaxCommandsPerSec * 2
	}
	return cfg, nil
}

func envOr(key, fallback string) string {
	if value, ok := os.LookupEnv(key); ok && value != "" {
		return value
	}
	return fallback
}

func firstEnv(keys ...string) string {
	for i := 0; i < len(keys)-1; i++ {
		if value, ok := os.LookupEnv(keys[i]); ok && value != "" {
			return value
		}
	}
	return keys[len(keys)-1]
}

func intOrDefault(key string, fallback int) int {
	raw, ok := os.LookupEnv(key)
	if !ok || strings.TrimSpace(raw) == "" {
		return fallback
	}
	value, err := strconv.Atoi(strings.TrimSpace(raw))
	if err != nil {
		return fallback
	}
	return value
}

func int64OrDefault(key string, fallback int64) int64 {
	return int64(intOrDefault(key, int(fallback)))
}

func durationOrDefault(key string, fallback int, unit time.Duration) time.Duration {
	return time.Duration(intOrDefault(key, fallback)) * unit
}

func boolOrDefault(key string, fallback bool) bool {
	raw, ok := os.LookupEnv(key)
	if !ok || strings.TrimSpace(raw) == "" {
		return fallback
	}
	switch strings.ToLower(strings.TrimSpace(raw)) {
	case "1", "true", "yes", "on":
		return true
	case "0", "false", "no", "off":
		return false
	default:
		return fallback
	}
}

// loadDotEnv ищет .env вверх от текущего каталога (до 4 уровней) и
// заполняет только отсутствующие переменные окружения.
func loadDotEnv() {
	if explicit := os.Getenv("WS_ENV_FILE"); explicit != "" {
		_ = parseDotEnv(explicit)
		return
	}
	dir, err := os.Getwd()
	if err != nil {
		return
	}
	for i := 0; i < 4; i++ {
		candidate := filepath.Join(dir, ".env")
		if info, err := os.Stat(candidate); err == nil && !info.IsDir() {
			_ = parseDotEnv(candidate)
			return
		}
		parent := filepath.Dir(dir)
		if parent == dir {
			return
		}
		dir = parent
	}
}

func parseDotEnv(path string) error {
	file, err := os.Open(path)
	if err != nil {
		return err
	}
	defer file.Close()
	scanner := bufio.NewScanner(file)
	scanner.Buffer(make([]byte, 0, 64*1024), 1024*1024)
	for scanner.Scan() {
		line := strings.TrimPrefix(scanner.Text(), "\ufeff")
		line = strings.TrimSpace(line)
		if line == "" || strings.HasPrefix(line, "#") {
			continue
		}
		if strings.HasPrefix(line, "export ") {
			line = strings.TrimSpace(strings.TrimPrefix(line, "export "))
		}
		key, value, ok := strings.Cut(line, "=")
		if !ok {
			continue
		}
		key = strings.TrimSpace(key)
		value = strings.TrimSpace(value)
		if key == "" {
			continue
		}
		if len(value) >= 2 {
			if (value[0] == '"' && value[len(value)-1] == '"') ||
				(value[0] == '\'' && value[len(value)-1] == '\'') {
				quote := value[0]
				value = value[1 : len(value)-1]
				if quote == '"' {
					value = strings.ReplaceAll(value, `\n`, "\n")
					value = strings.ReplaceAll(value, `\"`, `"`)
				}
			}
		}
		if _, exists := os.LookupEnv(key); !exists {
			_ = os.Setenv(key, value)
		}
	}
	if err := scanner.Err(); err != nil {
		return fmt.Errorf("чтение %s: %w", path, err)
	}
	return nil
}

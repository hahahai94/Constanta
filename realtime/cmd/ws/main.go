package main

import (
	"context"
	"log"
	"os"
	"os/signal"
	"syscall"
	"time"

	dbpkg "constanta/realtime/internal/db"
	"constanta/realtime/internal/server"
)

func main() {
	logger := log.New(os.Stdout, "ws-v1 ", log.LstdFlags|log.LUTC)
	cfg, err := server.LoadConfig()
	if err != nil {
		logger.Fatalf("config: %v", err)
	}
	if cfg.MigrateOnStart {
		ctx, cancel := context.WithTimeout(context.Background(), 2*time.Minute)
		_, err := dbpkg.ApplyURL(ctx, cfg.DatabaseURL, dbpkg.Options{Logger: logger})
		cancel()
		if err != nil {
			logger.Fatalf("migrate: %v", err)
		}
	}
	store, err := server.OpenStore(cfg.DatabaseURL)
	if err != nil {
		logger.Fatalf("database: %v", err)
	}
	defer store.Close()

	service := server.NewService(cfg, store, logger)
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	logger.Printf("listening on %s (db=%s, redis=%s)", cfg.Addr, cfg.DatabaseURL, cfg.RedisURL)
	if err := service.Run(ctx); err != nil {
		logger.Fatalf("server: %v", err)
	}
}

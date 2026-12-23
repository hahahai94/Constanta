package main

import (
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"log"
	"os"
	"text/tabwriter"
	"time"

	dbpkg "constanta/realtime/internal/db"
	"constanta/realtime/internal/server"
)

func main() {
	var (
		databaseURL string
		jsonOutput  bool
		target      int64
	)
	flags := flag.NewFlagSet("migrate", flag.ExitOnError)
	flags.StringVar(&databaseURL, "database-url", "", "database URL (default: DATABASE_URL / .env)")
	flags.BoolVar(&jsonOutput, "json", false, "print status as JSON")
	flags.Int64Var(&target, "to", 0, "stop after this migration version (0 = all)")
	flags.Usage = func() {
		fmt.Fprintf(flags.Output(), "usage: migrate [flags] <up|status>\n")
		flags.PrintDefaults()
	}
	_ = flags.Parse(os.Args[1:])
	if flags.NArg() != 1 {
		flags.Usage()
		os.Exit(2)
	}
	if databaseURL == "" {
		cfg, err := server.LoadConfig()
		if err != nil {
			fmt.Fprintf(os.Stderr, "config: %v\n", err)
			os.Exit(1)
		}
		databaseURL = cfg.DatabaseURL
	}
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Minute)
	defer cancel()
	db, driver, err := dbpkg.Open(databaseURL)
	if err != nil {
		fmt.Fprintf(os.Stderr, "open database: %v\n", err)
		os.Exit(1)
	}
	defer db.Close()

	switch flags.Arg(0) {
	case "up":
		logger := log.New(os.Stdout, "migrate ", log.LstdFlags|log.LUTC)
		applied, err := dbpkg.Apply(ctx, db, driver, dbpkg.Options{
			TargetVersion: target,
			Logger:        logger,
		})
		if err != nil {
			fmt.Fprintf(os.Stderr, "migrate: %v\n", err)
			os.Exit(1)
		}
		if len(applied) == 0 {
			fmt.Printf("schema is up to date (%s)\n", driver)
			return
		}
		for _, item := range applied {
			fmt.Printf("applied %04d_%s (%d ms)\n", item.Version, item.Name, item.ExecutionMS)
		}
	case "status":
		statuses, err := dbpkg.Status(ctx, db, driver)
		if err != nil {
			fmt.Fprintf(os.Stderr, "status: %v\n", err)
			os.Exit(1)
		}
		if jsonOutput {
			encoder := json.NewEncoder(os.Stdout)
			encoder.SetIndent("", "  ")
			if err := encoder.Encode(statuses); err != nil {
				fmt.Fprintf(os.Stderr, "encode status: %v\n", err)
				os.Exit(1)
			}
			return
		}
		w := tabwriter.NewWriter(os.Stdout, 0, 4, 2, ' ', 0)
		fmt.Fprintln(w, "VERSION\tNAME\tSTATE\tAPPLIED AT\tMS")
		for _, item := range statuses {
			state := "pending"
			if item.Applied {
				state = "applied"
			}
			fmt.Fprintf(w, "%04d\t%s\t%s\t%s\t%d\n",
				item.Version, item.Name, state, item.AppliedAt, item.ExecutionMS)
		}
		_ = w.Flush()
	default:
		flags.Usage()
		os.Exit(2)
	}
}

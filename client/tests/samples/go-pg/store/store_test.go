// Package store is a progon sample: a test that needs a Postgres fixture with
// the pg_trgm extension and the migration in ../migrations applied.
package store

import (
	"context"
	"os"
	"testing"

	"github.com/jackc/pgx/v5"
)

func connect(t *testing.T) *pgx.Conn {
	url := os.Getenv("TEST_DATABASE_URL")
	if url == "" {
		t.Skip("TEST_DATABASE_URL is not set")
	}
	conn, err := pgx.Connect(context.Background(), url)
	if err != nil {
		t.Fatalf("connect: %v", err)
	}
	t.Cleanup(func() { conn.Close(context.Background()) })
	return conn
}

func TestExtensionInstalled(t *testing.T) {
	conn := connect(t)
	var name string
	if err := conn.QueryRow(context.Background(), "SELECT extname FROM pg_extension WHERE extname = 'pg_trgm'").Scan(&name); err != nil {
		t.Fatalf("pg_trgm missing: %v", err)
	}
}

func TestSimilaritySearch(t *testing.T) {
	conn := connect(t)
	ctx := context.Background()
	if _, err := conn.Exec(ctx, "INSERT INTO items (name) VALUES ('progon sample'), ('unrelated')"); err != nil {
		t.Fatalf("insert: %v", err)
	}
	var name string
	if err := conn.QueryRow(ctx, "SELECT name FROM items ORDER BY similarity(name, 'progon') DESC LIMIT 1").Scan(&name); err != nil {
		t.Fatalf("query: %v", err)
	}
	if name != "progon sample" {
		t.Errorf("most similar = %q, want %q", name, "progon sample")
	}
}

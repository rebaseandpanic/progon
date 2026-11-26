package skippkg

import (
	"os"
	"testing"
)

// needsDatabase skips the calling test, the way database tests skip when no database is configured.
func needsDatabase(t *testing.T) {
	t.Helper()
	if os.Getenv("SAMPLE_DATABASE_URL") == "" {
		t.Skip("SAMPLE_DATABASE_URL is not set")
	}
}

func TestQueryOne(t *testing.T) {
	t.Log("preparing the query")
	needsDatabase(t)
}

func TestQueryTwo(t *testing.T) {
	needsDatabase(t)
}

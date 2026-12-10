package calc

import (
	"os"
	"testing"
)

// TestSaveOnce stores a record the way a test on a shared database does, and does not clean it up: it passes once
// and fails when the record an earlier go test process left is still there. gomutants runs the tests twice before
// any mutant (coverage, then its baseline): the baseline fails.
func TestSaveOnce(t *testing.T) {
	const record = "record.saved"
	if _, err := os.Stat(record); err == nil {
		t.Fatalf("save: record %s already exists", record)
	}
	if err := os.WriteFile(record, []byte("1"), 0o644); err != nil {
		t.Fatal(err)
	}
}

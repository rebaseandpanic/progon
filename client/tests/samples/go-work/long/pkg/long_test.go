// Package pkg fails with a message whose first line is longer than test2json's line buffer, so go test splits it
// into fragments; its second line looks like a place.
package pkg

import (
	"strings"
	"testing"
)

func TestLongFatal(t *testing.T) {
	t.Log("a note first")
	t.Fatalf("long failure %s\nother.go:3: not a place of its own", strings.Repeat("x", 9000))
}

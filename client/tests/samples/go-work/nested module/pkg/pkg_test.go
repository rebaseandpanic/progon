// Package pkg lives in a directory whose path holds a space.
package pkg

import "testing"

func TestNestedFails(t *testing.T) { t.Error("nested failure") }

func TestNestedSkips(t *testing.T) { t.Skip("nested skip") }

func TestNestedPanics(t *testing.T) {
	var m map[string]int
	m["x"] = 1
}

package util

import "testing"

func TestPanics(t *testing.T) {
	var m map[string]int
	m["x"] = 1 // panics: assignment to entry in nil map
}

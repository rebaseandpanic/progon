package panicpkg

import "testing"

func helper(m map[string]int) { m["x"] = 1 }

func TestOK(t *testing.T) {}

func TestPanic(t *testing.T) {
	var m map[string]int
	helper(m)
}

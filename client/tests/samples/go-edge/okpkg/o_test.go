package okpkg

import "testing"

func TestTable(t *testing.T) {
	for _, n := range []string{"one", "two"} {
		t.Run(n, func(t *testing.T) {})
	}
	t.Error("parent-level failure")
}

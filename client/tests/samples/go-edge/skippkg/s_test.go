package skippkg

import "testing"

func TestParent(t *testing.T) {
	t.Run("a", func(t *testing.T) { t.Skip("no a") })
	t.Run("b", func(t *testing.T) { t.Skip("no b") })
}

func TestRuns(t *testing.T) {}

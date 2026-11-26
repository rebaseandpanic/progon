package sample

import (
	"testing"
	"time"
)

func TestAddPass(t *testing.T) {
	if Add(1, 2) != 3 {
		t.Fatal("bad")
	}
}

func TestAddFail(t *testing.T) {
	if got := Add(2, 2); got != 5 {
		t.Errorf("Add(2,2) = %d, want 5", got)
	}
}

func TestSkipped(t *testing.T) { t.Skip("not today") }

func TestSub(t *testing.T) {
	t.Run("ok", func(t *testing.T) {})
	t.Run("bad", func(t *testing.T) { t.Error("sub failure") })
}

func TestSlow(t *testing.T) {
	for i := 0; i < 6; i++ {
		time.Sleep(10 * time.Second)
		t.Logf("tick %d", i)
	}
}

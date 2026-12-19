package flow

import (
	"context"
	"errors"
	"testing"
)

func TestCollect(t *testing.T) {
	got := Collect([]func() int{func() int { return 1 }, func() int { return 2 }})
	if len(got) != 2 || got[0] != 1 || got[1] != 2 {
		t.Fatalf("Collect = %v, want [1 2]", got)
	}
}

func TestPoll(t *testing.T) {
	ch := make(chan int, 1)
	ch <- 7
	if got := Poll(ch, -1); got != 7 {
		t.Fatalf("Poll(ready) = %d, want 7", got)
	}
	if got := Poll(ch, -1); got != -1 {
		t.Fatalf("Poll(empty) = %d, want -1", got)
	}
}

func TestWait(t *testing.T) {
	ch := make(chan int, 1)
	ch <- 3
	if v, err := Wait(context.Background(), ch); v != 3 || err != nil {
		t.Fatalf("Wait(ready) = %d, %v", v, err)
	}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if _, err := Wait(ctx, make(chan int)); !errors.Is(err, ErrStopped) {
		t.Fatalf("Wait(cancelled) = %v, want ErrStopped", err)
	}
}

func TestFetch(t *testing.T) {
	ok := func(context.Context) (int, error) { return 4, nil }
	if v, err := Fetch(context.Background(), ok); v != 8 || err != nil {
		t.Fatalf("Fetch(ok) = %d, %v", v, err)
	}
	failed := errors.New("down")
	if _, err := Fetch(context.Background(), func(context.Context) (int, error) { return 0, failed }); !errors.Is(err, failed) {
		t.Fatalf("Fetch(failed) = %v, want %v", err, failed)
	}
}

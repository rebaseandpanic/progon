// Package flow holds the Go constructs gomutants v0.8.0's own mutators change: a go statement, a defer, a select
// with a case and a default, a context argument and an error check.
package flow

import (
	"context"
	"errors"
	"fmt"
	"sync"
)

// ErrStopped is what Wait returns when its context ends first.
var ErrStopped = errors.New("stopped")

// Collect runs each job in a goroutine of its own and returns their results in order.
func Collect(jobs []func() int) []int {
	out := make([]int, len(jobs))
	var wg sync.WaitGroup
	for i, job := range jobs {
		wg.Add(1)
		go func() {
			defer wg.Done()
			out[i] = job()
		}()
	}
	wg.Wait()
	return out
}

// Poll returns the value waiting on ch, or fallback when there is none.
func Poll(ch <-chan int, fallback int) int {
	select {
	case v := <-ch:
		return v
	default:
		return fallback
	}
}

// Wait returns the value of ch, or ErrStopped when ctx ends first.
func Wait(ctx context.Context, ch <-chan int) (int, error) {
	select {
	case v := <-ch:
		return v, nil
	case <-ctx.Done():
		return 0, ErrStopped
	}
}

// Fetch asks get for a value under ctx and doubles it; a context that has ended asks nothing.
func Fetch(ctx context.Context, get func(context.Context) (int, error)) (int, error) {
	if ctx.Err() != nil {
		return 0, ctx.Err()
	}
	v, err := get(ctx)
	if err == nil {
		return v * 2, nil
	}
	return 0, fmt.Errorf("fetch: %w", err)
}

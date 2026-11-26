package timeoutpkg

import (
	"testing"
	"time"
)

func background() {
	for {
		time.Sleep(time.Second)
	}
}

func TestFast(t *testing.T) {}

func TestHang(t *testing.T) {
	go background()
	t.Run("inner", func(t *testing.T) {
		select {}
	})
}

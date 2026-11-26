package mainpkg

import (
	"fmt"
	"os"
	"testing"
)

func TestMain(m *testing.M) {
	m.Run()
	fmt.Println("setup check failed: database missing")
	os.Exit(1)
}

func TestInMain(t *testing.T) {}

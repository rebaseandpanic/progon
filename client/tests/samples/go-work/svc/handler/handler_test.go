package handler

import "testing"

func TestGreetPasses(t *testing.T) {
	if Greet("ada") != "hello, ada" {
		t.Fatal("greet")
	}
}

func TestGreetFails(t *testing.T) {
	if got := Greet("bob"); got != "hi, bob" {
		t.Errorf("Greet(bob) = %q, want %q", got, "hi, bob")
	}
}

func TestTable(t *testing.T) {
	t.Run("ok", func(t *testing.T) {})
	t.Run("bad", func(t *testing.T) { t.Error("sub failure") })
}

func TestSkipped(t *testing.T) { t.Skip("not today") }

package logged

import "testing"

func TestLogThenFatal(t *testing.T) {
	t.Log("a note first")
	t.Fatal("fatal after the note")
}

func TestLogThenPanic(t *testing.T) {
	t.Log("a note before the panic")
	var m map[string]int
	m["x"] = 1
}

package calc

import "testing"

func TestClamp(t *testing.T) {
	if Clamp(5, 0, 3) != 3 || Clamp(-1, 0, 3) != 0 || Clamp(2, 0, 3) != 2 {
		t.Fatal("clamp")
	}
}

// Sign is tested weakly on purpose: zero is never checked, so some mutants survive.
func TestSign(t *testing.T) {
	if Sign(5) != 1 || Sign(-5) != -1 {
		t.Fatal("sign")
	}
}

func TestAbs(t *testing.T) {
	if Abs(-2) != 2 {
		t.Fatal("abs")
	}
}

package calc

import (
	"os"
	"strconv"
	"syscall"
	"testing"
	"time"
)

// With E2E_SLOW_AFTER=N set (the gomutants-death mutationslow row), every go test process after the first N sleeps:
// from then on each mutant runs into gomutants' own deadline, so the run outlives its --timeout after a few mutants
// were measured, whatever order gomutants takes them in. gomutants' coverage and baseline runs count too. The first N
// take three seconds each: gomutants' deadline grows with its baseline (a baseline of 200 ms gave a ceiling of 2 s, and
// the 37 mutants on two workers ended the run in 64 s, before the row's --timeout).
func TestMain(m *testing.M) {
	if after, err := strconv.Atoi(os.Getenv("E2E_SLOW_AFTER")); err == nil {
		const counter = "/tmp/e2e-gomutants-runs"
		seen := 0
		if data, err := os.ReadFile(counter); err == nil {
			seen, _ = strconv.Atoi(string(data))
		}
		_ = os.WriteFile(counter, []byte(strconv.Itoa(seen+1)), 0o644)
		if seen >= after {
			time.Sleep(time.Hour)
		}
		time.Sleep(3 * time.Second)
	}
	os.Exit(m.Run())
}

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

// The fault of this sample: every mutant of Probe (line 35) makes its go test process kill itself with SIGKILL,
// which gomutants reports as an INFRA ERROR.
func TestProbe(t *testing.T) {
	if Probe(1) != 2 {
		_ = syscall.Kill(os.Getpid(), syscall.SIGKILL)
	}
}

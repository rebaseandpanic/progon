// Package check is a helper of other packages' tests that does not call t.Helper, so go test reports its own line.
package check

import "testing"

func Fail(t testing.TB, msg string) {
	t.Error(msg)
}

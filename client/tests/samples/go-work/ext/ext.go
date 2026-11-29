// Package ext is a module the workspace requires at a version and replaces with this directory: -trimpath names its
// files module@version/file.
package ext

import "testing"

func Fail(t testing.TB, msg string) {
	t.Error(msg)
}

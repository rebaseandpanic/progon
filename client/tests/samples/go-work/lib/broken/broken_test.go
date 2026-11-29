package broken

import "testing"

func TestNeverBuilds(t *testing.T) {
	undefinedFunction() // does not compile
}

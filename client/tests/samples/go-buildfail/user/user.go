package user

import "example.com/bf/dep"

func Twice() int { return 2 * dep.Value() }

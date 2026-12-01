package calc

// Clamp limits v to [lo, hi].
func Clamp(v, lo, hi int) int {
	if v < lo {
		return lo
	}
	if v > hi {
		return hi
	}
	return v
}

// Sign returns -1, 0 or 1.
func Sign(v int) int {
	if v > 0 {
		return 1
	}
	if v < 0 {
		return -1
	}
	return 0
}

// Abs returns the absolute value.
func Abs(v int) int {
	if v < 0 {
		return -v
	}
	return v
}

// Probe returns n + 1.
func Probe(n int) int {
	return n + 1
}

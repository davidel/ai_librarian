// Package version is the alias-import exercise target: callers import
// it as v, and v.New must resolve to version.New, not a "v." package.
package version

// Semver is a minimal semantic version record.
type Semver struct {
	Major int
	Minor int
	Patch int
}

// New builds a Semver from components.
func New(major, minor, patch int) Semver {
	return Semver{Major: major, Minor: minor, Patch: patch}
}

// String renders the dotted form.
func (s Semver) String() string {
	return itoa(s.Major) + "." + itoa(s.Minor) + "." + itoa(s.Patch)
}

// itoa is a dependency-free int renderer (keeps the package stdlib-only).
func itoa(n int) string {
	if n == 0 {
		return "0"
	}
	neg := n < 0
	if neg {
		n = -n
	}
	digits := ""
	for n > 0 {
		digits = string(rune('0'+n%10)) + digits
		n /= 10
	}
	if neg {
		digits = "-" + digits
	}
	return digits
}

// Package util holds the greeting helper (intra-module import target).
package util

// Greeting returns the greeting line for a name.
func Greeting(name string) string {
	return "hello " + name
}

// Package main greets — module root: imports, methods, consts,
// generics, dot- and alias-imports, cross-package embedded promotion.
package main

import (
	"fmt"

	"demo-go/internal/api"
	"demo-go/internal/version"
	"demo-go/util"
)

// Config is the top-level configuration record.
type Config struct {
	Name    string
	Retries int
}

// Runner is a minimal interface; exercises interface extraction.
type Runner interface {
	Run() bool
}

// Stack is a minimal generic type; Push/Pop are exercised through an
// instantiation (Stack[string]) so the callee must be resolved through
// the instantiated receiver down to the generic's method symbol.
type Stack[T any] struct {
	items []T
}

// Push appends a value to the stack.
func (s *Stack[T]) Push(value T) {
	s.items = append(s.items, value)
}

// Pop removes and returns the most recent value.
func (s *Stack[T]) Pop() (T, bool) {
	var zero T
	if len(s.items) == 0 {
		return zero, false
	}
	last := len(s.items) - 1
	value := s.items[last]
	s.items = s.items[:last]
	return value, true
}

// FirstOf returns the first non-zero result, a generic function whose
// call sites must resolve through the instantiation.
func FirstOf[T comparable](values []T) T {
	var zero T
	for _, value := range values {
		if value != zero {
			return value
		}
	}
	return zero
}

// Announce builds the greeting line for a config.
func Announce(config Config) string {
	line := util.Greeting(config.Name)
	formatted := fmt.Sprintf("%s retries=%d", line, config.Retries)
	return formatted
}

// Ship renders the shipping banner: alias-import (v.New), method call
// on the aliased value, and a generic instantiation call.
func Ship(config Config) string {
	v := version.New(1, 2, 3)
	tags := Stack[string]{}
	tags.Push("v" + v.String())
	label, _ := tags.Pop()
	return label + " " + FirstOf([]string{config.Name})
}

// Dispatch dials a client and sends through the embedded Sender —
// the callee must be the promoted api::Sender.Send method.
func Dispatch(endpoint string) error {
	client := api.Dial(endpoint)
	return client.Send("hello")
}

// Run reports whether the config is runnable.
func (c Config) Run() bool {
	return c.Retries > 0
}

const MaxRetries = 10

var Version = "1.0.0"

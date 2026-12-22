// Package main greets — module root: imports, methods, consts.
package main

import (
	"fmt"

	"github.com/gorilla/mux"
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

// Announce builds the greeting line for a config.
func Announce(config Config) string {
	line := util.Greeting(config.Name)
	formatted := fmt.Sprintf("%s retries=%d", line, config.Retries)
	return formatted
}

// Run reports whether the config is runnable.
func (c Config) Run() bool {
	return c.Retries > 0
}

const MaxRetries = 10

var Version = "1.0.0"

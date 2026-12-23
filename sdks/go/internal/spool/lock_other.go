//go:build !(darwin || linux || freebsd || netbsd || openbsd || dragonfly)

package spool

import (
	"errors"
	"os"
	"runtime"
)

func lock(string) (*os.File, bool, error) {
	return nil, false, errors.New("durable spools need flock, which this SDK does not support on " + runtime.GOOS)
}

func syncDir(string) error { return nil }

package main

import (
	"os"

	_ "currierforge-spike/stdio"
)

func stdoutIsOpen() bool {
	_, err := os.Stdout.Stat()
	return err == nil
}

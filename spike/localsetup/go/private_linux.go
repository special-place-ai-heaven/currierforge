package main

import (
	"errors"
	"os"
	"syscall"
)

func makePrivateDirectory(path string) error { return os.Mkdir(path, 0o700) }

func makePrivateFile(path string) error {
	file, err := os.OpenFile(path, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0o600)
	if err != nil {
		return err
	}
	return file.Close()
}

func checkPrivate(path string, directory bool) error {
	info, err := os.Lstat(path)
	if err != nil {
		return err
	}
	mode, kind := os.FileMode(0o600), os.FileMode(0)
	if directory {
		mode, kind = 0o700, os.ModeDir
	}
	owner := info.Sys().(*syscall.Stat_t).Uid
	if info.Mode().Type() != kind || info.Mode().Perm() != mode || int(owner) != os.Geteuid() {
		return errors.New("not private")
	}
	return nil
}

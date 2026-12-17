package main

var stdoutState int64 = -1

func entry()

func stdoutIsOpen() bool { return stdoutState >= 0 }

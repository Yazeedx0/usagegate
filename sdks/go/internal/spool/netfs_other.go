//go:build !linux

package spool

func networkFileSystem(string) string { return "" }

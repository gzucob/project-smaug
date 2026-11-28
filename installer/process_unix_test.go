//go:build !windows

package main

import (
	"os"
	"path/filepath"
	"slices"
	"testing"
)

func TestOperationLockRequiresWritablePath(t *testing.T) {
	path := filepath.Join(t.TempDir(), "missing", "operation.lock")
	if unlock, err := lockOperation(path); err == nil {
		unlock()
		t.Fatal("created a lock under a missing parent directory")
	}
	if !processAlive(os.Getpid()) {
		t.Fatal("the current process was reported dead")
	}
}

func TestClientCommandPreservesArgumentsWithSpaces(t *testing.T) {
	executable, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	args := []string{"mcp", "add", "Smaug Data"}
	command, err := newClientCommand(executable, args...)
	if err != nil {
		t.Fatal(err)
	}
	if command.Path != executable || !slices.Equal(command.Args[1:], args) {
		t.Fatalf("unexpected client command: path %q, arguments %q", command.Path, command.Args)
	}
}

func TestUnixManagerUsesItsRegularLauncher(t *testing.T) {
	dispatched, err := dispatchNativeLauncher([]string{"mcp", "run"})
	if dispatched || err != nil {
		t.Fatalf("unexpected native launcher dispatch: %v, %v", dispatched, err)
	}
	if err := (&Manager{Root: t.TempDir()}).nativeLauncher(); err != nil {
		t.Fatalf("Unix does not need a Windows launcher: %v", err)
	}
}

package main

import (
	"os"
	"os/exec"
	"slices"
	"testing"
)

func TestDarwinDesktopUsesNativeOpenAndAppleScript(t *testing.T) {
	var calls [][]string
	previous := desktopCommand
	t.Cleanup(func() { desktopCommand = previous })
	desktopCommand = func(name string, args ...string) *exec.Cmd {
		calls = append(calls, append([]string{name}, args...))
		return exec.Command(os.Args[0], "-test.run=^$")
	}
	const url = "http://127.0.0.1:8765/"
	if err := openBrowser(url); err != nil {
		t.Fatal(err)
	}
	if err := launchDockerDesktop(); err != nil {
		t.Fatal(err)
	}
	showGUIError(`Docker "indisponível"`)
	if len(calls) != 3 || !slices.Equal(calls[0], []string{"/usr/bin/open", url}) ||
		!slices.Equal(calls[1], []string{"/usr/bin/open", "-a", "Docker"}) ||
		!slices.Equal(calls[2], []string{"/usr/bin/osascript", "-e", `display alert "Smaug" message "Docker \"indisponível\""`}) {
		t.Fatalf("wrong native commands: %v", calls)
	}
}

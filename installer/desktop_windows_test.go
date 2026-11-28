package main

import (
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"testing"
)

func TestWindowsDesktopRoutesBrowserAndDockerThroughNativeCommands(t *testing.T) {
	var calls [][]string
	previous := desktopCommand
	t.Cleanup(func() { desktopCommand = previous })
	desktopCommand = func(name string, args ...string) *exec.Cmd {
		calls = append(calls, append([]string{name}, args...))
		return exec.Command(os.Args[0], "-test.run=^$")
	}
	local := t.TempDir()
	t.Setenv("LOCALAPPDATA", local)
	t.Setenv("ProgramFiles", t.TempDir())
	if err := launchDockerDesktop(); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("Docker should have been absent: %v", err)
	}
	path := filepath.Join(local, "Programs", "DockerDesktop", "Docker Desktop.exe")
	if err := os.MkdirAll(filepath.Dir(path), 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, []byte("fixture"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := launchDockerDesktop(); err != nil {
		t.Fatal(err)
	}
	const url = "http://127.0.0.1:8765/"
	if err := openBrowser(url); err != nil {
		t.Fatal(err)
	}
	if len(calls) != 2 || !slices.Equal(calls[0], []string{path}) ||
		!slices.Equal(calls[1], []string{"rundll32.exe", "url.dll,FileProtocolHandler", url}) {
		t.Fatalf("wrong native commands: %v", calls)
	}
}

func TestWindowsShortcutUsesThePersistentLauncherAndExplicitTarget(t *testing.T) {
	manager, _ := managerFixture(t)
	target := manager.file("smaug-desktop.exe")
	launcher := manager.file("releases", manager.State.Version, desktopBinaryName())
	if err := os.WriteFile(launcher, []byte("fixture launcher"), 0600); err != nil {
		t.Fatal(err)
	}
	var command *exec.Cmd
	previous := desktopCommand
	t.Cleanup(func() { desktopCommand = previous })
	desktopCommand = func(name string, args ...string) *exec.Cmd {
		if name != "powershell.exe" || len(args) != 3 || !strings.Contains(args[2], "Managed by the Smaug installer") {
			t.Fatalf("unexpected shortcut registration: %q %v", name, args)
		}
		command = exec.Command(os.Args[0], "-test.run=^$")
		return command
	}
	if err := manager.installDesktopShortcut(t.TempDir()); err != nil {
		t.Fatal(err)
	}
	if command == nil || !slices.Contains(command.Env, "SMAUG_DESKTOP_TARGET="+target) {
		t.Fatal("the shortcut did not receive the persistent launcher as its target")
	}
	if data, err := os.ReadFile(target); err != nil || string(data) != "fixture launcher" {
		t.Fatalf("unexpected launcher %q (%v)", data, err)
	}
	if err := os.WriteFile(launcher, []byte("new version"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := manager.installDesktopShortcut(t.TempDir()); err != nil {
		t.Fatal(err)
	}
	if data, err := os.ReadFile(target); err != nil || string(data) != "fixture launcher" {
		t.Fatalf("an update replaced the persistent launcher: %q (%v)", data, err)
	}
}

func TestGraphicalWindowsProcessHidesChildConsole(t *testing.T) {
	t.Setenv("SMAUG_GUI_CHILD", "1")
	command := exec.Command(os.Args[0])
	hideWindow(command)
	if command.SysProcAttr == nil || !command.SysProcAttr.HideWindow {
		t.Fatal("the graphical manager should hide its child console")
	}
}

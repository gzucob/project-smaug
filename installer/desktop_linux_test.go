package main

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func TestDesktopCommandsOpenBrowserAndRecoverWhenZenityFails(t *testing.T) {
	directory := t.TempDir()
	log := filepath.Join(directory, "commands")
	t.Setenv("PATH", directory)
	t.Setenv("SMAUG_COMMAND_LOG", log)
	for _, name := range []string{"xdg-open", "systemctl", "zenity", "notify-send"} {
		command := "#!/bin/sh\nprintf '%s\\n' \"$0 $*\" >> \"$SMAUG_COMMAND_LOG\"\n"
		if name == "zenity" {
			command += "exit 1\n"
		}
		if err := os.WriteFile(filepath.Join(directory, name), []byte(command), 0700); err != nil {
			t.Fatal(err)
		}
	}
	if err := openBrowser("http://127.0.0.1:8765/"); err != nil {
		t.Fatal(err)
	}
	if err := launchDockerDesktop(); err != nil {
		t.Fatal(err)
	}
	showGUIError("Docker indisponível")
	if err := startDetached(backgroundCommand(filepath.Join(directory, "missing"))); err == nil {
		t.Fatal("starting a missing executable should return an error")
	}
	deadline := time.Now().Add(3 * time.Second)
	for {
		data, _ := os.ReadFile(log)
		output := string(data)
		if strings.Contains(output, "xdg-open http://127.0.0.1:8765/") &&
			strings.Contains(output, "systemctl --user start docker-desktop") &&
			strings.Contains(output, "zenity --error --title=Smaug --text=Docker indisponível") &&
			strings.Contains(output, "notify-send Smaug Docker indisponível") {
			break
		}
		if time.Now().After(deadline) {
			t.Fatalf("desktop commands did not run: %s", output)
		}
		time.Sleep(10 * time.Millisecond)
	}
}

func TestFreedesktopShortcutUsesHomeFallbackAndKeepsExistingOwners(t *testing.T) {
	home := t.TempDir()
	root := filepath.Join(home, "Smaug % instance")
	if err := os.Mkdir(root, 0700); err != nil {
		t.Fatal(err)
	}
	t.Setenv("XDG_DATA_HOME", "")
	manager := &Manager{Root: root}
	if err := manager.installDesktopShortcut(home); err != nil {
		t.Fatal(err)
	}
	entry := filepath.Join(home, ".local", "share", "applications", "smaug.desktop")
	data, err := os.ReadFile(entry)
	if err != nil {
		t.Fatal(err)
	}
	for _, expected := range []string{"Smaug %% instance/smaugctl\" gui", "X-Smaug-Managed=true", "Terminal=false"} {
		if !strings.Contains(string(data), expected) {
			t.Fatalf("shortcut is missing %q: %s", expected, data)
		}
	}
	if _, err := os.Stat(manager.file("smaug.svg")); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(entry, []byte("owned by another application"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := manager.installDesktopShortcut(home); err == nil || !strings.Contains(err.Error(), "another application owns") {
		t.Fatalf("ownership conflict should be preserved: %v", err)
	}
	if _, err := desktopQuote("invalid\npath"); err == nil {
		t.Fatal("accepted a multiline desktop command")
	}
}

func TestFreedesktopShortcutReportsInvalidDestinationAndCommandPath(t *testing.T) {
	home := t.TempDir()
	blocked := filepath.Join(home, "blocked")
	if err := os.WriteFile(blocked, nil, 0600); err != nil {
		t.Fatal(err)
	}
	t.Setenv("XDG_DATA_HOME", blocked)
	if err := (&Manager{Root: home}).installDesktopShortcut(home); err == nil {
		t.Fatal("accepted a file as XDG_DATA_HOME")
	}

	t.Setenv("XDG_DATA_HOME", filepath.Join(home, "data"))
	if err := (&Manager{Root: filepath.Join(home, "missing")}).installDesktopShortcut(home); err == nil {
		t.Fatal("wrote an icon under a missing installation")
	}
	multiline := filepath.Join(home, "invalid\npath")
	if err := os.Mkdir(multiline, 0700); err != nil {
		t.Fatal(err)
	}
	if err := (&Manager{Root: multiline}).installDesktopShortcut(home); err == nil || !strings.Contains(err.Error(), "invalid desktop command path") {
		t.Fatalf("accepted a multiline desktop command: %v", err)
	}
}

//go:build !windows && !darwin

package main

import (
	"errors"
	"os"
	"path/filepath"
	"strings"
)

func (m *Manager) installDesktopShortcut(home string) error {
	data := os.Getenv("XDG_DATA_HOME")
	if data == "" {
		data = filepath.Join(home, ".local", "share")
	}
	applications := filepath.Join(data, "applications")
	if err := os.MkdirAll(applications, 0700); err != nil {
		return err
	}
	path := filepath.Join(applications, "smaug.desktop")
	if old, err := os.ReadFile(path); err == nil && !strings.Contains(string(old), "X-Smaug-Managed=true") {
		return errors.New("another application owns the Smaug desktop shortcut")
	}
	icon := m.file("smaug.svg")
	content, _ := guiFiles.ReadFile("ui/icon.svg")
	if err := os.WriteFile(icon, content, 0600); err != nil {
		return err
	}
	command, err := desktopQuote(m.file("smaugctl"))
	if err != nil {
		return err
	}
	iconValue := strings.ReplaceAll(icon, "\\", "\\\\")
	if strings.ContainsAny(iconValue, "\r\n") {
		return errors.New("invalid desktop icon path")
	}
	entry := "[Desktop Entry]\nType=Application\nName=Smaug\nComment=Instalar e gerenciar o Smaug\nExec=" + command + " gui\nIcon=" + iconValue + "\nTerminal=false\nCategories=Office;Finance;\nX-Smaug-Managed=true\n"
	return os.WriteFile(path, []byte(entry), 0600)
}

func desktopQuote(value string) (string, error) {
	if strings.ContainsAny(value, "\r\n") {
		return "", errors.New("invalid desktop command path")
	}
	value = strings.ReplaceAll(value, "%", "%%")
	value = strings.NewReplacer("\\", "\\\\\\\\", "\"", "\\\\\"", "`", "\\\\`", "$", "\\\\$").Replace(value)
	return "\"" + value + "\"", nil
}

package main

import (
	"errors"
	"os"
	"path/filepath"
)

func (m *Manager) installDesktopShortcut(home string) error {
	app := filepath.Join(home, "Applications", "Smaug.app")
	marker := filepath.Join(app, "Contents", ".smaug-managed")
	if exists(app) && !exists(marker) {
		return errors.New("another application owns ~/Applications/Smaug.app")
	}
	bin := filepath.Join(app, "Contents", "MacOS")
	if err := os.MkdirAll(bin, 0700); err != nil {
		return err
	}
	plist := `<?xml version="1.0" encoding="UTF-8"?><plist version="1.0"><dict><key>CFBundleName</key><string>Smaug</string><key>CFBundleIdentifier</key><string>io.smaug.desktop</string><key>CFBundleExecutable</key><string>Smaug</string><key>CFBundlePackageType</key><string>APPL</string><key>LSUIElement</key><true/></dict></plist>`
	if err := os.WriteFile(filepath.Join(app, "Contents", "Info.plist"), []byte(plist), 0600); err != nil {
		return err
	}
	if err := os.WriteFile(filepath.Join(bin, "Smaug"), []byte("#!/bin/sh\nexec "+shellQuote(m.file("smaugctl"))+" gui\n"), 0700); err != nil {
		return err
	}
	return os.WriteFile(marker, []byte("Smaug\n"), 0600)
}

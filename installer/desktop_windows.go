package main

import (
	"fmt"
	"os"
	"runtime"
)

func desktopBinaryName() string { return "smaug-desktop-windows-" + runtime.GOARCH + ".exe" }

func (m *Manager) installDesktopShortcut(home string) error {
	target := m.file("smaug-desktop.exe")
	if !exists(target) {
		source := m.file("releases", m.State.Version, desktopBinaryName())
		if err := copyFile(source, target); err != nil {
			return err
		}
	}
	script := `$ErrorActionPreference='Stop'; $dir=Join-Path ([Environment]::GetFolderPath('Programs')) 'Smaug'; New-Item -ItemType Directory -Force -Path $dir | Out-Null; $path=Join-Path $dir 'Smaug.lnk'; $w=New-Object -ComObject WScript.Shell; $s=$w.CreateShortcut($path); if ((Test-Path -LiteralPath $path) -and $s.Description -ne 'Managed by the Smaug installer') { throw 'Another application owns the Smaug shortcut' }; $s.TargetPath=$env:SMAUG_DESKTOP_TARGET; $s.Arguments='gui'; $s.Description='Managed by the Smaug installer'; $s.Save()`
	cmd := desktopCommand("powershell.exe", "-NoProfile", "-Command", script)
	cmd.Env = append(os.Environ(), "SMAUG_DESKTOP_TARGET="+target)
	if out, err := cmd.CombinedOutput(); err != nil {
		return fmt.Errorf("create Start menu shortcut: %s: %w", out, err)
	}
	return nil
}

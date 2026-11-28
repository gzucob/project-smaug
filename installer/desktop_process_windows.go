package main

import (
	"os"
	"path/filepath"
)

func openBrowser(url string) error {
	return startDetached(desktopCommand("rundll32.exe", "url.dll,FileProtocolHandler", url))
}

func launchDockerDesktop() error {
	locations := []string{
		filepath.Join(os.Getenv("LOCALAPPDATA"), "Programs", "DockerDesktop", "Docker Desktop.exe"),
		filepath.Join(os.Getenv("ProgramFiles"), "Docker", "Docker", "Docker Desktop.exe"),
	}
	for _, path := range locations {
		if exists(path) {
			return startDetached(desktopCommand(path))
		}
	}
	return os.ErrNotExist
}

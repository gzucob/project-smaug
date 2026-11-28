//go:build !windows && !darwin

package main

func openBrowser(url string) error {
	return startDetached(backgroundCommand("xdg-open", url))
}

func launchDockerDesktop() error {
	return startDetached(backgroundCommand("systemctl", "--user", "start", "docker-desktop"))
}

func showGUIError(message string) {
	if err := backgroundCommand("zenity", "--error", "--title=Smaug", "--text="+message).Run(); err != nil {
		backgroundCommand("notify-send", "Smaug", message).Run()
	}
}

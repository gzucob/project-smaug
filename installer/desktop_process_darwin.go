package main

import "strconv"

func openBrowser(url string) error {
	return startDetached(desktopCommand("/usr/bin/open", url))
}

func launchDockerDesktop() error {
	return startDetached(desktopCommand("/usr/bin/open", "-a", "Docker"))
}

func showGUIError(message string) {
	desktopCommand("/usr/bin/osascript", "-e", "display alert \"Smaug\" message "+strconv.Quote(message)).Run()
}

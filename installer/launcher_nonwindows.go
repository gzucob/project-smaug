//go:build !windows

package main

func dispatchNativeLauncher(_ []string) (bool, error) { return false, nil }

func (m *Manager) nativeLauncher() error { return nil }

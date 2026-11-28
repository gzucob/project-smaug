package main

import (
	"bytes"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestStatementLinesIncludeNeverExecutedFile(t *testing.T) {
	path := filepath.Join(t.TempDir(), "fixture.go")
	source := "package fixture\nfunc example() int {\n value := 2\n return value\n}\n"
	if err := os.WriteFile(path, []byte(source), 0600); err != nil {
		t.Fatal(err)
	}
	if hit, total, err := statementLines(path, nil); err != nil || hit != 0 || total != 2 {
		t.Fatalf("unmeasured lines = %d/%d, %v", hit, total, err)
	}
	profile, err := readProfile(strings.NewReader(
		"mode: count\nfixture.go:2.20,5.2 2 0\nfixture.go:2.20,5.2 2 1\n",
	))
	if err != nil {
		t.Fatal(err)
	}
	if hit, total, err := statementLines(path, profile["fixture.go"]); err != nil || hit != 2 || total != 2 {
		t.Fatalf("measured lines = %d/%d, %v", hit, total, err)
	}
}

func TestRunRequiresCoverageForEverySourceInInventory(t *testing.T) {
	dir := t.TempDir()
	profile := filepath.Join(dir, "go.cover")
	source := filepath.Join(dir, "fixture.go")
	if err := os.WriteFile(source, []byte("package fixture\nfunc example() {\n println(1)\n}\n"), 0600); err != nil {
		t.Fatal(err)
	}
	const inventoryKey = "example/fixture.go"
	inventory := "\n" + inventoryKey + "\t" + filepath.ToSlash(source) + "\n"
	for _, tc := range []struct {
		name, contents, inventory, message string
		code                               int
	}{
		{"passed", "mode: count\nexample/fixture.go:2.16,4.2 1 1\n", inventory, "", 0},
		{"unloaded", "mode: count\n", inventory, "0/1 executable statement lines", 0},
		{"invalid inventory", "mode: count\n", "bad row", "invalid Go source inventory", 2},
		{"invalid profile", "bogus\n", inventory, "missing Go coverage profile header", 2},
		{"invalid entry", "mode: count\nbogus\n", inventory, "invalid Go coverage entry", 2},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if err := os.WriteFile(profile, []byte(tc.contents), 0600); err != nil {
				t.Fatal(err)
			}
			var output bytes.Buffer
			code := run([]string{profile}, strings.NewReader(tc.inventory), &output, &output)
			if code != tc.code || !strings.Contains(output.String(), tc.message) {
				t.Fatalf("exit code %d, output %q", code, output.String())
			}
		})
	}
}

func TestRunRejectsMissingInputs(t *testing.T) {
	var diagnostics bytes.Buffer
	if code := run(nil, strings.NewReader(""), io.Discard, &diagnostics); code != 2 ||
		!strings.Contains(diagnostics.String(), "usage: linecoverage") {
		t.Fatalf("exit code %d, diagnostics %q", code, diagnostics.String())
	}
	diagnostics.Reset()
	missing := filepath.Join(t.TempDir(), "missing.cover")
	if code := run([]string{missing}, strings.NewReader(""), io.Discard, &diagnostics); code != 2 ||
		!strings.Contains(diagnostics.String(), "missing.cover") {
		t.Fatalf("exit code %d, diagnostics %q", code, diagnostics.String())
	}
}

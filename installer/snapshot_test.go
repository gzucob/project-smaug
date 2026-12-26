package main

import (
	"archive/zip"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"io"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func snapshotFixture(t *testing.T, m *Manager, s State) Pending {
	t.Helper()
	release, err := m.manifest(s)
	if err != nil {
		t.Fatal(err)
	}
	imageHash := strings.Repeat("b", 64)
	compat := SnapshotContract{
		DataRevision: strings.Repeat("a", 64), CodeSHA256: strings.Repeat("c", 64),
		Calculation: "analysis", SourceParser: "sources", MongoMajor: 8, PostgresMajor: 17,
		MongoImage: "mongo@sha256:" + imageHash, PostgresImage: "postgres@sha256:" + imageHash,
	}
	release.Snapshot = &compat
	var meta snapshotMetadata
	meta.Format = 1
	meta.Revision = compat.DataRevision
	meta.Compatibility.SnapshotContract = compat
	meta.Compatibility.Schema = release.Schema
	meta.Validation.Verified = true
	meta.Validation.Equivalent = true
	meta.Validation.Doctor = new(int)
	meta.Validation.RestoredDoctor = new(int)
	meta.Validation.DatabaseImages = map[string]string{"mongo": "sha256:" + imageHash, "postgres": "sha256:" + imageHash}
	meta.Coverage = map[string]int64{}
	for _, name := range append(append([]string{}, mongoSnapshotCollections...), postgresSnapshotTables...) {
		meta.Coverage[name] = 1
	}
	if err := os.Mkdir(m.file("snapshot-import"), 0700); err != nil {
		t.Fatal(err)
	}
	for _, name := range []string{mongoPayload, postgresPayload} {
		data := []byte("fixture")
		if name == postgresPayload {
			if err := os.WriteFile(m.file("snapshot-import", name), data, 0600); err != nil {
				t.Fatal(err)
			}
		}
		sum := sha256.Sum256(data)
		meta.Payloads = append(meta.Payloads, snapshotPayload{name, int64(len(data)), hex.EncodeToString(sum[:])})
	}
	if err := writeJSON(m.file("snapshot-import", snapshotManifest), meta); err != nil {
		t.Fatal(err)
	}
	compat.ManifestSHA256, err = hashFile(m.file("snapshot-import", snapshotManifest))
	if err != nil {
		t.Fatal(err)
	}
	if err := writeJSON(m.file("releases", s.Version, "manifest.json"), release); err != nil {
		t.Fatal(err)
	}
	m.Config.MongoImage, m.Config.PostgresImage = compat.MongoImage, compat.PostgresImage
	return Pending{Target: s, Import: &InitialImport{Config: m.Config, Revision: compat.DataRevision}}
}

func TestApprovedSnapshotPreservesProducerAcrossRuntimeChanges(t *testing.T) {
	source, _ := managerFixture(t)
	snapshotFixture(t, source, source.State)
	release, err := source.manifest(source.State)
	if err != nil {
		t.Fatal(err)
	}
	var meta snapshotMetadata
	if err := readJSON(source.file("snapshot-import", snapshotManifest), &meta); err != nil {
		t.Fatal(err)
	}
	release.Snapshot.CodeSHA256 = strings.Repeat("f", 64)
	check := func() error {
		data, err := json.MarshalIndent(meta, "", "  ")
		if err != nil {
			t.Fatal(err)
		}
		sum := sha256.Sum256(data)
		release.Snapshot.ManifestSHA256 = hex.EncodeToString(sum[:])
		_, err = readSnapshotMetadata(data, release)
		return err
	}
	if err := check(); err != nil {
		t.Fatal(err)
	}
	meta.Format = 2
	if check() == nil {
		t.Fatal("accepted missing approval")
	}
	approval := snapshotApproval{Status: "approved", Revision: meta.Revision,
		Compatibility: meta.Compatibility, ApprovedAt: "2026-12-25T10:00:00Z",
		DatabaseImages: meta.Validation.DatabaseImages}
	data, err := json.Marshal(approval)
	if err != nil {
		t.Fatal(err)
	}
	meta.Validation.Approval = data
	sum := sha256.Sum256(data)
	meta.Validation.ApprovalSHA256 = hex.EncodeToString(sum[:])
	if err := check(); err != nil {
		t.Fatal(err)
	}
	meta.Validation.ApprovalSHA256 = strings.Repeat("0", 64)
	if check() == nil {
		t.Fatal("accepted changed approval")
	}
}

func TestEmbeddedArchiveReadsOnlyVerifiedEntries(t *testing.T) {
	path := filepath.Join(t.TempDir(), "native")
	file, err := os.Create(path)
	if err != nil {
		t.Fatal(err)
	}
	prefix := "launcher"
	_, _ = io.WriteString(file, prefix)
	archive := zip.NewWriter(file)
	archive.SetOffset(int64(len(prefix)))
	entry, err := archive.Create(mongoPayload)
	if err != nil {
		t.Fatal(err)
	}
	const dump = "mongo fixture"
	_, _ = io.WriteString(entry, dump)
	if err := archive.Close(); err != nil {
		t.Fatal(err)
	}
	_, _ = io.WriteString(file, embeddedFooter)
	file.Close()

	in, reader, err := openEmbedded(path)
	if err != nil {
		t.Fatal(err)
	}
	defer in.Close()
	entries, err := embeddedEntries(reader)
	if err != nil {
		t.Fatal(err)
	}
	if err := extractVerified(entries[mongoPayload], filepath.Join(t.TempDir(), mongoPayload), strings.Repeat("0", 64), int64(len(dump))); err == nil {
		t.Fatal("bad embedded checksum accepted")
	}
	sum := sha256.Sum256([]byte(dump))
	if err := extractVerified(entries[mongoPayload], filepath.Join(t.TempDir(), mongoPayload), hex.EncodeToString(sum[:]), int64(len(dump))); err != nil {
		t.Fatal(err)
	}
}

func TestNativePayloadSeparatesPreparedDatabasesFromRuntimeUpgrades(t *testing.T) {
	source, _ := managerFixture(t)
	snapshotFixture(t, source, source.State)
	release, err := source.manifest(source.State)
	if err != nil {
		t.Fatal(err)
	}
	files := map[string][]byte{}
	read := func(name string, path string) {
		t.Helper()
		data, err := os.ReadFile(path)
		if err != nil {
			t.Fatal(err)
		}
		files[name] = data
	}
	for name := range release.Files {
		read(name, source.file("releases", source.State.Version, name))
	}
	read("manifest.json", source.file("releases", source.State.Version, "manifest.json"))
	for _, name := range []string{snapshotManifest, postgresPayload} {
		read(name, source.file("snapshot-import", name))
	}
	writeNative := func(t *testing.T, omit string, corrupt string) string {
		t.Helper()
		path := filepath.Join(t.TempDir(), "prepared.zip")
		file, err := os.Create(path)
		if err != nil {
			t.Fatal(err)
		}
		defer file.Close()
		archive := zip.NewWriter(file)
		for name, data := range files {
			if name == omit {
				continue
			}
			entry, err := archive.Create(name)
			if err != nil {
				t.Fatal(err)
			}
			if name == corrupt {
				data = []byte(strings.Repeat("x", len(data)))
			}
			if _, err := entry.Write(data); err != nil {
				t.Fatal(err)
			}
		}
		if err := archive.Close(); err != nil {
			t.Fatal(err)
		}
		if _, err := io.WriteString(file, embeddedFooter); err != nil {
			t.Fatal(err)
		}
		return path
	}

	for _, fresh := range []bool{false, true} {
		instance := &Manager{Root: t.TempDir()}
		payload := writeNative(t, "", "")
		staged, err := instance.stageNativePayload(payload, release.Version, fresh)
		if err != nil || staged.Version != release.Version {
			t.Fatalf("stage %v: version %q, error %v", fresh, staged.Version, err)
		}
		if exists(instance.file(".native-staging")) {
			t.Fatal("temporary staging directory survived")
		}
		if exists(instance.file("snapshot-import")) != fresh {
			t.Fatal("prepared databases belong to fresh installs")
		}
		if fresh {
			if _, err := instance.verifiedStagedSnapshot(staged); err != nil {
				t.Fatalf("staged dumps failed verification: %v", err)
			}
		}
	}

	for _, tc := range []struct{ name, omit, corrupt, version, message string }{
		{"missing manifest", "manifest.json", "", release.Version, "missing or oversized installer manifest"},
		{"invalid JSON", "", "manifest.json", release.Version, "invalid character"},
		{"wrong version", "", "", "wrong", "does not match this installer"},
		{"missing runtime", "compose.yaml", "", release.Version, "missing or oversized runtime file"},
		{"corrupt dump", "", postgresPayload, release.Version, "embedded checksum mismatch"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			instance := &Manager{Root: t.TempDir()}
			_, err := instance.stageNativePayload(writeNative(t, tc.omit, tc.corrupt), tc.version, true)
			if err == nil || !strings.Contains(err.Error(), tc.message) {
				t.Fatalf("got %v, want %q", err, tc.message)
			}
			if exists(instance.file("snapshot-import")) || exists(instance.file(".native-staging")) {
				t.Fatal("failed staging left a prepared snapshot or temporary files")
			}
		})
	}
}

func TestSnapshotCorruptionAndWrongSchemaFailBeforeDocker(t *testing.T) {
	log := mockDocker(t)
	m, _ := managerFixture(t)
	p := snapshotFixture(t, m, m.State)
	if err := writeJSON(m.file("config.json"), m.Config); err != nil {
		t.Fatal(err)
	}
	release, _ := m.manifest(p.Target)
	release.Schema = "other-version"
	data, _ := os.ReadFile(m.file("snapshot-import", snapshotManifest))
	if _, err := readSnapshotMetadata(data, release); err == nil {
		t.Fatal("incompatible schema accepted")
	}
	if err := os.WriteFile(m.file("snapshot-import", postgresPayload), []byte("corrupt"), 0600); err != nil {
		t.Fatal(err)
	}
	p.Import.Started = true
	if err := m.finishInitialImport(p); err == nil || !strings.Contains(err.Error(), "checksum mismatch") {
		t.Fatalf("want checksum error, got %v", err)
	}
	if exists(log) || exists(m.file("prepared.json")) {
		t.Fatal("corrupt payload reached Docker or was marked prepared")
	}
}

func TestInterruptedSnapshotRestartsOnlyItsFreshProject(t *testing.T) {
	log := mockDocker(t)
	t.Setenv("SMAUG_SNAPSHOT_TEST_SCHEMA", "schema-a")
	m, _ := managerFixture(t)
	p := snapshotFixture(t, m, m.State)
	if err := os.Remove(m.file("config.json")); err != nil {
		t.Fatal(err)
	}
	if err := os.Remove(m.file("current.json")); err != nil {
		t.Fatal(err)
	}
	t.Setenv("SMAUG_DOCKER_FAIL", "pg_restore")
	if err := m.finishInitialImport(p); err == nil || exists(m.file("prepared.json")) {
		t.Fatal("partial restore was accepted")
	}
	first, _ := os.ReadFile(log)
	if strings.Contains(string(first), "down --volumes") || strings.Contains(string(first), "--wait-timeout") {
		t.Fatalf("unsafe first attempt: %s", first)
	}
	if err := readJSON(m.file("pending.json"), &p); err != nil || !p.Import.Started {
		t.Fatal("missing recoverable pending import", err)
	}
	t.Setenv("SMAUG_DOCKER_FAIL", "")
	if err := m.finishInitialImport(p); err != nil {
		t.Fatal(err)
	}
	if exists(m.file("snapshot-import")) || exists(m.file("pending.json")) {
		t.Fatal("temporary dumps or pending marker survived successful import")
	}
	commands, _ := os.ReadFile(log)
	resume := string(commands[len(first):])
	if !strings.Contains(resume, "down --volumes") || !strings.Contains(resume, "run --rm --no-deps -T cli init-mirror --snapshot") ||
		!strings.Contains(resume, `"release":"`+p.Target.Version+`","payload":{"name":"mongo.archive.xz"`) ||
		!strings.Contains(resume, "INSERT INTO refresh_checkpoint") ||
		strings.Contains(resume, "mongorestore") ||
		strings.Contains(resume, "cli prepare") ||
		strings.Contains(resume, "migrate upgrade") || !strings.Contains(resume, "--wait-timeout") {
		t.Fatalf("incorrect resumed commands: %s", resume)
	}
	var receipt preparedSnapshot
	if err := readJSON(m.file("prepared.json"), &receipt); err != nil ||
		receipt.Project != m.Config.Project || receipt.Revision != p.Import.Revision {
		t.Fatal("missing installation-local receipt", err)
	}
	if exists(m.file("previous.json")) {
		t.Fatal("a fresh installation cannot have a previous release")
	}
}

func TestPreparedReleaseKeepsExistingDatabases(t *testing.T) {
	log := mockDocker(t)
	t.Setenv("SMAUG_SNAPSHOT_TEST_SCHEMA", "schema-b")
	m, next := managerFixture(t)
	before, _ := json.Marshal(m.Config)
	existing := m.Config
	snapshotFixture(t, m, next)
	m.Config = existing
	if err := m.transition(next); err != nil {
		t.Fatal(err)
	}
	commands, _ := os.ReadFile(log)
	for _, unwanted := range []string{"down --volumes", "mongorestore", "pg_restore", "cli prepare"} {
		if strings.Contains(string(commands), unwanted) {
			t.Fatalf("existing database received %q", unwanted)
		}
	}
	after, _ := json.Marshal(m.Config)
	if string(before) != string(after) {
		t.Fatal("upgrade replaced the existing configuration")
	}
}

func TestPreparedReleaseHonorsPersistedAutoRefresh(t *testing.T) {
	log := mockDocker(t)
	m, _ := managerFixture(t)
	if err := m.newConfig("backend", 18000, 13000); err != nil {
		t.Fatal(err)
	}
	if !m.Config.AutoPriceRefresh {
		t.Fatal("new installations must enable automatic refresh")
	}
	snapshotFixture(t, m, m.State)
	t.Setenv("AUTO_PRICE_REFRESH", "inherited")
	for _, enabled := range []bool{true, false} {
		m.Config.AutoPriceRefresh = enabled
		if err := writeJSON(m.file("config.json"), m.Config); err != nil {
			t.Fatal(err)
		}
		if err := readJSON(m.file("config.json"), &m.Config); err != nil {
			t.Fatal(err)
		}
		if err := m.compose(m.State, nil, nil, "verify-auto-refresh"); err != nil {
			t.Fatal(err)
		}
	}
	data, err := os.ReadFile(log)
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(data), "AUTO_PRICE_REFRESH=true") ||
		!strings.Contains(string(data), "AUTO_PRICE_REFRESH=false") ||
		strings.Contains(string(data), "AUTO_PRICE_REFRESH=inherited") {
		t.Fatalf("unexpected Compose refresh settings: %s", data)
	}
}

import { strict as assert } from 'node:assert';
import { test } from 'node:test';
import { detectPlatform, dockerURL, downloadURL, githubURL, installerName, parsePublishedRelease } from './downloads.ts';

test('the universal ZIP is versioned and ignores the system', () => {
  assert.equal(installerName('2026.10.18-aaaaaaaaaaaa'), 'smaug-compose-2026.10.18-aaaaaaaaaaaa.zip');
});

test('platform suggestion does not treat phones as desktop installers', () => {
  assert.equal(detectPlatform('Mozilla/5.0 (Windows NT 10.0; Win64; x64)'), 'windows');
  assert.equal(detectPlatform('Mozilla/5.0 (Macintosh; Intel Mac OS X)'), 'macos');
  assert.equal(detectPlatform('Mozilla/5.0 (X11; Linux aarch64)'), 'linux');
  assert.equal(detectPlatform('Macintosh', 5), '');
  for (const ua of ['Linux; Android 15', 'iPhone; CPU iPhone OS like Mac OS X', 'iPad; CPU OS like Mac OS X', 'unknown']) {
    assert.equal(detectPlatform(ua), '');
  }
});

test('Docker instructions match the detected platform', () => {
  const base = 'https://docs.docker.com/desktop/setup/install/';
  assert.equal(dockerURL(''), base);
  assert.equal(dockerURL('windows'), base + 'windows-install/');
  assert.equal(dockerURL('macos'), base + 'mac-install/');
  assert.equal(dockerURL('linux'), base + 'linux/');
});

test('downloads require the exact asset in the selected published release', () => {
  const name = installerName('2026.10.18-aaaaaaaaaaaa');
  const version = '2026.10.18-aaaaaaaaaaaa';
  const url = `${githubURL}/releases/download/${version}/${name}`;
  assert.equal(downloadURL({ version, assets: { [name]: url } }, name), url);
  assert.equal(downloadURL({ version, assets: {} }, name), null);
  assert.equal(downloadURL({ version, assets: { [name]: 'https://example.com/installer.exe' } }, name), null);
  assert.equal(downloadURL({ version: null, assets: {} }, name), null);
  assert.equal(downloadURL(null, name), null);
  for (const other of ['smaug-runtime.json', 'smaug-mongo.archive.xz', installerName('2026.10.18-bbbbbbbbbbbb')]) {
    const assets = { [other]: `${githubURL}/releases/download/${version}/${other}` };
    assert.equal(downloadURL({ version, assets }, other), null);
  }
});

test('unavailable or malformed release metadata cannot break the download page', () => {
  for (const value of [null, [], {}, { version: {}, assets: {} }, { version: 'latest', assets: {} }, { version: null, assets: [] }, { version: null, assets: { file: 123 } }]) {
    assert.equal(parsePublishedRelease(value), null);
  }
  assert.deepEqual(parsePublishedRelease({ version: null, assets: {} }), { version: null, assets: {} });
});

import { strict as assert } from 'node:assert';
import { mkdtemp, readFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { test } from 'node:test';
import { createManifest, prepareRelease } from './prepare-release.mjs';
import { githubURL, installerName } from '../src/downloads.ts';

function publishedRelease() {
  const tag = '2026.10.18-aaaaaaaaaaaa';
  const assets = [];
  for (const edition of ['full', 'backend']) {
    for (const platform of ['windows', 'macos', 'linux']) {
      for (const architecture of ['amd64', 'arm64']) {
        const name = installerName(platform, architecture, edition);
        for (const filename of [name, `${name}.sha256`]) {
          assets.push({ name: filename, state: 'uploaded', size: 100, browser_download_url: `${githubURL}/releases/download/${tag}/${filename}` });
        }
      }
    }
  }
  return { tag_name: tag, draft: false, prerelease: false, published_at: '2026-10-18T00:00:00Z', assets };
}

test('site downloads come from a complete published release', () => {
  const manifest = createManifest(publishedRelease());
  assert.equal(Object.keys(manifest.assets).length, 12);
  assert.ok(manifest.assets['smaug-backend-installer-macos-arm64.dmg']);
});

test('the publication workflow can stage the site for a complete draft', () => {
  const release = { ...publishedRelease(), draft: true, published_at: null };
  release.assets[0].browser_download_url = `${githubURL}/releases/download/untagged-placeholder/${release.assets[0].name}`;
  assert.throws(() => createManifest(release));
  const manifest = createManifest(release, { draft: true });
  assert.equal(manifest.version, release.tag_name);
  assert.equal(manifest.assets[release.assets[0].name], `${githubURL}/releases/download/${release.tag_name}/${release.assets[0].name}`);
  release.assets.pop();
  assert.throws(() => createManifest(release, { draft: true }));
});

test('old releases, missing checksums and wrong download origins cannot be deployed', () => {
  for (const mutate of [
    (release) => { release.draft = true; },
    (release) => { release.prerelease = true; },
    (release) => { release.published_at = null; },
    (release) => { release.assets.pop(); },
    (release) => { release.assets[0].browser_download_url = 'https://example.com/file'; },
    (release) => { release.assets[0].state = 'new'; },
    (release) => { release.assets[0].size = 0; },
    (release) => { release.assets.push(release.assets[0]); },
  ]) {
    const release = publishedRelease();
    mutate(release);
    assert.throws(() => createManifest(release));
  }
});

test('staging fetches the approved draft and writes its assets to the download manifest', async (t) => {
  const directory = await mkdtemp(join(tmpdir(), 'smaug-release-test-'));
  t.after(() => rm(directory, { recursive: true, force: true }));
  const output = join(directory, 'release.json');
  const release = { ...publishedRelease(), draft: true, published_at: null };
  const env = { SMAUG_RELEASE_TAG: release.tag_name, SMAUG_RELEASE_DRAFT_ID: '42', GITHUB_TOKEN: 'test-token' };
  const fetch = t.mock.method(globalThis, 'fetch', async (url, { headers }) => {
    assert.match(url, /\/releases\/42$/);
    assert.equal(headers.Authorization, 'Bearer test-token');
    return Response.json(release);
  });

  await prepareRelease({ env, output });
  const manifest = createManifest(release, { draft: true });
  assert.deepEqual(JSON.parse(await readFile(output, 'utf8')), manifest);

  await assert.rejects(prepareRelease({ env: { ...env, SMAUG_RELEASE_DRAFT_ID: 'latest' }, output }), /exact installer version/);
  fetch.mock.mockImplementation(async () => new Response(null, { status: 404 }));
  await assert.rejects(prepareRelease({ env, output }), /HTTP 404/);
  fetch.mock.mockImplementation(async () => Response.json({ ...release, tag_name: '2026.10.18-bbbbbbbbbbbb' }));
  await assert.rejects(prepareRelease({ env, output }), /Unexpected installer version/);
  assert.deepEqual(JSON.parse(await readFile(output, 'utf8')), manifest);
});

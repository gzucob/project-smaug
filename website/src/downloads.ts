export const repository = 'gzucob/project-smaug';
export const githubURL = `https://github.com/${repository}`;
export type Platform = 'windows' | 'macos' | 'linux';
export type PublishedRelease = {
  version: string | null;
  assets: Record<string, string>;
};

export function parsePublishedRelease(value: unknown): PublishedRelease | null {
  if (!value || typeof value !== 'object' || !('version' in value) || !('assets' in value)) return null;
  if (value.version !== null && (typeof value.version !== 'string' || !/^\d{4}\.\d{2}\.\d{2}-[a-f0-9]{12}$/.test(value.version))) return null;
  if (!value.assets || typeof value.assets !== 'object' || Array.isArray(value.assets)) return null;
  const assets: Record<string, string> = {};
  for (const [name, url] of Object.entries(value.assets)) {
    if (typeof url !== 'string') return null;
    assets[name] = url;
  }
  return { version: value.version, assets };
}

export function installerName(version: string): string {
  return `smaug-compose-${version}.zip`;
}

export function launchCommand(platform: Platform): string {
  const script = { windows: '.\\install-windows.bat', macos: 'sh install-macos.command', linux: 'sh install-linux.sh' };
  return script[platform];
}

export function detectPlatform(userAgent: string, touchPoints = 0): Platform | '' {
  if (/Android|iPhone|iPad|iPod|Mobile/i.test(userAgent) || (/Macintosh/i.test(userAgent) && touchPoints > 1)) return '';
  if (/Windows/i.test(userAgent)) return 'windows';
  if (/Macintosh|Mac OS X/i.test(userAgent)) return 'macos';
  if (/Linux/i.test(userAgent)) return 'linux';
  return '';
}

export function downloadURL(release: PublishedRelease | null, filename: string): string | null {
  if (!release?.version || !/^\d{4}\.\d{2}\.\d{2}-[a-f0-9]{12}$/.test(release.version)) return null;
  const archive = installerName(release.version);
  if (filename !== archive && filename !== archive + '.sha256') return null;
  const expected = `${githubURL}/releases/download/${release.version}/${filename}`;
  return release.assets[filename] === expected ? expected : null;
}

export function dockerURL(platform: Platform | ''): string {
  const paths = { windows: 'windows-install/', macos: 'mac-install/', linux: 'linux/' };
  return `https://docs.docker.com/desktop/setup/install/${platform ? paths[platform] : ''}`;
}

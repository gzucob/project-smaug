# Generate a certified snapshot from the local mirror, in disposable databases.
param(
    [string]$SourceContainer,
    [string]$SourceSnapshot,
    [string]$AsOf,
    [string]$OutputRoot
)
$ErrorActionPreference = 'Stop'
$repository = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..\..')).Path
if (-not $OutputRoot) { $OutputRoot = Join-Path $repository '.artifacts\snapshots' }
if ($SourceContainer -and $SourceSnapshot) { throw 'Choose a source container or a source snapshot.' }

$commit = & git -C $repository rev-parse HEAD
if ($LASTEXITCODE -ne 0) { throw 'Could not read the repository commit.' }
$gitDirectory = & git -C $repository rev-parse --path-format=absolute --git-common-dir
if ($LASTEXITCODE -ne 0) { throw 'Could not locate the Git directory.' }
$changes = @(& git -C $repository status --porcelain -- src scripts alembic pyproject.toml uv.lock)
if ($changes.Count) { Write-Warning "Uncommitted code is not certified. Using commit $commit." }

if (-not $SourceSnapshot -and -not $SourceContainer) {
    $names = @(& docker ps --filter 'label=com.docker.compose.project=project-smaug-local' --filter 'label=com.docker.compose.service=mongo' --format '{{.Names}}')
    if ($LASTEXITCODE -ne 0) { throw 'Docker is not accessible. Start Docker and retry.' }
    if ($names.Count -ne 1) { throw 'Start the local MongoDB or pass -SourceContainer.' }
    $SourceContainer = $names[0]
}

New-Item -ItemType Directory -Force -Path $OutputRoot | Out-Null
$OutputRoot = (Resolve-Path -LiteralPath $OutputRoot).Path
# Two dumps, plus one disposable database pair at a time.
$drive = [System.IO.DriveInfo]::new([System.IO.Path]::GetPathRoot($OutputRoot))
if ($drive.AvailableFreeSpace -lt 30GB) { throw 'At least 30 GiB must be free.' }

$image = 'smaug-snapshot-runner:local'
& docker build --quiet --tag $image (Join-Path $PSScriptRoot '.') | Out-Null
if ($LASTEXITCODE -ne 0) { throw 'Could not build the snapshot runner.' }

$name = 'snapshot-' + (Get-Date -Format 'yyyyMMdd-HHmmss')
# The host network reaches the internal network of the disposable databases.
$run = @('run', '--rm', '--init', '--stop-timeout', '120', '--name', "smaug-$name", '--network', 'host',
    '--mount', 'type=bind,src=/var/run/docker.sock,dst=/var/run/docker.sock',
    '--mount', "type=bind,src=$gitDirectory,dst=/repository,readonly",
    '--mount', "type=bind,src=$OutputRoot,dst=/output")
$certify = @($commit, '--output', "/output/$name")
if ($SourceSnapshot) {
    $source = (Resolve-Path -LiteralPath $SourceSnapshot).Path
    $run += @('--mount', "type=bind,src=$source,dst=/source,readonly")
    $certify += @('--source-snapshot', '/source')
} else {
    Write-Host "Source: $SourceContainer"
    $certify += @('--source-container', $SourceContainer)
}
if ($AsOf) { $certify += @('--as-of', $AsOf) }
& docker @run $image @certify
if ($LASTEXITCODE -ne 0) { throw "Certification failed. See $OutputRoot\$name-work" }

$output = Join-Path $OutputRoot $name
Write-Host "Certified snapshot: $output"
Get-ChildItem -LiteralPath $output | ForEach-Object {
    $hash = (Get-FileHash -LiteralPath $_.FullName -Algorithm SHA256).Hash.ToLowerInvariant()
    Write-Host ('{0}  {1} ({2:N0} bytes)' -f $hash, $_.Name, $_.Length)
}

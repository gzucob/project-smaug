param([Parameter(Mandatory=$true)][ValidateSet('install','update')][string]$Mode,
      [ValidateSet('full','backend')][string]$Edition = 'full')
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
$env:COMPOSE_PROFILES = $null
function Invoke-Docker { & docker @args; if ($LASTEXITCODE -ne 0) { throw "Docker failed ($LASTEXITCODE)" } }
function Compose { Invoke-Docker compose --project-name smaug-compose -f compose.yaml @args }
$checksums = Get-Content -LiteralPath SHA256SUMS
if (-not $checksums) { throw 'Empty checksum list.' }
$checksums | ForEach-Object {
    if ($_ -cnotmatch '^[0-9a-f]{64}  [A-Za-z0-9._-]+$') { throw 'Invalid checksum entry.' }
    $parts = $_ -split '  ', 2
    $stream = [System.IO.File]::OpenRead((Join-Path $PSScriptRoot $parts[1]))
    try {
        $digest = [System.Security.Cryptography.SHA256]::Create()
        try { $hash = [BitConverter]::ToString($digest.ComputeHash($stream)).Replace('-', '').ToLowerInvariant() }
        finally { $digest.Dispose() }
    } finally { $stream.Dispose() }
    if ($hash -ne $parts[0]) { throw "Checksum mismatch: $($parts[1])" }
}
Invoke-Docker info | Out-Null
if ($Mode -eq 'install') {
    $existing = @(Invoke-Docker volume ls -q --filter 'name=^smaug-compose_')
    if ($existing.Count -gt 0) { throw 'Installation volumes already exist. Use update for an existing installation.' }
    Compose up -d --wait mongo postgres
    Compose run --rm --no-deps -T restore
    Compose run --rm --no-deps -T seed
} else {
    Invoke-Docker volume inspect smaug-compose_mongo-data smaug-compose_postgres-data | Out-Null
    Compose up -d --wait mongo postgres
    Compose run --rm --no-deps -T check-schema
}
if ($Edition -eq 'full') { Compose --profile full up -d --wait api frontend }
else { Compose up -d --wait api }
Write-Host 'Smaug is ready at http://localhost:8000 (Full: http://localhost:3000).'

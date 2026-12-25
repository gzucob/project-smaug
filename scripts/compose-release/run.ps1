param([Parameter(Mandatory=$true)][ValidateSet('install','update')][string]$Mode,
      [ValidateSet('full','backend')][string]$Edition)
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
$env:COMPOSE_PROFILES = $null
function Invoke-Docker { & docker @args; if ($LASTEXITCODE -ne 0) { throw "Docker failed ($LASTEXITCODE)" } }
function Compose { Invoke-Docker compose --project-name smaug-compose -f compose.yaml @args }
if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    throw 'Docker is missing. Install Docker Desktop with Compose, then retry.'
}
Write-Host "Checking files and Docker..."
$checksums = Get-Content -LiteralPath SHA256SUMS
if (-not $checksums) { throw 'Empty checksum list.' }
$checksums | ForEach-Object {
    if ($_ -cnotmatch '^[0-9a-f]{64}  [A-Za-z0-9._-]+$') { throw 'Invalid checksum entry.' }
    $parts = $_ -split '  ', 2
    if ($Mode -eq 'update' -and $parts[1] -in @('postgres.dump','snapshot-manifest.json','mongo-seed.json','verify.sql')) { return }
    $stream = [System.IO.File]::OpenRead((Join-Path $PSScriptRoot $parts[1]))
    try {
        $digest = [System.Security.Cryptography.SHA256]::Create()
        try { $hash = [BitConverter]::ToString($digest.ComputeHash($stream)).Replace('-', '').ToLowerInvariant() }
        finally { $digest.Dispose() }
    } finally { $stream.Dispose() }
    if ($hash -ne $parts[0]) { throw "Checksum mismatch: $($parts[1])" }
}
try { Invoke-Docker info 2>$null | Out-Null }
catch { throw 'Docker is not running or inaccessible. Start Docker Desktop and retry.' }
try { Invoke-Docker compose version | Out-Null }
catch { throw 'Docker Compose is missing. Install Docker Desktop with Compose and retry.' }
Write-Host "Checking images and installation..."
$image = Compose config --images prepare
function Status-Run { Invoke-Docker run --rm -e SMAUG_RUNTIME_CONTEXT=installation --mount 'type=volume,src=smaug-compose_installation,dst=/data/installation' --mount "type=bind,src=$PSScriptRoot,dst=/input,readonly" $image smaug installation-status @args }
$existing = @(Invoke-Docker volume ls -q --filter 'name=^smaug-compose_')
if ($existing.Count -eq 0) {
    if ($Mode -eq 'update') { throw 'No installation found. Run install first.' }
    Invoke-Docker volume create --label 'com.docker.compose.project=smaug-compose' --label 'com.docker.compose.volume=installation' smaug-compose_installation | Out-Null
    $statusArgs = @('--reserve')
    if ($Edition) { $statusArgs += @('--edition', $Edition) }
    $status = Status-Run @statusArgs
} elseif ($existing.Count -eq 1 -and $existing[0] -eq 'smaug-compose_installation') {
    $labels = Invoke-Docker volume inspect --format '{{json .Labels}}' smaug-compose_installation | ConvertFrom-Json
    if ($labels.'com.docker.compose.project' -ne 'smaug-compose' -or $labels.'com.docker.compose.volume' -ne 'installation') {
        throw 'Unrecognized installation volume. Preserve it and resolve ownership before retrying.'
    }
    $statusArgs = @('--reserve')
    if ($Edition) { $statusArgs += @('--edition', $Edition) }
    try { $status = Status-Run @statusArgs }
    catch { throw 'Could not inspect installation state. Preserve the volume and check the error above.' }
    if ($status -ne 'reserved') { throw 'Installation databases are missing. Preserve the volume and restore the missing data before retrying.' }
} else {
    try { Invoke-Docker volume inspect smaug-compose_installation 2>$null | Out-Null }
    catch { throw 'Unrecognized installation volumes. Preserve them and resolve ownership before retrying.' }
    $statusArgs = @()
    if ($Edition) { $statusArgs += @('--edition', $Edition) }
    try { $status = Status-Run @statusArgs }
    catch { throw 'Could not inspect installation state. Check the error above; if another installation is running, wait and retry. Preserve the volumes.' }
}
if ($status -notin @('full', 'backend', 'reserved', 'pending','runtime')) { throw 'Unrecognized installation state.' }
if ($Mode -eq 'update' -and $status -in @('reserved', 'pending')) { throw 'Installation is incomplete. Run install to resume.' }
if ($status -ne 'reserved') {
    try { Invoke-Docker volume inspect smaug-compose_mongo-data smaug-compose_postgres-data 2>$null | Out-Null }
    catch { throw 'Installation databases are missing. Preserve the volumes and restore the missing data before retrying.' }
}
function Invoke-RuntimeAction($Name, $Step, $Selected) {
    if ($Name -cnotin @('active','candidate','trial') -or $Selected -cnotin @('full','backend')) { throw 'Invalid runtime request' }
    $base = @('compose','--project-name','smaug-compose','-f',".smaug/$Name.yaml",'--profile','full')
    $services = @('api')
    if ($Selected -eq 'full') { $services += 'frontend' }
    switch ($Step) {
        'validate' {
            Invoke-Docker @base config --quiet
            Invoke-Docker @base pull --policy missing mongo postgres @services
        }
        'databases' { Invoke-Docker @base up -d --wait mongo postgres }
        'stop' { Invoke-Docker @base stop @services }
        'start' { Invoke-Docker @base up -d --wait @services }
        'migrate' { Invoke-Docker @base run --rm --no-deps -T migrate }
        'recalculate' { Invoke-Docker @base run --rm --no-deps -T --entrypoint python prepare -m smaug.entrypoints.runtime_upgrade recalculate }
        'check' { Invoke-Docker @base run --rm --no-deps -T --entrypoint python prepare -m smaug.entrypoints.runtime_upgrade check }
        'probe' {
            Invoke-Docker @base run --rm --no-deps -T cli check-installation
            Invoke-Docker @base exec -T api python -m smaug.entrypoints.runtime_upgrade probe
        }
        default { throw 'Invalid runtime action' }
    }
}
function Invoke-Runtime {
    Invoke-Docker volume inspect smaug-compose_sources smaug-compose_cache | Out-Null
    $process = New-Object System.Diagnostics.Process
    $process.StartInfo.FileName = $env:ComSpec
    $process.StartInfo.WorkingDirectory = $PSScriptRoot
    $process.StartInfo.Arguments = "/d /c docker compose --project-name smaug-compose -f compose.yaml run --rm --no-deps -T --entrypoint python prepare -m smaug.entrypoints.runtime_upgrade $Mode $Edition"
    $process.StartInfo.UseShellExecute = $false
    $process.StartInfo.RedirectStandardInput = $true
    $process.StartInfo.RedirectStandardOutput = $true
    try {
        $process.Start() | Out-Null
        while ($null -ne ($line = $process.StandardOutput.ReadLine())) {
            if ($line -ceq 'done') { break }
            $request = $line.Split(' ')
            if ($request[0] -ceq 'confirm') {
                $answer = Read-Host "Update Smaug to $($request[1])? [y/N]"
                if ($answer -in @('y','yes','s','sim')) { $process.StandardInput.WriteLine('ok') }
                else { $process.StandardInput.WriteLine('cancel') }
                continue
            }
            try {
                Invoke-RuntimeAction @request
                $reply = 'ok'
            } catch {
                Write-Warning $_
                $reply = 'failed'
            }
            $process.StandardInput.WriteLine($reply)
        }
        $process.WaitForExit()
        if ($process.ExitCode -ne 0 -or $line -cne 'done') {
            throw 'Upgrade interrupted. Preserve the volumes and rerun update.'
        }
        Write-Host 'Smaug is ready.'
    } finally {
        $process.StandardInput.Close()
        $process.Dispose()
    }
}
if ($Mode -eq 'update' -or $status -eq 'runtime') {
    Invoke-Runtime
    exit 0
}
Write-Host "Starting MongoDB and PostgreSQL..."
try { Compose up -d --wait mongo postgres }
catch { throw 'Could not start the databases. Check Docker and retry; existing data was preserved.' }
$prepareArgs = @()
if ($Edition) { $prepareArgs += @('--edition', $Edition) }
Write-Host "Preparing and validating saved data..."
try { $selected = Compose run --rm --no-deps -T prepare @prepareArgs }
catch { throw 'Preparation failed. Check the error above and run install again to resume; do not delete existing volumes.' }
if ($selected -notin @('full', 'backend')) { throw 'Invalid edition returned by preparation.' }
Invoke-Runtime
if ($selected -eq 'full') {
    $port = if ($env:WEB_PORT) { $env:WEB_PORT } else { '3000' }
    $url = "http://localhost:$port"
    Write-Host "Smaug is ready at $url"
    try { Start-Process $url } catch { Write-Warning "Open $url in your browser." }
} else {
    $port = if ($env:API_PORT) { $env:API_PORT } else { '8000' }
    Write-Host "Smaug API is ready at http://localhost:$port"
}
Write-Host "Follow updates with docker compose --project-name smaug-compose -f .smaug/active.yaml run --rm --no-deps cli refresh-status --watch"

# setup_pc.ps1 - set up the daily Dublin City document update on this laptop
# Run from PowerShell (no admin needed) with the one-line command from the instructions.
# 'Continue' on purpose: in Windows PowerShell 5.1, warnings that ssh/pip print would
# otherwise stop the script. Real failures are checked explicitly below.
$ErrorActionPreference = 'Continue'
if (-not $b) { $b = 'https://raw.githubusercontent.com/samtranum/council-tracker/claude/gallant-thompson-90dna9/server-setup' }
$Server = 'root@178.105.145.32'
$Work   = Join-Path $HOME 'council-crawl'
$App    = Join-Path $Work 'app'
$TaskName = 'Council Document Update'

function Say($m)  { Write-Host "`n==> $m" -ForegroundColor Cyan }
function Warn($m) { Write-Host "WARNING: $m" -ForegroundColor Yellow }
function Fail($m) { Write-Host "ERROR: $m" -ForegroundColor Red; throw $m }

# ---------------------------------------------------------------------------
Say '1/6  Finding Python'
$py = $null
$probe = 'import sys; print(sys.executable)'
$finders = @(
    { py -3 -c $probe },
    { python -c $probe },
    { python3 -c $probe }
)
foreach ($find in $finders) {
    try {
        $exe = (& $find 2>$null | Select-Object -Last 1)
        if ($LASTEXITCODE -eq 0 -and $exe -and (Test-Path $exe.Trim())) { $py = $exe.Trim(); break }
    } catch { }
}
if (-not $py) { Fail 'Python was not found. Install it from https://www.python.org/downloads/ (tick "Add to PATH") and run this again.' }
& $py -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)'
if ($LASTEXITCODE -ne 0) { Fail "Python at $py is too old (need 3.9 or newer)." }
$pyw = Join-Path (Split-Path $py) 'pythonw.exe'
if (-not (Test-Path $pyw)) { $pyw = $py }
Write-Host "Using $py"

# ---------------------------------------------------------------------------
Say '2/6  Installing the Python libraries the crawler needs'
& $py -m pip install --user --quiet --disable-pip-version-check requests beautifulsoup4 pypdf
if ($LASTEXITCODE -ne 0) { Fail 'Could not install requests / beautifulsoup4 / pypdf.' }

# ---------------------------------------------------------------------------
Say '3/6  Downloading the updater'
New-Item -ItemType Directory -Force -Path $App | Out-Null
foreach ($f in @('council_crawler.py', 'pc_update.py')) {
    Invoke-WebRequest -UseBasicParsing -Uri "$b/$f" -OutFile (Join-Path $App $f) -ErrorAction Stop
}
Write-Host "Saved in $App"

# ---------------------------------------------------------------------------
Say '4/6  Finding the key that logs in to the server'
$candidates = New-Object System.Collections.Generic.List[string]
# the key named in the old crawler's config.py, if it can be found
$searchIn = @('Desktop', 'Documents', 'OneDrive\Desktop', 'OneDrive\Documents') | ForEach-Object { Join-Path $HOME $_ } | Where-Object { Test-Path $_ }
$configs = Get-ChildItem -Path $searchIn -Filter 'config.py' -Recurse -Depth 5 -ErrorAction SilentlyContinue
foreach ($c in $configs) {
    $m = Select-String -Path $c.FullName -Pattern 'SSH_KEY\s*=\s*r?["'']([^"'']+)["'']' -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($m) { $candidates.Add($m.Matches[0].Groups[1].Value) }
}
$sshDir = Join-Path $HOME '.ssh'
if (Test-Path $sshDir) {
    Get-ChildItem $sshDir -File | Where-Object {
        $_.Extension -ne '.pub' -and $_.Name -notmatch '^(known_hosts|config|authorized_keys)'
    } | ForEach-Object { $candidates.Add($_.FullName) }
}
$key = $null
foreach ($k in ($candidates | Select-Object -Unique)) {
    if (-not (Test-Path $k)) { continue }
    $out = & ssh -i $k -o BatchMode=yes -o StrictHostKeyChecking=accept-new -o ConnectTimeout=20 $Server 'echo key-ok' 2>$null
    if ($LASTEXITCODE -eq 0 -and "$out" -match 'key-ok') { $key = $k; break }
}
if (-not $key) {
    # maybe the default key / ssh-agent works
    $out = & ssh -o BatchMode=yes -o StrictHostKeyChecking=accept-new -o ConnectTimeout=20 $Server 'echo key-ok' 2>$null
    if ($LASTEXITCODE -eq 0 -and "$out" -match 'key-ok') { $key = '' }
}
if ($null -eq $key) {
    Fail ("No key on this laptop can log in to the server without a password. Tried: " + (($candidates | Select-Object -Unique) -join ', '))
}
if ($key) { Write-Host "Key that works: $key" } else { Write-Host 'The default SSH key works.' }
@{ server = $Server; ssh_key = $key; remote = '/opt/dcc-search' } | ConvertTo-Json | Set-Content -Encoding UTF8 (Join-Path $Work 'settings.json')

# ---------------------------------------------------------------------------
Say '5/6  Turning off the server''s own nightly crawl (Dublin City blocks the server)'
$sshArgs = @('-o', 'BatchMode=yes', '-o', 'ConnectTimeout=20')
if ($key) { $sshArgs = @('-i', $key) + $sshArgs }
& ssh @sshArgs $Server 'systemctl disable --now council-crawl.timer 2>/dev/null; echo done' | Out-Null
Write-Host 'Done.'

# ---------------------------------------------------------------------------
Say '6/6  Scheduling the daily update'
$action = New-ScheduledTaskAction -Execute $pyw -Argument "`"$(Join-Path $App 'pc_update.py')`" --quiet" -WorkingDirectory $App
$triggers = @(
    (New-ScheduledTaskTrigger -Daily -At '10:00'),
    (New-ScheduledTaskTrigger -Daily -At '14:00')
)
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit (New-TimeSpan -Hours 8) -MultipleInstances IgnoreNew
try {
    $logon = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
    $logon.Delay = 'PT15M'
    Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger ($triggers + $logon) -Settings $settings `
        -Description 'Fetches new Dublin City Council documents and sends them to councildocumentsearch.ie' -Force -ErrorAction Stop | Out-Null
    Write-Host 'Runs 15 minutes after you log in, and at 10:00 and 14:00 (or as soon as the laptop is next on).'
} catch {
    Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $triggers -Settings $settings `
        -Description 'Fetches new Dublin City Council documents and sends them to councildocumentsearch.ie' -Force -ErrorAction Stop | Out-Null
    Write-Host 'Runs at 10:00 and 14:00 each day (or as soon as the laptop is next on).'
}

Start-ScheduledTask -TaskName $TaskName
Write-Host ''
Write-Host '================================================================' -ForegroundColor Green
Write-Host '  ALL SET. The first update has started in the background.'     -ForegroundColor Green
Write-Host '  The first one can take an hour or two - keep the laptop open'  -ForegroundColor Green
Write-Host '  and plugged in. Later ones take a few minutes.'                -ForegroundColor Green
Write-Host '================================================================' -ForegroundColor Green
Write-Host "To watch progress, paste:   Get-Content `"$Work\log.txt`" -Wait -Tail 20"
Write-Host '(press Ctrl+C to stop watching - the update carries on)'

@echo off
setlocal
set "MANET_LAUNCHER=%~f0"
set "MANET_DEVELOPMENT=0"
set "MANET_LOCAL_SCRIPTS=0"
set "MANET_OFFLINE=0"
set "MANET_MAKE_KIT="
set "MANET_ELEVATED=0"
set "MANET_OTS_BUNDLE_B64="
set "MANET_CONSOLE=0"
:args
if "%~1"=="" goto :start
if /i "%~1"=="--ots-bundle-b64" (
    set "MANET_OTS_BUNDLE_B64=%~2"
    shift
    shift
    goto :args
)
if /i "%~1"=="--development" (set "MANET_DEVELOPMENT=1") else if /i "%~1"=="--local-scripts" (set "MANET_LOCAL_SCRIPTS=1") else if /i "%~1"=="--offline" (set "MANET_OFFLINE=1") else if /i "%~1"=="--make-kit" (set "MANET_MAKE_KIT=%~2" & shift) else if /i "%~1"=="--console" (set "MANET_CONSOLE=1") else if /i "%~1"=="--elevated" (set "MANET_ELEVATED=1") else (echo Usage: "Flash a Radio.cmd" [--development] [--local-scripts] [--offline] [--make-kit FOLDER] & exit /b 1)
shift
goto :args
:start
powershell.exe -NoProfile -ExecutionPolicy Bypass -Command "$s=[IO.File]::ReadAllText($env:MANET_LAUNCHER); $marker='# MANET_'+'POWERSHELL_START'; & ([scriptblock]::Create(($s -split [regex]::Escape($marker),2)[1]))"
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" pause
exit /b %RC%
# MANET_POWERSHELL_START
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
$stage = $null
$headers = @{'User-Agent'='manet-flasher'}
$base = 'https://github.com/very-srs/MANET/releases'
# A folder holding this file is an offline kit, see --make-kit.
$kitMarker = 'MANET-OFFLINE-KIT.txt'

function Test-Manifest($manifest, $tag) {
    if ($manifest.schema -ne 1 -or $manifest.tag -notmatch '^v[0-9]+(?:\.[0-9]+)+$' -or $manifest.tag -ne ('v' + $manifest.version) -or ($tag -and $tag -ne $manifest.tag)) {
        throw 'Invalid MANET release manifest.'
    }
    return $manifest
}

function Test-FileDigest($path, $size, $sha256) {
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { return $false }
    if ((Get-Item -LiteralPath $path).Length -ne $size) { return $false }
    return (Get-FileHash -Algorithm SHA256 -LiteralPath $path).Hash.ToLowerInvariant() -eq $sha256
}

# The stable release, or with --development the newest published build.
function Get-ReleaseManifest {
    $manifestUrl = "$base/latest/download/manet-release.json"
    $tag = $null
    if ($env:MANET_DEVELOPMENT -eq '1') {
        $releases = @()
        for ($page = 1; $page -le 100; $page++) {
            $batch = @(Invoke-RestMethod -Headers $headers -TimeoutSec 60 -Uri "https://api.github.com/repos/very-srs/MANET/releases?per_page=100&page=$page")
            $releases += $batch
            if ($batch.Count -lt 100) { break }
        }
        if ($page -gt 100) { throw 'Too many releases.' }
        $eligible = @($releases | Where-Object { -not $_.draft -and $_.published_at -and $_.tag_name -match '^v[0-9]+(?:\.[0-9]+)+$' -and @($_.assets | Where-Object name -eq 'manet-release.json').Count -gt 0 })
        if ($eligible.Count -eq 0) { throw 'No published MANET build is available.' }
        $selected = $eligible | Sort-Object -Property published_at,id -Descending | Select-Object -First 1
        $tag = $selected.tag_name
        $manifestUrl = "$base/download/$tag/manet-release.json"
    }
    $manifest = Test-Manifest (Invoke-RestMethod -Headers $headers -TimeoutSec 60 -Uri $manifestUrl) $tag
    $channel = if ($env:MANET_DEVELOPMENT -eq '1') { 'development' } else { 'stable' }
    Write-Host "Using $channel release $($manifest.version)"
    return $manifest
}

function Save-Manifest($manifest, $path) {
    [IO.File]::WriteAllText($path, ($manifest | ConvertTo-Json -Depth 10), (New-Object Text.UTF8Encoding($false)))
}

# Check a flasher ZIP against its manifest entry, then extract it.
function Expand-Flasher($bundle, $asset, $destination) {
    if (-not $asset -or $asset.size -gt 16777216 -or $asset.sha256 -notmatch '^[0-9a-f]{64}$') { throw 'Invalid flasher asset.' }
    if (-not (Test-FileDigest $bundle $asset.size $asset.sha256)) {
        throw 'Flasher download does not match its checksum.'
    }
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $archive = [IO.Compression.ZipFile]::OpenRead($bundle)
    try {
        $expanded = 0
        foreach ($entry in $archive.Entries) {
            $expanded += $entry.Length
            if ($entry.FullName -match '(^/|\\|(^|/)\.\.(/|$)|:)') { throw 'Unsafe flasher archive path.' }
        }
        if ($expanded -gt 33554432) { throw 'Flasher archive is too large.' }
    } finally { $archive.Dispose() }
    Expand-Archive -LiteralPath $bundle -DestinationPath $destination
    return $destination
}

# The offline bundle and Raspberry Pi OS image a kit carries.
function Get-OfflineAssets($manifest) {
    $image = $manifest.os_image
    if (-not $manifest.assets.'cm4-offline.tar' -or -not $image) {
        throw "Release $($manifest.version) has no offline bundle. Use a newer release."
    }
    $name = ($image.url -split '/')[-1]
    if ($name -notmatch '^[A-Za-z0-9_.-]+\.img\.xz$') { throw 'Invalid Raspberry Pi OS image in the release manifest.' }
    return [pscustomobject]@{ Image = $image; ImageName = $name }
}

function Save-KitFile($kit, $name, $url, $size, $sha256) {
    $target = Join-Path $kit $name
    if (Test-FileDigest $target $size $sha256) { Write-Host "  ${name}: already in the kit"; return }
    Write-Host ('  {0}: downloading {1:N0} MiB' -f $name, ($size / 1MB))
    $partial = "$target.partial"
    Invoke-WebRequest -UseBasicParsing -Headers $headers -TimeoutSec 3600 -Uri $url -OutFile $partial
    if (-not (Test-FileDigest $partial $size $sha256)) {
        Remove-Item -LiteralPath $partial -Force
        throw "$name does not match its checksum."
    }
    Move-Item -LiteralPath $partial -Destination $target -Force
}

# The programs pinned in a verified flasher ZIP: Raspberry Pi Imager for
# Linux and Windows, and rpiboot for Windows.
function Get-KitTools($bundle, $version) {
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $archive = [IO.Compression.ZipFile]::OpenRead($bundle)
    try {
        $entry = $archive.GetEntry('flasher-tools.json')
        if (-not $entry) { throw "Release $version does not name the programs a kit carries. Use a newer release." }
        $reader = New-Object IO.StreamReader($entry.Open())
        try { $pins = $reader.ReadToEnd() | ConvertFrom-Json } finally { $reader.Dispose() }
    } finally { $archive.Dispose() }
    foreach ($item in @($pins.files)) {
        if ($item.url -notmatch '^https://github\.com/raspberrypi/(?:rpi-imager|usbboot)/releases/download/[A-Za-z0-9._-]+/([A-Za-z0-9._-]+)$' -or
                $Matches[1] -ne $item.name -or $item.sha256 -notmatch '^[a-f0-9]{64}$' -or
                -not ($item.size -is [int] -or $item.size -is [long]) -or $item.size -le 0 -or $item.size -gt 268435456) {
            throw "Invalid program in the flasher's flasher-tools.json."
        }
    }
    return @($pins.files)
}

# Put the release's OpenTAKServer bundle in the kit, unpacked as the flasher
# copies it to cards. Older releases have none.
function Save-OtsBundle($kit, $manifest) {
    if (-not $manifest.ots_bundle) { return }
    $name = 'manet-ots-arm64.tar'
    $asset = $manifest.assets.$name
    if (-not $asset -or $manifest.ots_bundle.sums_sha256 -notmatch '^[0-9a-f]{64}$') { throw 'Invalid OpenTAKServer bundle in the release manifest.' }
    $folder = Join-Path $kit 'ots-bundle'
    $sums = Join-Path $folder 'SHA256SUMS'
    if ((Test-Path -LiteralPath $sums) -and (Get-FileHash -Algorithm SHA256 -LiteralPath $sums).Hash -eq $manifest.ots_bundle.sums_sha256) {
        $damaged = @([IO.File]::ReadAllLines($sums) | Where-Object {
            $file = Join-Path $folder $_.Substring(66)
            -not (Test-Path -LiteralPath $file) -or (Get-FileHash -Algorithm SHA256 -LiteralPath $file).Hash -ne $_.Substring(0, 64)
        })
        if ($damaged.Count -eq 0) { Write-Host '  ots-bundle: already in the kit'; return }
    }
    Save-KitFile $kit $name "$base/download/$($manifest.tag)/$name" $asset.size $asset.sha256
    if (Test-Path -LiteralPath $folder) { Remove-Item -LiteralPath $folder -Recurse -Force }
    New-Item -ItemType Directory -Path $folder | Out-Null
    $archive = Join-Path $kit $name
    & tar -x -f $archive -C $folder
    if ($LASTEXITCODE -ne 0) { throw 'Could not unpack the OpenTAKServer bundle.' }
    Remove-Item -LiteralPath $archive -Force
}

# Fill a folder, such as a USB stick, with the launchers, setup scripts, image
# and packages for one release, so a computer without internet can flash CM4
# radios from it. Writing a folder needs no administrator access.
function New-OfflineKit($kit) {
    if ($env:MANET_OFFLINE -eq '1' -or $env:MANET_LOCAL_SCRIPTS -eq '1') {
        throw '--make-kit cannot be combined with --offline or --local-scripts.'
    }
    $manifest = Get-ReleaseManifest
    $offline = Get-OfflineAssets $manifest
    New-Item -ItemType Directory -Path $kit -Force | Out-Null
    $kit = (Resolve-Path -LiteralPath $kit).Path
    # Until the marker is written again, a half-filled kit is not a kit.
    Remove-Item -LiteralPath (Join-Path $kit $kitMarker) -Force -ErrorAction SilentlyContinue
    Write-Host "Filling $kit"
    foreach ($name in @('manet-flasher.zip', 'flash-a-radio.sh', 'Flash-a-Radio.cmd', 'cm4-install.tar.gz', 'cm4-offline.tar')) {
        $asset = $manifest.assets.$name
        if (-not $asset) { throw "Release $($manifest.version) is missing $name." }
        Save-KitFile $kit $name "$base/download/$($manifest.tag)/$name" $asset.size $asset.sha256
    }
    Save-KitFile $kit $offline.ImageName $offline.Image.url $offline.Image.size $offline.Image.sha256
    Save-OtsBundle $kit $manifest
    $tools = Join-Path $kit 'tools'
    New-Item -ItemType Directory -Path $tools -Force | Out-Null
    foreach ($item in (Get-KitTools (Join-Path $kit 'manet-flasher.zip') $manifest.version)) {
        Save-KitFile $tools $item.name $item.url $item.size $item.sha256
    }
    Save-Manifest $manifest (Join-Path $kit 'manet-release.json')
    $text = "MANET offline kit, release $($manifest.version)`r`n`r`n" +
        "This folder holds everything needed to flash CM4 radios that set`r`n" +
        "themselves up without internet, on a computer with no network.`r`n`r`n" +
        "Linux:   bash flash-a-radio.sh`r`n" +
        "Windows: double-click Flash-a-Radio.cmd`r`n`r`n" +
        "Offline setup needs Raspberry Pi Imager 1.9 or later, and rpiboot for`r`n" +
        "a CM4. The tools folder holds Raspberry Pi Imager for Linux and`r`n" +
        "Windows, and rpiboot for Windows. The flasher uses or offers them`r`n" +
        "when this computer does not have them. On Linux, install rpiboot`r`n" +
        "before this computer goes offline (Debian and Ubuntu: apt install`r`n" +
        "rpiboot). Saved settings are kept in a folder here.`r`n"
    [IO.File]::WriteAllText((Join-Path $kit $kitMarker), $text)
    Write-Host "Offline kit for release $($manifest.version) is ready in $kit"
}

try {
    if ($env:MANET_MAKE_KIT) {
        New-OfflineKit $env:MANET_MAKE_KIT
        exit 0
    }
    if ($env:MANET_OTS_BUNDLE_B64) {
        $text = $env:MANET_OTS_BUNDLE_B64
        $text += '=' * ((4 - $text.Length % 4) % 4)
        $env:MANET_OTS_BUNDLE = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($text))
    }
    $launcherDir = Split-Path -Parent $env:MANET_LAUNCHER
    $kit = $null
    foreach ($folder in @($launcherDir, (Split-Path -Parent $launcherDir))) {
        if ($folder -and (Test-Path -LiteralPath (Join-Path $folder $kitMarker))) { $kit = $folder; break }
    }
    $admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
    if (-not $admin) {
        if ($env:MANET_ELEVATED -eq '1') { throw 'Administrator access is required to write a card.' }
        $arguments = @('--elevated')
        if ($env:MANET_CONSOLE -eq '1') { $arguments += '--console' }
        if ($env:MANET_DEVELOPMENT -eq '1') { $arguments += '--development' }
        if ($env:MANET_LOCAL_SCRIPTS -eq '1') { $arguments += '--local-scripts' }
        if ($env:MANET_OFFLINE -eq '1') { $arguments += '--offline' }
        if ($env:MANET_OTS_BUNDLE) {
            # Encode the path so spaces and cmd metacharacters survive UAC
            # relaunch. cmd also splits arguments at the padding's "=".
            $bundle = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($env:MANET_OTS_BUNDLE)).TrimEnd('=')
            $arguments += @('--ots-bundle-b64', $bundle)
        }
        $process = Start-Process -FilePath $env:MANET_LAUNCHER -ArgumentList $arguments -Verb RunAs -Wait -PassThru
        exit $process.ExitCode
    }
    $work = $launcherDir
    if (-not (Test-Path (Join-Path $work 'windows.ps1')) -and (Split-Path -Leaf $work) -ne 'MANET Flasher') {
        $work = Join-Path $work 'MANET Flasher'
        New-Item -ItemType Directory -Path $work -Force | Out-Null
        Copy-Item -LiteralPath $env:MANET_LAUNCHER -Destination (Join-Path $work 'Flash a Radio.cmd') -Force
    }
    $stage = Join-Path $work ('.release-' + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory -Path $stage | Out-Null
    $env:MANET_KIT_DIR = ''
    $env:MANET_OS_IMAGE = ''
    if ($kit) {
        # Everything comes from the kit. Nothing here uses the network.
        if ($env:MANET_DEVELOPMENT -eq '1' -or $env:MANET_LOCAL_SCRIPTS -eq '1') {
            throw 'An offline kit is fixed to one release; make a new kit to change it.'
        }
        $manifestFile = Join-Path $kit 'manet-release.json'
        $manifest = Test-Manifest (Get-Content -LiteralPath $manifestFile -Raw | ConvertFrom-Json) $null
        $offline = Get-OfflineAssets $manifest
        Write-Host "Using the offline kit for release $($manifest.version) in $kit"
        $scripts = Expand-Flasher (Join-Path $kit 'manet-flasher.zip') $manifest.assets.'manet-flasher.zip' (Join-Path $stage 'scripts')
        Write-Host 'Checking the Raspberry Pi OS image in the kit...'
        $image = Join-Path $kit $offline.ImageName
        if (-not (Test-FileDigest $image $offline.Image.size $offline.Image.sha256)) {
            throw "$($offline.ImageName) in the kit is missing or damaged. Make the kit again."
        }
        $env:MANET_OFFLINE = '1'
        $env:MANET_KIT_DIR = $kit
        $env:MANET_OS_IMAGE = $image
    } else {
        $manifest = Get-ReleaseManifest
        $manifestFile = Join-Path $stage 'manet-release.json'
        Save-Manifest $manifest $manifestFile
        if ($env:MANET_LOCAL_SCRIPTS -eq '1') {
            $scripts = $launcherDir
            if (-not (Test-Path (Join-Path $scripts 'windows.ps1'))) { throw '--local-scripts requires a source checkout.' }
        } else {
            $bundle = Join-Path $stage 'manet-flasher.zip'
            Invoke-WebRequest -UseBasicParsing -Headers $headers -TimeoutSec 120 -Uri "$base/download/$($manifest.tag)/manet-flasher.zip" -OutFile $bundle
            $scripts = Expand-Flasher $bundle $manifest.assets.'manet-flasher.zip' (Join-Path $stage 'scripts')
        }
    }
    $env:MANET_RELEASE_FILE = $manifestFile
    $env:MANET_FLASHER_WORK = $work
    $entry = if ($env:MANET_CONSOLE -eq '1') { 'windows.ps1' } else { 'manet-flasher.ps1' }
    & powershell.exe -NoProfile -ExecutionPolicy Bypass -STA -File (Join-Path $scripts $entry)
    $result = $LASTEXITCODE
} catch {
    Write-Host ('Unable to start MANET flasher: ' + $_.Exception.Message) -ForegroundColor Red
    $result = 1
} finally {
    if ($stage -and (Test-Path -LiteralPath $stage)) { Remove-Item -LiteralPath $stage -Recurse -Force }
}
exit $result

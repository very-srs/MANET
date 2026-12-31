#Requires -RunAsAdministrator
<#
.SYNOPSIS
    A script to image new mesh radio nodes on Windows
.DESCRIPTION
    Equivalent to flash-a-radio.sh - flashes Raspberry Pi and Radxa Rock 3A devices
    with mesh network configurations. Rock 3A images are customised by mounting
    the Armbian ext4 root partition via Ext2Fsd. Raspberry Pi images are written
    with rpi-imager.
.NOTES
    Must be run as Administrator.
    Rock 3A support requires Ext2Fsd (https://sourceforge.net/projects/ext2fsd/).

    rpi-imager and rpiboot are located at run time rather than assumed to be on
    C:. If they are not found on any fixed drive, the user is asked with a
    file-picker window and the answer is remembered in
    .mesh-configs\tool-paths.json. See Find-ProgramPath.

    -NoRun loads the functions without running anything, so another script can
    dot-source this file and drive the flash itself. manet-flasher.ps1, the
    window front end, does exactly that: it is a front end over these
    functions, not a second flasher, so there is only ever one copy of the
    token substitution and the flashing logic to keep in step with flash-a-radio.sh.
#>

param(
    # Load the functions and stop. For `. .\windows.ps1 -NoRun` from a host
    # script; without it the console flow runs as it always has.
    [switch]$NoRun,
    [switch]$Development,
    [switch]$Offline
)

# Direct console invocations use the same released scripts as the GUI launcher.
if (-not $NoRun -and -not $env:MANET_RELEASE_FILE) {
    $launchArgs = @('--console')
    if ($Development) { $launchArgs += '--development' }
    if ($Offline) { $launchArgs += '--offline' }
    & (Join-Path $PSScriptRoot 'Flash a Radio.cmd') @launchArgs
    exit $LASTEXITCODE
}

# --- Configuration ---
$ScriptDir          = if ($PSScriptRoot) { $PSScriptRoot } else { Split-Path -Parent $MyInvocation.MyCommand.Path }
$TEMPLATE_FILE      = Join-Path $ScriptDir "firstrun.sh.template"
$ROCK3A_TEMPLATE    = Join-Path $ScriptDir "rock3a-provision.sh.template"
$WorkDir            = if ($env:MANET_FLASHER_WORK) { $env:MANET_FLASHER_WORK } else { $ScriptDir }
$CONFIG_DIR         = Join-Path $WorkDir ".mesh-configs"
$profileHome = [Environment]::GetFolderPath('LocalApplicationData')
if (-not $profileHome) { $profileHome = Join-Path $HOME '.config' }
$MESH_PROFILE_DIR = if ($env:MANET_MESH_PROFILE_DIR) { $env:MANET_MESH_PROFILE_DIR } else { Join-Path $profileHome 'MANET/meshes' }
$Script:MESH_PROFILE = $null
$Script:MESH_CA_PASSWORD = $null
$Script:OTS_HOST = ''
$Script:OTS_BUNDLE_HASH = ''
. (Join-Path $ScriptDir 'mesh-pki.ps1')


# Operator-supplied setup scripts. Anything dropped in here is baked into the
# generated firstrun.sh and runs once on the node after radio-setup finishes.
# See additional-scripts\README.md.
$ADDITIONAL_SCRIPTS_DIR = Join-Path $WorkDir "additional-scripts"
# Warn above the first, refuse above the second. Neither is a limit imposed by
# rpi-imager or by FAT32 - the boot partition has ~512 MB and bash parses a
# multi-MB script without complaint. They exist because the whole generated
# file is held in memory as one .NET string here, and because a payload that
# large almost always wants to be fetched by the script at run time instead:
# the node has proven internet before these ever run.
# The line both templates carry, which the block replaces. An anchor rather
# than a plain append because neither template runs off the end: firstrun.sh
# has trailing completion echoes and rock3a-provision.sh ends with `reboot`, so
# anything tacked on after the last line would never execute.
$ADDITIONAL_SCRIPTS_ANCHOR     = '# >>> MANET_ADDITIONAL_SCRIPTS <<<'
# Interpreters present on a stock provisioned node (Debian 13). A script whose
# shebang names anything else is still embedded - an earlier script may well
# install it - but the operator is told, because the alternative is a script
# that fails at first boot with a bare exit 127.
$ADDITIONAL_SCRIPTS_NODE_INTERPRETERS = @(
    'sh','bash','dash','python','python3','perl','lua','awk','mawk')
$ADDITIONAL_SCRIPTS_WARN_BYTES = 262144      # 256 KB
$ADDITIONAL_SCRIPTS_MAX_BYTES  = 2097152     # 2 MB
$Script:ADDITIONAL_SCRIPTS     = @()         # filled by Test-AdditionalScripts

$ARMBIAN_IMAGE_URL      = "https://fi.mirror.armbian.de/dl/rock-3a/archive/Armbian_26.2.1_Rock-3a_trixie_vendor_6.1.115_minimal.img.xz"
$ARMBIAN_IMAGE_FILENAME = "Armbian_26.2.1_Rock-3a_trixie_vendor_6.1.115_minimal.img"
$Script:ARMBIAN_IMAGE   = ""   # Set by Get-ArmbianImage

$OS_IMAGE_URL  = "https://downloads.raspberrypi.com/raspios_lite_arm64/images/raspios_lite_arm64-2025-10-02/2025-10-01-raspios-trixie-arm64-lite.img.xz"
# An offline kit carries the same image file, verified by the launcher.
if ($env:MANET_OS_IMAGE) {
    if ((Split-Path -Leaf $env:MANET_OS_IMAGE) -ne ($OS_IMAGE_URL -split '/')[-1]) {
        throw 'The offline kit holds a different Raspberry Pi OS image than this flasher writes.'
    }
    $OS_IMAGE_URL = $env:MANET_OS_IMAGE
}

$DEVICE_WAIT   = 8   # seconds to wait for the CM4 eMMC to enumerate after rpiboot

# With --offline, or when run from an offline kit, every card carries the
# pinned install package and the release's offline bundle (Debian packages,
# yq, and MediaMTX), so the radio sets itself up without internet. A connected
# run keeps one verified copy of each here. A kit run takes both from the kit.
# See Get-OfflineFiles. Without the option nothing touches them and first boot
# downloads as before.
$OFFLINE_FILE_DIR = Join-Path $WorkDir "packages"
# Programs an offline kit carries for this computer (Raspberry Pi Imager and
# rpiboot), pinned by name and SHA-256. See Get-KitToolPath.
$FLASHER_TOOLS_FILE = Join-Path $ScriptDir "flasher-tools.json"

# Where a program location the user pointed us at gets remembered, so nobody is
# asked twice. Not a *.conf, so the saved-config picker does not list it.
$TOOL_PATH_CACHE = Join-Path $CONFIG_DIR "tool-paths.json"

# --- Global State ---
$Script:HARDWARE_MODEL    = ""
$Script:TARGET_DEVICE     = ""
$Script:EUD_CONNECTION    = ""
$Script:LAN_AP_SSID       = ""
$Script:LAN_AP_KEY        = ""
$Script:MAX_EUDS_PER_NODE = 0
$Script:INSTALL_MEDIAMTX  = ""
$Script:INSTALL_MUMBLE    = ""
$Script:VOICE_ENABLED     = "n"
$Script:MESH_SSID         = ""
$Script:MESH_SAE_KEY      = ""
$Script:LAN_CIDR_BLOCK    = ""
$Script:AUTO_CHANNEL      = ""
$Script:RADIO_USER        = "radio"
$Script:RADIO_PW          = ""
$Script:ADMIN_PW          = ""
$Script:AUTO_UPDATE       = ""
$Script:REGULATORY_DOMAIN = ""
$Script:HALOW_REGULATORY_DOMAIN = ""
$Script:RPI_IMAGER_PATH   = $null
$Script:RPIBOOT_PATH      = $null
# Set by New-Rock3aCustomImage. "!" means no hash tool was reachable and the
# radio account was left locked, which the completion message has to say.
$Script:R3A_RADIO_HASH    = ""
# From --offline or an offline kit. The window front end also sets it from a
# checkbox.
$Script:OFFLINE           = $env:MANET_OFFLINE -eq '1'
# Set by Get-OfflineFiles: verified local copies of the files each card gets,
# each with the SHA-256 the release manifest gives for it.
$Script:OFFLINE_FILES     = @()


# Helper Functions

function Generate-Password {
    param([int]$length = 10)
    $chars = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    $bytes = New-Object byte[] $length
    [Security.Cryptography.RNGCryptoServiceProvider]::Create().GetBytes($bytes)
    $password = ""
    foreach ($byte in $bytes) { $password += $chars[$byte % $chars.Length] }
    return $password
}

# A function rather than an inline list so the window front end can fill a
# drop-down from the same set the validator accepts.
function Get-ValidRegulatoryDomains {
    return @(
        "US","CA","GB","DE","FR","IT","ES","NL","BE","AT","CH","SE","NO","DK","FI",
        "PL","CZ","HU","GR","PT","IE","RO","BG","HR","SI","SK","LT","LV","EE","CY",
        "MT","LU","AU","NZ","JP","KR","TW","SG","MY","TH","PH","ID","VN","IN","CN",
        "BR","AR","MX","CL","CO","PE","ZA","IL","AE","SA","RU","UA","TR","EG","MA"
    )
}

function Test-RegulatoryDomain {
    param([string]$domain)
    $domain = $domain.ToUpper()
    if ((Get-ValidRegulatoryDomains) -contains $domain) { return $domain }
    return $null
}

function Test-EuHalowRegion {
    param([string]$domain)
    $euHalowDomains = @(
        "AT","BE","BG","HR","CY","CZ","DK","EE","FI","FR","DE","GR","HU","IE",
        "IT","LV","LT","LU","MT","NL","PL","PT","RO","SK","SI","ES","SE",
        "GB","CH","NO"
    )
    return $euHalowDomains -contains $domain.ToUpper()
}

function Get-HalowRegulatoryDomain {
    param([string]$wifiDomain)
    $wifiDomain = $wifiDomain.ToUpper()
    if (Test-EuHalowRegion -domain $wifiDomain) { return "EU" }
    return $wifiDomain
}

function Calculate-Capacity {
    param([string]$cidr, [int]$maxEuds)

    if ($cidr -notmatch '^(\d+\.\d+\.\d+\.\d+)/(\d+)$') { return $null }
    $ip     = $Matches[1]
    $prefix = [int]$Matches[2]

    $hostBits   = 32 - $prefix
    $totalHosts = [math]::Pow(2, $hostBits) - 2   # subtract network and broadcast
    $reserved   = 5

    $available = $totalHosts - $reserved
    if ($maxEuds -gt 0) {
        $maxNodes = [math]::Floor($available / (1 + $maxEuds))
        $eudPool  = $maxNodes * $maxEuds
    } else {
        $maxNodes = $available
        $eudPool  = 0
    }

    return @{
        Total    = [int]$totalHosts
        Services = $reserved
        EudPool  = [int]$eudPool
        MaxNodes = [int]$maxNodes
    }
}

# Generates a Linux SHA-512 crypt hash for use in /etc/shadow.
# Tries openssl (Git for Windows) then WSL.
# Returns $null if no suitable tool is found.
function Get-LinuxPasswordHash {
    param([string]$password)

    # Try openssl in PATH (present when Git for Windows is installed)
    $openssl = Get-Command openssl -ErrorAction SilentlyContinue
    if ($openssl) {
        $hash = & openssl passwd -6 $password 2>$null
        if ($LASTEXITCODE -eq 0 -and $hash -and $hash.StartsWith('$6$')) {
            return $hash
        }
    }

    # Try WSL
    $wsl = Get-Command wsl -ErrorAction SilentlyContinue
    if ($wsl) {
        $hash = & wsl openssl passwd -6 $password 2>$null
        if ($LASTEXITCODE -eq 0 -and $hash -and $hash.StartsWith('$6$')) {
            return $hash
        }
    }

    return $null
}

function Expand-XzFile {
    param([string]$CompressedPath, [string]$OutputPath)

    # Try 7-Zip
    $sevenZipPaths = @(
        "C:\Program Files\7-Zip\7z.exe",
        "C:\Program Files (x86)\7-Zip\7z.exe",
        (Get-Command 7z -ErrorAction SilentlyContinue).Source
    )
    foreach ($p in $sevenZipPaths) {
        if ($p -and (Test-Path $p)) {
            Write-Host "Using 7-Zip for decompression..."
            & $p e $CompressedPath "-o$(Split-Path $OutputPath)" -y | Out-Null
            if ($LASTEXITCODE -eq 0) {
                Write-Host "Decompression complete."
                return $true
            }
        }
    }

    # Try WSL xz
    $wsl = Get-Command wsl -ErrorAction SilentlyContinue
    if ($wsl) {
        Write-Host "Using WSL xz for decompression..."
        $wslInput = $CompressedPath -replace '\\', '/'
        if ($wslInput -match '^([A-Za-z]):(.*)') { $wslInput = "/mnt/$($Matches[1].ToLower())$($Matches[2])" }
        $wslOutput = $OutputPath -replace '\\', '/'
        if ($wslOutput -match '^([A-Za-z]):(.*)') { $wslOutput = "/mnt/$($Matches[1].ToLower())$($Matches[2])" }
        & wsl xz -dk $wslInput 2>$null
        if ($LASTEXITCODE -eq 0 -and (Test-Path $OutputPath)) {
            Write-Host "Decompression complete."
            return $true
        }
    }

    Write-Host "ERROR: Could not decompress .xz file." -ForegroundColor Red
    Write-Host "Please install 7-Zip (https://www.7-zip.org/) or enable WSL."
    return $false
}

# Finding installed programs (rpi-imager, rpiboot)
#
# These used to be a hardcoded list of C:\Program Files paths, which finds
# nothing on a machine set up any other way - a second hard drive, a
# non-default install folder, a portable copy. The search below walks every
# fixed drive instead, and when that still comes up empty it ASKS, with a
# file-picker window rather than a console prompt: the people running this are
# not comfortable typing paths into a terminal. What they pick is remembered in
# .mesh-configs\tool-paths.json so they are never asked twice.

# Runs a scriptblock on an STA thread and returns its last output value.
# WinForms dialogs require STA. Windows PowerShell 5.1 already is; pwsh 7 is
# MTA, where ShowDialog() can return immediately or hang, so there the work goes
# to a dedicated STA runspace. Arguments are passed explicitly because the
# scriptblock crosses a runspace boundary and takes no closure with it.
function Invoke-OnStaThread {
    param([scriptblock]$Action, [object[]]$Arguments = @())

    if ([System.Threading.Thread]::CurrentThread.GetApartmentState() -eq 'STA') {
        return (& $Action @Arguments)
    }

    $runspace = [runspacefactory]::CreateRunspace()
    $runspace.ApartmentState = 'STA'
    $runspace.ThreadOptions  = 'ReuseThread'
    $runspace.Open()

    $shell = [powershell]::Create()
    $shell.Runspace = $runspace
    $null = $shell.AddScript($Action.ToString())
    foreach ($arg in $Arguments) { $null = $shell.AddArgument($arg) }

    try {
        $out = $shell.Invoke()

        # Invoke() does NOT rethrow. A failure inside the runspace - WinForms
        # missing, no desktop session - lands in the error stream and returns an
        # empty collection. Without this it would look like a silent "user
        # cancelled" and the caller's console fallback, which exists for exactly
        # that machine, would never run.
        if ($out.Count -eq 0 -and $shell.HadErrors -and $shell.Streams.Error.Count -gt 0) {
            throw $shell.Streams.Error[0].Exception
        }

        if ($out.Count -gt 0) { return $out[$out.Count - 1] }
        return $null
    } finally {
        $shell.Dispose()
        $runspace.Close()
        $runspace.Dispose()
    }
}

# Every place a program might reasonably be installed. Deliberately shallow -
# a handful of Test-Path calls, no recursive disk crawl.
function Get-ProgramSearchRoots {
    $roots = New-Object System.Collections.Generic.List[string]

    foreach ($known in @($env:ProgramFiles, ${env:ProgramFiles(x86)}, $env:ProgramW6432)) {
        if ($known) { $roots.Add($known) }
    }
    if ($env:LOCALAPPDATA) { $roots.Add((Join-Path $env:LOCALAPPDATA 'Programs')) }
    if ($ScriptDir)        { $roots.Add($ScriptDir) }
    if ($WorkDir)          { $roots.Add($WorkDir) }

    # Protect every fixed drive. A machine with a second hard
    # drive very often has the program under D:\Program Files, or plain D:\.
    $drives = @()
    try {
        $drives = @(Get-CimInstance -ClassName Win32_LogicalDisk -Filter "DriveType=3" -ErrorAction Stop |
                    Select-Object -ExpandProperty DeviceID)
    } catch {
        $drives = @(Get-PSDrive -PSProvider FileSystem -ErrorAction SilentlyContinue |
                    Where-Object { $_.Root -match '^[A-Za-z]:\\$' } |
                    ForEach-Object { $_.Root.Substring(0, 2) })
    }
    foreach ($drive in $drives) {
        $roots.Add("$drive\Program Files")
        $roots.Add("$drive\Program Files (x86)")
        $roots.Add("$drive\")
    }

    return @($roots | Where-Object { $_ } | Select-Object -Unique)
}

function Get-CachedToolPath {
    param([string]$Key)

    if (-not (Test-Path $TOOL_PATH_CACHE)) { return $null }
    try {
        $cache = Get-Content $TOOL_PATH_CACHE -Raw | ConvertFrom-Json
        $value = $cache.$Key
        # Revalidate: a remembered path is stale if the program was moved or
        # uninstalled, and we would rather search again than fail at flash time.
        if ($value -and (Test-Path -LiteralPath $value -PathType Leaf)) { return $value }
    } catch { }
    return $null
}

function Set-CachedToolPath {
    param([string]$Key, [string]$Path)

    try {
        $cache = @{}
        if (Test-Path $TOOL_PATH_CACHE) {
            $existing = Get-Content $TOOL_PATH_CACHE -Raw | ConvertFrom-Json
            foreach ($property in $existing.PSObject.Properties) { $cache[$property.Name] = $property.Value }
        }
        $cache[$Key] = $Path

        $cacheDir = Split-Path -Parent $TOOL_PATH_CACHE
        if (-not (Test-Path $cacheDir)) { New-Item -ItemType Directory -Path $cacheDir -Force | Out-Null }
        ($cache | ConvertTo-Json) | Set-Content -Path $TOOL_PATH_CACHE -Encoding UTF8
    } catch {
        # Never let a cache write stop a flash - it only costs one extra prompt.
        Write-Host "(Could not save the $Key location for next time: $($_.Exception.Message))" -ForegroundColor DarkGray
    }
}

# Forget a remembered location. Called when the program turns out not to run,
# so a bad answer costs one failed attempt rather than wedging every future run
# behind a JSON file the user will never find.
function Remove-CachedToolPath {
    param([string]$Key, [string]$Reason = '')

    if (-not (Test-Path $TOOL_PATH_CACHE)) { return }
    try {
        $cache    = @{}
        $existing = Get-Content $TOOL_PATH_CACHE -Raw | ConvertFrom-Json
        foreach ($property in $existing.PSObject.Properties) {
            if ($property.Name -ne $Key) { $cache[$property.Name] = $property.Value }
        }
        ($cache | ConvertTo-Json) | Set-Content -Path $TOOL_PATH_CACHE -Encoding UTF8

        Write-Host ""
        Write-Host "Forgetting the remembered location for '$Key'$(if ($Reason) { " - $Reason" })." -ForegroundColor Yellow
        Write-Host "You will be asked for it again next time you run this script."
    } catch { }
}

# The "we couldn't find it" window. Three plainly-worded buttons instead of a
# stock Yes/No/Cancel box. Returns 'browse', 'download' or 'quit'.
function Show-ProgramNotFoundWindow {
    param([string]$DisplayName, [string]$UsualLocation, [string]$DownloadUrl)

    $dialog = {
        param($DisplayName, $UsualLocation, $DownloadUrl)

        Add-Type -AssemblyName System.Windows.Forms
        Add-Type -AssemblyName System.Drawing

        $form                 = New-Object System.Windows.Forms.Form
        $form.Text            = "$DisplayName was not found"
        $form.ClientSize      = New-Object System.Drawing.Size(480, 235)
        $form.FormBorderStyle = 'FixedDialog'
        $form.StartPosition   = 'CenterScreen'
        $form.MaximizeBox     = $false
        $form.MinimizeBox     = $false
        $form.TopMost         = $true

        $lines = @(
            "This script needs $DisplayName to flash the card, but it is not",
            "installed in any of the usual places.",
            "",
            "It is normally found in:",
            "     $UsualLocation",
            "",
            "If you know it is installed somewhere else on this computer - on a",
            "second hard drive, say - choose 'Find it for me' and point to it.",
            "",
            "If it is not installed at all, choose 'Download it' to open:",
            "     $DownloadUrl"
        )

        $label          = New-Object System.Windows.Forms.Label
        $label.Location = New-Object System.Drawing.Point(16, 16)
        $label.Size     = New-Object System.Drawing.Size(450, 165)
        $label.Text     = ($lines -join "`r`n")
        $form.Controls.Add($label)

        $browse              = New-Object System.Windows.Forms.Button
        $browse.Text         = 'Find it for me...'
        $browse.Location     = New-Object System.Drawing.Point(16, 190)
        $browse.Size         = New-Object System.Drawing.Size(140, 30)
        $browse.DialogResult = [System.Windows.Forms.DialogResult]::OK

        $download              = New-Object System.Windows.Forms.Button
        $download.Text         = 'Download it'
        $download.Location     = New-Object System.Drawing.Point(170, 190)
        $download.Size         = New-Object System.Drawing.Size(140, 30)
        $download.DialogResult = [System.Windows.Forms.DialogResult]::Retry

        $quit              = New-Object System.Windows.Forms.Button
        $quit.Text         = 'Quit'
        $quit.Location     = New-Object System.Drawing.Point(345, 190)
        $quit.Size         = New-Object System.Drawing.Size(120, 30)
        $quit.DialogResult = [System.Windows.Forms.DialogResult]::Cancel

        $form.Controls.AddRange(@($browse, $download, $quit))
        $form.AcceptButton = $browse
        $form.CancelButton = $quit

        switch ($form.ShowDialog()) {
            ([System.Windows.Forms.DialogResult]::OK)    { 'browse' }
            ([System.Windows.Forms.DialogResult]::Retry) { 'download' }
            default                                     { 'quit' }
        }
    }

    try {
        return (Invoke-OnStaThread -Action $dialog -Arguments @($DisplayName, $UsualLocation, $DownloadUrl))
    } catch {
        # No GUI available (Server Core, a stripped PowerShell). Fall back to
        # the console rather than dying.
        Write-Host ""
        Write-Host "$DisplayName was not found. It normally lives in $UsualLocation" -ForegroundColor Yellow
        Write-Host "  1. Let me type where it is"
        Write-Host "  2. Open the download page"
        Write-Host "  3. Quit"
        switch (Read-Host "Choose 1-3") {
            "1"     { return 'browse' }
            "2"     { return 'download' }
            default { return 'quit' }
        }
    }
}

function Show-ProgramFilePicker {
    param([string]$DisplayName, [string]$Filter, [string]$InitialDirectory)

    $dialog = {
        param($DisplayName, $Filter, $InitialDirectory)

        Add-Type -AssemblyName System.Windows.Forms

        $picker                 = New-Object System.Windows.Forms.OpenFileDialog
        $picker.Title           = "Show me where $DisplayName is installed"
        $picker.Filter          = $Filter
        $picker.CheckFileExists = $true
        $picker.Multiselect     = $false
        if ($InitialDirectory -and (Test-Path $InitialDirectory)) {
            $picker.InitialDirectory = $InitialDirectory
        }

        # An elevated console can leave the dialog behind other windows, which
        # looks to the user like nothing happened. Owning it to a topmost form
        # keeps it in front.
        $owner         = New-Object System.Windows.Forms.Form
        $owner.TopMost = $true

        if ($picker.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) {
            $picker.FileName
        } else {
            ''
        }
    }

    try {
        $picked = Invoke-OnStaThread -Action $dialog -Arguments @($DisplayName, $Filter, $InitialDirectory)
        if ($picked) { return [string]$picked }
        return $null
    } catch {
        Write-Host "Could not open a file browser window: $($_.Exception.Message)" -ForegroundColor Yellow
        $typed = Read-Host "Enter the full path to $DisplayName (or press Enter to give up)"
        if ($typed) { return $typed.Trim().Trim('"') }
        return $null
    }
}

# Picked a file that is not named anything like the program we asked for -
# check rather than failing confusingly later.
function Confirm-UnexpectedProgram {
    param([string]$DisplayName, [string]$FileName)

    $dialog = {
        param($DisplayName, $FileName)

        Add-Type -AssemblyName System.Windows.Forms
        $owner         = New-Object System.Windows.Forms.Form
        $owner.TopMost = $true

        [System.Windows.Forms.MessageBox]::Show($owner,
            "You picked '$FileName', which does not look like $DisplayName.`r`n`r`nUse it anyway?",
            "Is this the right program?",
            [System.Windows.Forms.MessageBoxButtons]::YesNo,
            [System.Windows.Forms.MessageBoxIcon]::Warning) -eq [System.Windows.Forms.DialogResult]::Yes
    }

    try {
        return [bool](Invoke-OnStaThread -Action $dialog -Arguments @($DisplayName, $FileName))
    } catch {
        $reply = Read-Host "'$FileName' does not look like $DisplayName. Use it anyway? (y/N)"
        return ($reply -match '^[Yy]')
    }
}

# Try the expected locations, then ask. Returns the full path, or $null if the
# user gave up or chose to go and install it.
function Find-ProgramPath {
    param(
        [string]  $Key,
        [string]  $DisplayName,
        [string[]]$CommandNames  = @(),
        [string[]]$RelativePaths = @(),
        [string]  $NamePattern   = '*',
        [string]  $Filter        = 'Programs (*.exe;*.cmd;*.bat)|*.exe;*.cmd;*.bat|All files (*.*)|*.*',
        [string]  $DownloadUrl   = '',
        [string]  $UsualLocation = '',
        # A program the offline kit carries an installer for.
        [string]  $KitTool       = ''
    )

    # 1. Where the user pointed us last time.
    $cached = Get-CachedToolPath -Key $Key
    if ($cached) {
        Write-Host "Found $DisplayName (remembered): $cached"
        return $cached
    }

    # 2. On PATH.
    foreach ($name in $CommandNames) {
        $onPath = (Get-Command $name -ErrorAction SilentlyContinue | Select-Object -First 1).Source
        if ($onPath -and (Test-Path -LiteralPath $onPath -PathType Leaf)) {
            Write-Host "Found $DisplayName on PATH: $onPath"
            return $onPath
        }
    }

    # 3. Under every plausible install root, on every fixed drive.
    Write-Host "Looking for $DisplayName..."
    foreach ($root in (Get-ProgramSearchRoots)) {
        foreach ($relative in $RelativePaths) {
            $candidate = Join-Path $root $relative
            if (Test-Path -LiteralPath $candidate -PathType Leaf) {
                Write-Host "Found ${DisplayName}: $candidate"
                return $candidate
            }
        }
    }

    # 4. The offline kit's installer, when this is a kit run. A computer without
    # internet has nowhere else to get it from.
    if ($KitTool -and (Install-KitTool -Tool $KitTool -DisplayName $DisplayName)) {
        $again = @{} + $PSBoundParameters
        $again.Remove('KitTool')
        return (Find-ProgramPath @again)
    }

    # 5. Ask.
    while ($true) {
        $answer = Show-ProgramNotFoundWindow -DisplayName $DisplayName `
                                             -UsualLocation $UsualLocation `
                                             -DownloadUrl   $DownloadUrl

        if ($answer -eq 'download') {
            if ($DownloadUrl) {
                Write-Host "Opening $DownloadUrl in your browser..."
                try { Start-Process $DownloadUrl } catch {
                    Write-Host "Could not open a browser. Go to: $DownloadUrl" -ForegroundColor Yellow
                }
            }
            Write-Host "Install $DisplayName, then run this script again." -ForegroundColor Yellow
            return $null
        }
        if ($answer -ne 'browse') { return $null }

        $picked = Show-ProgramFilePicker -DisplayName $DisplayName -Filter $Filter -InitialDirectory $env:ProgramFiles
        if (-not $picked) { return $null }

        if (-not (Test-Path -LiteralPath $picked -PathType Leaf)) {
            Write-Host "That file does not exist: $picked" -ForegroundColor Red
            continue
        }

        $leaf     = Split-Path -Leaf $picked
        $nameOkay = ($NamePattern -eq '*' -or $leaf -like $NamePattern)

        if (-not $nameOkay) {
            if (-not (Confirm-UnexpectedProgram -DisplayName $DisplayName -FileName $leaf)) { continue }
        }

        # Only remember a pick that looks like the right program. An override is
        # honoured for this run but deliberately NOT persisted: if someone picks
        # notepad.exe and clicks through the warning, that must not become the
        # remembered answer on every future run.
        if ($nameOkay) {
            Set-CachedToolPath -Key $Key -Path $picked
        } else {
            Write-Host "Using '$leaf' for this run only - it will not be remembered." -ForegroundColor Yellow
        }

        Write-Host "Using $DisplayName at: $picked" -ForegroundColor Green
        return $picked
    }
}

# CM4 only: put the module into USB-boot mode so its eMMC appears as a disk.
# flash-a-radio.sh runs rpiboot itself; this does the same rather than sending the user
# off to run a second program by hand.
function Invoke-RpiBoot {
    Write-Host ""
    Write-Host "--- Compute Module 4: USB boot ---"

    $Script:RPIBOOT_PATH = Find-ProgramPath `
        -Key           'rpiboot' `
        -DisplayName   'rpiboot' `
        -CommandNames  @('rpiboot.exe', 'rpiboot') `
        -RelativePaths @(
            'Raspberry Pi\rpiboot.exe',
            'Raspberry Pi\usbboot\rpiboot.exe',
            'Raspberry Pi Ltd\rpiboot\rpiboot.exe',
            'usbboot\rpiboot.exe',
            'rpiboot\rpiboot.exe',
            'rpiboot.exe'
        ) `
        -NamePattern   'rpiboot*' `
        -Filter        'rpiboot (rpiboot.exe)|rpiboot.exe|Programs (*.exe)|*.exe|All files (*.*)|*.*' `
        -DownloadUrl   'https://github.com/raspberrypi/usbboot/releases' `
        -UsualLocation 'C:\Program Files (x86)\Raspberry Pi\rpiboot.exe' `
        -KitTool       'rpiboot'

    if (-not $Script:RPIBOOT_PATH) {
        # Not found and not supplied - fall back to the old manual flow rather
        # than dead-ending, since the eMMC may already be mounted.
        Write-Host ""
        Write-Host "Carrying on without rpiboot." -ForegroundColor Yellow
        Write-Host "Run rpiboot yourself now, if the CM4 eMMC is not already showing as a drive."
        Read-Host "Press Enter when the CM4 eMMC is mounted and ready"
        return
    }

    Write-Host ""
    Write-Host "Connect the CM4 to this computer in USB-boot mode:"
    Write-Host "  1. Fit the boot jumper (nRPIBOOT to GND) on the carrier board"
    Write-Host "  2. Plug the USB cable into the carrier's USB slave port"
    Write-Host "  3. Power the board on"
    Read-Host "Press Enter to run rpiboot"

    $disksBefore = @(Get-Disk | Select-Object -ExpandProperty Number)

    Write-Host "Running rpiboot..."
    try {
        & $Script:RPIBOOT_PATH
        if ($LASTEXITCODE -and $LASTEXITCODE -ne 0) {
            # Ambiguous on its own - rpiboot also exits non-zero when no module
            # is connected - so this warns but keeps the remembered path.
            Write-Host "WARNING: rpiboot exited with code $LASTEXITCODE." -ForegroundColor Yellow
        }
    } catch {
        Write-Host "ERROR: could not run $($Script:RPIBOOT_PATH)" -ForegroundColor Red
        Write-Host "       $($_.Exception.Message)" -ForegroundColor Red
        Remove-CachedToolPath -Key 'rpiboot' -Reason "it could not be run"
    }

    Write-Host "Waiting $DEVICE_WAIT seconds for the eMMC to appear..."
    Start-Sleep -Seconds $DEVICE_WAIT

    $disksAfter = @(Get-Disk | Select-Object -ExpandProperty Number)
    $newDisks   = @($disksAfter | Where-Object { $disksBefore -notcontains $_ })

    if ($newDisks.Count -gt 0) {
        foreach ($number in $newDisks) {
            $disk = Get-Disk -Number $number
            Write-Host ("Detected CM4 eMMC: Disk {0} - {1} ({2}GB)" -f `
                $disk.Number, $disk.FriendlyName, [math]::Round($disk.Size / 1GB, 2)) -ForegroundColor Green
        }
    } else {
        Write-Host "No new disk appeared." -ForegroundColor Yellow
        Write-Host "If the eMMC was already mounted from an earlier run, carry on and pick it below."
        Write-Host "Otherwise check the boot jumper and the USB cable, and start again."
        Read-Host "Press Enter to continue"
    }
}

# Armbian Image Acquisition (Rock 3A)

function Test-ArmbianChecksum {
    param([string]$ImagePath, [string]$ChecksumFile)

    if (-not (Test-Path $ChecksumFile)) {
        return $true
    }

    Write-Host "Verifying image checksum..."
    $expected = (Get-Content $ChecksumFile -Raw).Trim() -replace '\s.*', ''
    $actual   = (Get-FileHash -Algorithm SHA256 -Path $ImagePath).Hash.ToLower()

    if ($expected.ToLower() -eq $actual) {
        Write-Host "Checksum OK."
        return $true
    } else {
        Write-Host "ERROR: Checksum mismatch!" -ForegroundColor Red
        Write-Host "  Expected: $expected"
        Write-Host "  Actual:   $actual"
        return $false
    }
}

function Save-ArmbianChecksum {
    param([string]$ImagePath, [string]$ChecksumFile)

    Write-Host "Saving checksum to $ChecksumFile..."
    $hash = (Get-FileHash -Algorithm SHA256 -Path $ImagePath).Hash.ToLower()
    [System.IO.File]::WriteAllText($ChecksumFile, "$hash`n")
}

function Get-ArmbianImage {
    Write-Host ""
    Write-Host "--- Armbian Image Setup for Rock 3A ---"

    $localImage      = Join-Path $WorkDir $ARMBIAN_IMAGE_FILENAME
    $localCompressed = Join-Path $WorkDir "${ARMBIAN_IMAGE_FILENAME}.xz"
    $checksumFile    = Join-Path $WorkDir "${ARMBIAN_IMAGE_FILENAME}.sha256"

    if (Test-Path $localImage) {
        Write-Host "Found local Armbian image: $localImage"
        if (Test-ArmbianChecksum -ImagePath $localImage -ChecksumFile $checksumFile) {
            $Script:ARMBIAN_IMAGE = $localImage
            return $true
        } else {
            Write-Host "Local image failed checksum - re-downloading."
            Remove-Item $localImage -Force
        }
    }

    if (Test-Path $localCompressed) {
        Write-Host "Found compressed Armbian image: $localCompressed"
        Write-Host "Decompressing (this may take a moment)..."
        $result = Expand-XzFile -CompressedPath $localCompressed -OutputPath $localImage
        if ($result) {
            if (Test-ArmbianChecksum -ImagePath $localImage -ChecksumFile $checksumFile) {
                $Script:ARMBIAN_IMAGE = $localImage
                return $true
            } else {
                Write-Host "Decompressed image failed checksum - re-downloading."
                Remove-Item $localImage -Force -ErrorAction SilentlyContinue
                Remove-Item $localCompressed -Force -ErrorAction SilentlyContinue
            }
        } else {
            return $false
        }
    }

    Write-Host "Armbian image not found locally."
    Write-Host ""
    Write-Host "Options:"
    Write-Host "  1. Download from Armbian mirror (recommended)"
    Write-Host "     URL: $ARMBIAN_IMAGE_URL"
    Write-Host "  2. Provide path to an existing Armbian Trixie image for Rock 3A"
    Write-Host ""

    while ($true) {
        $choice = Read-Host "Select option (1 or 2)"
        switch ($choice) {
            "1" {
                $ok = Download-ArmbianImage
                if ($ok) { Save-ArmbianChecksum -ImagePath $Script:ARMBIAN_IMAGE -ChecksumFile $checksumFile }
                return $ok
            }
            "2" {
                $ok = Select-CustomArmbianImage
                if ($ok) { Save-ArmbianChecksum -ImagePath $Script:ARMBIAN_IMAGE -ChecksumFile $checksumFile }
                return $ok
            }
            default { Write-Host "Invalid selection. Please enter 1 or 2." }
        }
    }
}

function Download-ArmbianImage {
    $compressedFile  = Join-Path $WorkDir "${ARMBIAN_IMAGE_FILENAME}.xz"
    $outputFile      = Join-Path $WorkDir $ARMBIAN_IMAGE_FILENAME

    Write-Host ""
    Write-Host "Downloading Armbian image..."
    Write-Host "Source: $ARMBIAN_IMAGE_URL"
    Write-Host ""

    try {
        $ProgressPreference = 'SilentlyContinue'
        Invoke-WebRequest -Uri $ARMBIAN_IMAGE_URL -OutFile $compressedFile -UseBasicParsing
        $ProgressPreference = 'Continue'
    } catch {
        Write-Host "ERROR: Download failed: $_" -ForegroundColor Red
        return $false
    }

    Write-Host "Download complete. Decompressing..."
    $result = Expand-XzFile -CompressedPath $compressedFile -OutputPath $outputFile
    if ($result) { $Script:ARMBIAN_IMAGE = $outputFile; Write-Host "Image ready: $outputFile"; return $true }
    return $false
}

function Select-CustomArmbianImage {
    Write-Host ""
    Write-Host "Please ensure you are selecting an Armbian image for the Radxa Rock 3A."
    Write-Host "The expected environment is: minimal/IoT Armbian Trixie (Debian 13)"
    Write-Host "The image should be an uncompressed .img file (.img.xz will be decompressed)."
    Write-Host ""

    while ($true) {
        $customPath = Read-Host "Enter path to Armbian image"
        if ([string]::IsNullOrWhiteSpace($customPath)) { Write-Host "No path entered."; continue }
        $customPath = [Environment]::ExpandEnvironmentVariables($customPath)

        if ($customPath.EndsWith(".xz") -and (Test-Path $customPath)) {
            Write-Host "Compressed image detected. Decompressing..."
            $decompressedPath = $customPath -replace '\.xz$', ''
            $result = Expand-XzFile -CompressedPath $customPath -OutputPath $decompressedPath
            if ($result) { $Script:ARMBIAN_IMAGE = $decompressedPath; return $true }
            return $false
        } elseif ($customPath.EndsWith(".img") -and (Test-Path $customPath)) {
            $Script:ARMBIAN_IMAGE = $customPath
            Write-Host "Using image: $($Script:ARMBIAN_IMAGE)"
            return $true
        } elseif (Test-Path $customPath) {
            Write-Host "WARNING: File does not have .img or .img.xz extension." -ForegroundColor Yellow
            $use = Read-Host "Use this file anyway? (y/N)"
            if ($use -match "^[Yy]") { $Script:ARMBIAN_IMAGE = $customPath; return $true }
        } else {
            Write-Host "ERROR: File not found: $customPath" -ForegroundColor Red
        }
    }
}

# Hardware and Device Selection

function Test-Ext4Driver {
    $svc = Get-Service -Name "Ext2Srv" -ErrorAction SilentlyContinue
    if ($svc -and $svc.Status -eq "Running") { return $true }

    if ($svc) {
        try {
            Start-Service "Ext2Srv" -ErrorAction Stop
            Start-Sleep -Seconds 2
            $svc = Get-Service -Name "Ext2Srv" -ErrorAction SilentlyContinue
            return ($svc -and $svc.Status -eq "Running")
        } catch { }
    }
    return $false
}

# Every disk that could plausibly be the card, as objects rather than printed
# lines, so the console selector and the window front end describe a disk the
# same way. Bus type and volume labels are gathered because "Disk 2 -
# 29.7GB" is not enough for someone who does not already know what their
# disks are called, and this list is about to be erased.
function Get-CandidateDisks {
    # Windows caches what it knows about disks, and a card that has just been
    # plugged in is exactly the case where that is stale.
    try { Update-HostStorageCache -ErrorAction SilentlyContinue } catch { }

    $bootDisk = (Get-Disk | Where-Object { $_.IsBoot -eq $true } | Select-Object -First 1).Number

    # Not filtered to Online. A CM4 eMMC that rpiboot has just exposed, and any
    # card with no partition table Windows recognises, can arrive Offline; the
    # old filter hid it and the operator was told no card was found. It is
    # listed with its status instead, and picking one still takes a deliberate
    # confirmation naming the disk.
    $disks = @(Get-Disk | Where-Object {
        $_.Number -ne $bootDisk -and
        $_.Size -gt 0
    })

    foreach ($disk in $disks) {
        # Drive letters and labels, when Windows has mounted anything. A card
        # that has been flashed before shows up as "bootfs", which is the
        # clearest possible confirmation that the right disk is selected.
        $labels = @()
        try {
            $labels = @(Get-Partition -DiskNumber $disk.Number -ErrorAction Stop |
                        Where-Object { $_.DriveLetter -and $_.DriveLetter -ne "`0" } |
                        ForEach-Object {
                            $vol = Get-Volume -DriveLetter $_.DriveLetter -ErrorAction SilentlyContinue
                            if ($vol -and $vol.FileSystemLabel) {
                                "$($_.DriveLetter): $($vol.FileSystemLabel)"
                            } else {
                                "$($_.DriveLetter):"
                            }
                        })
        } catch { }

        $bus    = if ($disk.BusType) { [string]$disk.BusType } else { "Unknown" }
        $status = if ($disk.OperationalStatus) { [string]$disk.OperationalStatus } else { "Unknown" }
        if ($status -ne 'Online') { $labels += "$($status.ToLower())" }

        # Removable media is what we expect: an SD card, a USB reader, or a
        # CM4 eMMC exposed by rpiboot (which enumerates as USB). Anything else
        # is very likely a real hard drive that the operator wants to keep.
        $removable = ($bus -in @('USB', 'SD', 'MMC'))

        [pscustomobject]@{
            Number       = $disk.Number
            FriendlyName = $disk.FriendlyName
            SizeGB       = [math]::Round($disk.Size / 1GB, 2)
            BusType      = $bus
            Status       = $status
            IsRemovable  = $removable
            IsSystem     = [bool]$disk.IsSystem
            Volumes      = $labels
            Description  = ("Disk {0}: {1} - {2}GB [{3}]{4}" -f `
                                $disk.Number, $disk.FriendlyName,
                                [math]::Round($disk.Size / 1GB, 2), $bus,
                                $(if ($labels.Count) { "  (" + ($labels -join ', ') + ")" } else { "" }))
        }
    }
}

# The console target picker, used for the first card and for every "flash
# another" afterwards. Returns a disk number, or $null if the user chose to
# stop. This was written out three times with slightly different wording;
# one copy is enough.
function Select-TargetDiskConsole {
    param([string]$LastChoiceLabel = "Quit")

    $disks = @(Get-CandidateDisks)
    if ($disks.Count -eq 0) {
        Write-Host "ERROR: No suitable target devices found." -ForegroundColor Red
        Write-Host "Please ensure your SD card reader, USB drive, or CM4 eMMC is connected."
        return $null
    }

    Write-Host "Available devices:"
    $i = 1; $diskMap = @{}
    foreach ($disk in $disks) {
        $warn = if ($disk.IsRemovable) { "" } else { "   <-- NOT removable media, check this is right" }
        Write-Host "$i. $($disk.Description)$warn"
        $diskMap[$i] = $disk; $i++
    }
    Write-Host "$i. $LastChoiceLabel"

    while ($true) {
        $c = Read-Host "Enter device number (1-$i)"
        $n = 0
        if ([int]::TryParse($c, [ref]$n)) {
            if ($n -eq $i) { return $null }
            if ($diskMap.ContainsKey($n)) {
                Write-Host "Selected: $($diskMap[$n].Description)"
                return $diskMap[$n].Number
            }
        }
        Write-Host "Invalid selection." -ForegroundColor Red
    }
}

function Find-RpiImager {
    Find-ProgramPath `
        -Key           'rpi-imager' `
        -DisplayName   'Raspberry Pi Imager' `
        -CommandNames  @('rpi-imager-cli.cmd', 'rpi-imager.exe', 'rpi-imager') `
        -RelativePaths @(
            'Raspberry Pi Ltd\Imager\rpi-imager-cli.cmd',
            'Raspberry Pi Ltd\Imager\rpi-imager.exe',
            'Raspberry Pi Imager\rpi-imager.exe',
            'Raspberry Pi\Imager\rpi-imager.exe'
        ) `
        -NamePattern   'rpi-imager*' `
        -Filter        'Raspberry Pi Imager|rpi-imager*.exe;rpi-imager*.cmd|Programs (*.exe;*.cmd)|*.exe;*.cmd|All files (*.*)|*.*' `
        -DownloadUrl   'https://www.raspberrypi.com/software/' `
        -UsualLocation 'C:\Program Files\Raspberry Pi Ltd\Imager\' `
        -KitTool       'rpi-imager'
}

# The verified copy of a program in the offline kit's tools folder, as Path,
# Name and Version, or nothing. Only a kit run has one.
function Get-KitToolPath {
    param([string]$Tool)
    if (-not $env:MANET_KIT_DIR -or -not (Test-Path -LiteralPath $FLASHER_TOOLS_FILE)) { return $null }
    $pin = @((Get-Content -LiteralPath $FLASHER_TOOLS_FILE -Raw | ConvertFrom-Json).files |
             Where-Object { $_.tool -eq $Tool -and $_.platform -eq 'windows' }) | Select-Object -First 1
    if (-not $pin) { return $null }
    $path = Join-Path (Join-Path $env:MANET_KIT_DIR 'tools') $pin.name
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) {
        Write-Host "The offline kit has no tools\$($pin.name). Make the kit again." -ForegroundColor Yellow
        return $null
    }
    if ((Get-FileHash -Algorithm SHA256 -LiteralPath $path).Hash.ToLowerInvariant() -ne $pin.sha256) {
        Write-Host "tools\$($pin.name) in the offline kit is damaged. Make the kit again." -ForegroundColor Yellow
        return $null
    }
    return [pscustomobject]@{ Path = $path; Name = $pin.name; Version = $pin.version }
}

# Offer to run the installer the offline kit carries. True once it has run.
function Install-KitTool {
    param([string]$Tool, [string]$DisplayName)
    $kitTool = Get-KitToolPath -Tool $Tool
    if (-not $kitTool) { return $false }
    Write-Host ""
    Write-Host "The offline kit carries $DisplayName $($kitTool.Version): tools\$($kitTool.Name)"
    $answer = Read-Host "Install it now? [Y/n]"
    if ($answer -match '^[Nn]') { return $false }
    Write-Host "Running the installer. Click through it, then come back here."
    Start-Process -FilePath $kitTool.Path -Wait
    return $true
}

function Select-HardwareAndTargetDevice {
    Write-Host ""
    Write-Host "--- 1. Select Hardware ---"
    Write-Host "Select hardware platform:"
    Write-Host "1. Radxa Rock 3A"
    Write-Host "2. Raspberry Pi 5"
    Write-Host "3. Raspberry Pi 4B"
    Write-Host "4. Compute Module 4 (CM4)"

    do {
        $choice = Read-Host "Enter choice (1-4)"
        switch ($choice) {
            "1" { $Script:HARDWARE_MODEL = "r3a";  break }
            "2" { $Script:HARDWARE_MODEL = "rpi5"; break }
            "3" { $Script:HARDWARE_MODEL = "rpi4"; break }
            "4" { $Script:HARDWARE_MODEL = "rpi4"; break }
        }
    } while ($choice -notmatch "^[1234]$")

    if ($Script:HARDWARE_MODEL -ne "r3a") {
        $Script:RPI_IMAGER_PATH = Find-RpiImager
        # Offline setup copies files onto the card after the imager writes it,
        # so an imager that ejects the card cannot do it. A kit carries one
        # that can.
        if ($Script:RPI_IMAGER_PATH -and $Script:OFFLINE -and
                @(Get-RpiImagerExtraArgs $Script:RPI_IMAGER_PATH).Count -eq 0) {
            Write-Host ""
            Write-Host "This Raspberry Pi Imager ejects the card when it finishes. Offline setup" -ForegroundColor Yellow
            Write-Host "copies files onto the card after that, so it needs version 1.9 or later." -ForegroundColor Yellow
            if (Install-KitTool -Tool 'rpi-imager' -DisplayName 'Raspberry Pi Imager') {
                $Script:RPI_IMAGER_PATH = Find-RpiImager
            }
        }

        if (-not $Script:RPI_IMAGER_PATH) {
            Write-Host ""
            Write-Host "ERROR: Raspberry Pi Imager is needed to flash the card, and was not found." -ForegroundColor Red
            Write-Host "Install it from https://www.raspberrypi.com/software/ and run this script again."
            exit 1
        }
    }

    if ($choice -eq "4") {
        Invoke-RpiBoot
    }

    Write-Host ""
    Write-Host "--- 2. Select Target Device ---"

    $picked = Select-TargetDiskConsole -LastChoiceLabel "Quit"
    if ($null -eq $picked) { Write-Host "Aborting."; exit 1 }
    $Script:TARGET_DEVICE = $picked
}

# Operator setup scripts
# These are embedded in the generated firstrun.sh as one quoted heredoc per
# file, and written out to /var/lib/manet-user-scripts on the node's first
# boot. manet-user-scripts.service runs them once, after radio-setup has
# finished (radio-setup.sh starts it as its last act).
#
# Validation happens BEFORE any card is touched. Baking a syntactically broken
# script into an image is a wasted flash and a node that silently does not do
# what the operator asked; failing here costs nothing.

# Read an operator script and put right the things a Windows editor does to a
# file without telling anyone. Returns the corrected text, a list of what was
# corrected so it can be reported, and a hard error for the things that cannot
# be guessed at.
#
# The corrections happen in memory. The operator's file is never rewritten:
# they wrote it, and a flasher that silently edits the input is worse than one
# that explains itself.
function Read-AdditionalScriptContent {
    param([string]$Path)

    $result = @{ Ok = $true; Reason = ''; Text = ''; Fixes = @() }
    $fixes  = New-Object System.Collections.ArrayList

    # Not FileInfo.Length: Get-ChildItem fills that from the directory entry,
    # which Windows updates lazily, so a file an editor has only just written
    # can still read as zero bytes.
    $bytes = [System.IO.File]::ReadAllBytes($Path)

    if ($bytes.Length -eq 0) {
        return @{ Ok = $false; Reason = 'empty file'; Text = ''; Fixes = @() }
    }

    # Encoding, decided by the byte order mark the editor left behind. Notepad
    # writes one for "UTF-8 with BOM" and for "Unicode", which is UTF-16 LE.
    $strict = New-Object System.Text.UTF8Encoding($false, $true)
    $text   = $null

    if ($bytes.Length -ge 3 -and $bytes[0] -eq 0xEF -and $bytes[1] -eq 0xBB -and $bytes[2] -eq 0xBF) {
        # A BOM sits in front of the shebang, where the kernel does not look,
        # so the node would run nothing at all.
        try { $text = $strict.GetString($bytes, 3, $bytes.Length - 3) }
        catch { return @{ Ok = $false; Reason = 'not valid UTF-8 text'; Text = ''; Fixes = @() } }
        [void]$fixes.Add('byte order mark removed')

    } elseif ($bytes.Length -ge 2 -and $bytes[0] -eq 0xFF -and $bytes[1] -eq 0xFE) {
        $text = (New-Object System.Text.UnicodeEncoding($false, $false)).GetString($bytes, 2, $bytes.Length - 2)
        [void]$fixes.Add('converted from UTF-16')

    } elseif ($bytes.Length -ge 2 -and $bytes[0] -eq 0xFE -and $bytes[1] -eq 0xFF) {
        $text = (New-Object System.Text.UnicodeEncoding($true, $false)).GetString($bytes, 2, $bytes.Length - 2)
        [void]$fixes.Add('converted from UTF-16')

    } else {
        # Strict: throw on anything that is not valid UTF-8 rather than
        # silently substituting U+FFFD and shipping mangled bytes to the node.
        # Nothing is guessed here. An encoding with no mark could be any of a
        # dozen code pages and picking wrong corrupts the script quietly.
        try { $text = $strict.GetString($bytes) }
        catch { return @{ Ok = $false; Reason = 'not valid UTF-8 text'; Text = ''; Fixes = @() } }
    }

    # After decoding, not before: a UTF-16 file is full of zero bytes that are
    # not NULs in the text at all. A heredoc is a byte stream through bash, and
    # bash cannot carry a real NUL. This is the one hard technical limit.
    $nulAt = $text.IndexOf([char]0)
    if ($nulAt -ge 0) {
        return @{ Ok = $false
                  Reason = "binary content (NUL byte at offset $nulAt) - fetch binaries at run time"
                  Text = ''; Fixes = @() }
    }

    # A shebang with a trailing CR makes the kernel look for an interpreter
    # whose name ends in CR, and the script dies with a bare "not found" that
    # names the right path.
    $lf = $text -replace "`r`n", "`n" -replace "`r", "`n"
    if ($lf -ne $text) { [void]$fixes.Add('line endings fixed') }
    $text = $lf

    # A file with no trailing newline would glue the heredoc delimiter onto its
    # last line, and the delimiter would not be recognised.
    if (-not $text.EndsWith("`n")) {
        $text += "`n"
        [void]$fixes.Add('final newline added')
    }

    $result.Text  = $text
    $result.Fixes = $fixes.ToArray()
    return $result
}

# Run a checker and come back whatever it does. Every one of these is a child
# process started from the window thread, so an unbounded wait is a locked up
# window with no way out but Task Manager: wsl.exe with no distribution
# installed can sit waiting on the Microsoft Store rather than returning.
#
# Output is redirected to files rather than captured with 2>&1. Windows
# PowerShell 5.1 turns each stderr line of a native command into an ErrorRecord
# when redirected that way, and the window's ErrorActionPreference of 'Stop'
# makes the first one terminating, so a script with a syntax error would take
# the flasher down instead of being reported in a column.
function Invoke-CheckerProcess {
    param([string]$Path, [string[]]$Arguments = @(), [int]$TimeoutSeconds = 15)

    $outFile = [System.IO.Path]::GetTempFileName()
    $errFile = [System.IO.Path]::GetTempFileName()

    try {
        $argLine = (@($Arguments | ForEach-Object {
            if ($_ -match '[\s"]') { '"' + ($_ -replace '"', '\"') + '"' } else { $_ }
        }) -join ' ')

        $splat = @{
            FilePath               = $Path
            NoNewWindow            = $true
            PassThru               = $true
            RedirectStandardOutput = $outFile
            RedirectStandardError  = $errFile
        }
        if ($argLine) { $splat['ArgumentList'] = $argLine }

        $proc = Start-Process @splat
        if (-not $proc.WaitForExit($TimeoutSeconds * 1000)) {
            try { $proc.Kill() } catch { }
            return @{ TimedOut = $true; ExitCode = -1; Output = '' }
        }

        $text = ''
        foreach ($f in @($outFile, $errFile)) {
            $part = Get-Content -LiteralPath $f -Raw -ErrorAction SilentlyContinue
            if ($part) { $text += $part }
        }
        return @{ TimedOut = $false; ExitCode = $proc.ExitCode; Output = $text.Trim() }

    } catch {
        # Could not be started at all. Treated as "no checker here" rather than
        # as a fault in the operator's script.
        return @{ TimedOut = $false; ExitCode = -1; Output = ''; Failed = $true }
    } finally {
        Remove-Item $outFile, $errFile -Force -ErrorAction SilentlyContinue
    }
}

# Windows 11 ships wsl.exe whether or not a distribution was ever installed,
# and System32\bash.exe is that same launcher rather than a shell. Both answer
# Get-Command and both then complain instead of parsing anything. Their
# complaint is not a syntax error in the operator's script, and reporting it as
# one would be a wrong FAIL that blocks a flash.
function Test-WslUnavailable {
    param([string]$Text)
    return ($Text -match 'no installed distributions|WslRegisterDistribution|Windows Subsystem for Linux|wsl\.exe --install|has not been installed')
}

# The first bash on PATH that is a real shell. Anything under System32 is the
# WSL launcher wearing the name, and starting it on a machine with no
# distribution is exactly the call that hangs.
function Get-RealBashPath {
    # Guarded: an unset SystemRoot would otherwise take Join-Path, and this
    # whole function, down with it.
    $system32 = if ($env:SystemRoot) { Join-Path $env:SystemRoot 'System32' } else { $null }
    foreach ($c in @(Get-Command bash -All -ErrorAction SilentlyContinue)) {
        if (-not $c.Source) { continue }
        if ($system32 -and $c.Source -like "$system32*") { continue }
        return $c.Source
    }
    foreach ($p in @("$env:ProgramFiles\Git\bin\bash.exe",
                     "$env:ProgramFiles\Git\usr\bin\bash.exe",
                     "${env:ProgramFiles(x86)}\Git\bin\bash.exe")) {
        if (Test-Path -LiteralPath $p -PathType Leaf) { return $p }
    }
    return $null
}

# What can be checked with nothing installed at all.
#
# The flasher is meant to need no tools, so on a machine without a shell the
# alternative to this is no check whatsoever. It is not a parser and does not
# pretend to be one: it looks for the two mistakes that actually happen when a
# script is written by hand, an unclosed quote and an unclosed heredoc, both of
# which are unambiguous. Anything it is unsure about it says nothing about.
#
# Advisory only. It never turns into a FAIL, because a wrong FAIL blocks a
# flash and this has no grammar behind it to be right with.
function Test-ShellSanity {
    param([string]$Text)

    $lines    = $Text -split "`n"
    $pending  = $null      # heredoc delimiter still waiting for its terminator
    $pendLine = 0
    $inSingle = $false
    $inDouble = $false
    $quoteLine = 0

    for ($n = 0; $n -lt $lines.Count; $n++) {
        $line = $lines[$n]

        # Inside a heredoc nothing counts until the terminator, which must be
        # the whole line. That is also how bash reads it.
        if ($pending) {
            if ($line.Trim() -ceq $pending) { $pending = $null }
            continue
        }

        # Walk the line character by character so a quote inside a comment, or
        # a hash inside a quote, is not mistaken for the other thing.
        for ($i = 0; $i -lt $line.Length; $i++) {
            $c = $line[$i]

            if ($c -eq '\' -and -not $inSingle -and $i -lt ($line.Length - 1)) { $i++; continue }

            if ($c -eq "'" -and -not $inDouble) {
                if ($inSingle) { $inSingle = $false } else { $inSingle = $true; $quoteLine = $n + 1 }
                continue
            }
            if ($c -eq '"' -and -not $inSingle) {
                if ($inDouble) { $inDouble = $false } else { $inDouble = $true; $quoteLine = $n + 1 }
                continue
            }
            if ($c -eq '#' -and -not $inSingle -and -not $inDouble) {
                # A comment, but only where a word can start.
                if ($i -eq 0 -or $line[$i - 1] -match '\s') { break }
            }
        }

        # A quote that spans lines is legal shell, so it is only a problem if
        # it is still open at the end of the file. Checked after the loop.

        if (-not $inSingle -and -not $inDouble) {
            $code = ($line -replace '(^|\s)#.*$', '')
            if ($code -match '<<-?\s*(?:"([^"]+)"|''([^'']+)''|([A-Za-z_][A-Za-z0-9_]*))') {
                $delim = @($Matches[1], $Matches[2], $Matches[3] | Where-Object { $_ }) | Select-Object -First 1
                # "<<<" is a here-string and closes on its own line.
                if ($delim -and $code -notmatch '<<<') {
                    $pending  = $delim
                    $pendLine = $n + 1
                }
            }
        }
    }

    if ($pending)  { return "the heredoc '<< $pending' opened on line $pendLine is never closed" }
    if ($inSingle) { return "a single quote opened on line $quoteLine is never closed" }
    if ($inDouble) { return "a double quote opened on line $quoteLine is never closed" }
    return ''
}

# Whether WSL has anything to run, without running WSL to find out. Every
# distribution registers itself under this key, so an absent or empty key means
# wsl.exe would only sit there and eventually complain. Asking wsl directly
# takes about ten seconds to get that answer, and it was being asked once per
# file.
function Test-WslHasDistro {
    try {
        $key = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Lxss'
        if (-not (Test-Path $key)) { return $false }
        return (@(Get-ChildItem $key -ErrorAction SilentlyContinue).Count -gt 0)
    } catch { return $false }
}

# Worked out once and remembered. The answer cannot change while the window is
# open, and finding it out is the slow part.
$Script:ShellCheckerProbed = $false
$Script:ShellCheckerKind   = ''      # 'bash', 'wsl', or '' for none
$Script:ShellCheckerPath   = $null

function Get-ShellChecker {
    if ($Script:ShellCheckerProbed) { return }
    $Script:ShellCheckerProbed = $true

    $bash = Get-RealBashPath
    if ($bash) {
        $Script:ShellCheckerKind = 'bash'
        $Script:ShellCheckerPath = $bash
        return
    }

    $wsl = Get-Command wsl -ErrorAction SilentlyContinue
    if ($wsl -and $wsl.Source -and (Test-WslHasDistro)) {
        $Script:ShellCheckerKind = 'wsl'
        $Script:ShellCheckerPath = $wsl.Source
    }
}

# A shell that could not read what it was handed has not found a fault in the
# operator's script, and a wrong FAIL blocks a flash. Any message of this kind
# means the checker is unusable on this machine, whatever the reason, and the
# built-in check takes over instead.
#
# This exists because Git Bash, which is MSYS2, ate the backslashes out of the
# Windows path it was given and then reported the file as missing, and that was
# reported as a syntax error in a script that was perfectly good. A tool nobody
# is required to install must never be able to make things worse by being
# there.
function Test-ShellCheckerUnusable {
    param([string]$Text)
    return ($Text -match 'No such file or directory|cannot open|Permission denied|command not found|is a directory')
}

# bash prefixes its message with the path it was given, and the filename is
# already in the column to the left of this, so it comes off. flash-a-radio.sh does
# that with `sed 's|^[^:]*: ||'`, which cannot be copied here: a Windows path
# begins with a drive letter and a colon, so that rule would strip "C:" and
# leave the rest of the path in the message. The path we actually passed is
# known, so it is removed by name and anything unrecognised is left alone.
function Format-ShellSyntaxMessage {
    param([string]$Text, [string[]]$Paths)

    $first = (($Text -split "`n")[0]).Trim()
    foreach ($p in $Paths) {
        if ($p -and $first.StartsWith($p + ':')) {
            return $first.Substring($p.Length + 1).TrimStart()
        }
    }
    return ($first -replace '^/[^:]*: ', '')
}

# Syntax-check a shell script if any Linux shell is reachable from Windows.
# Returns "" for clean, the message for a syntax error, and $null when there is
# nothing here that can check it.
function Test-ShellSyntax {
    param([string]$Path)

    Get-ShellChecker

    # Git for Windows ships bash, and it is the common case on a machine that
    # already has rpi-imager and Git installed.
    if ($Script:ShellCheckerKind -eq 'bash') {
        $bash = $Script:ShellCheckerPath

        # Forward slashes, deliberately. Git Bash is MSYS2 and does its own
        # command line to argv conversion, and in that conversion a backslash
        # escapes the next character: C:\Users\me\x.tmp arrives as
        # C:Usersmex.tmp and bash reports a file it was never given. Forward
        # slashes carry no such meaning and Git Bash takes a drive path with
        # them quite happily.
        $shellPath = $Path -replace '\\', '/'

        $r = Invoke-CheckerProcess -Path $bash -Arguments @('-n', $shellPath)
        if ($r.TimedOut -or $r.Failed) { return $null }
        if ($r.ExitCode -eq 0) { return "" }
        if (Test-WslUnavailable -Text $r.Output)      { return $null }
        if (Test-ShellCheckerUnusable -Text $r.Output) { return $null }
        return (Format-ShellSyntaxMessage -Text $r.Output -Paths @($shellPath, $Path))
    }

    if ($Script:ShellCheckerKind -eq 'wsl') {
        $wsl = @{ Source = $Script:ShellCheckerPath }
        $wslPath = $Path -replace '\\', '/'
        if ($wslPath -match '^([A-Za-z]):(.*)') {
            $wslPath = "/mnt/$($Matches[1].ToLower())$($Matches[2])"
        }
        $r = Invoke-CheckerProcess -Path $wsl.Source -Arguments @('bash', '-n', $wslPath)
        if ($r.TimedOut -or $r.Failed) { return $null }
        if ($r.ExitCode -eq 0) { return "" }
        if (Test-WslUnavailable -Text $r.Output)      { return $null }
        if (Test-ShellCheckerUnusable -Text $r.Output) { return $null }
        return (Format-ShellSyntaxMessage -Text $r.Output -Paths @($wslPath))
    }

    return $null
}

function Test-AdditionalScript {
    param([System.IO.FileInfo]$File)

    # Same reason as Test-ShellSyntax: the python checker below is a native
    # command whose stderr is redirected, and under the window's Stop
    # preference a script with a syntax error would abort the flasher rather
    # than be reported as one.
    $ErrorActionPreference = 'Continue'

    # Filename becomes a path on the node and appears in a shell heredoc
    # header, so keep it boring.
    if ($File.Name -notmatch '^[A-Za-z0-9][A-Za-z0-9._-]*$') {
        return @{ Verdict = 'FAIL'; Reason = 'filename must match [A-Za-z0-9][A-Za-z0-9._-]*' }
    }

    $read = Read-AdditionalScriptContent -Path $File.FullName
    if (-not $read.Ok) { return @{ Verdict = 'FAIL'; Reason = $read.Reason } }

    $text  = $read.Text
    $fixed = if ($read.Fixes.Count -gt 0) { " [" + ($read.Fixes -join ', ') + "]" } else { "" }

    # Shebang decides whether this is a script at all. No shebang is a skip,
    # not an error: a README or a notes file living in the directory is
    # perfectly reasonable and must not be executed as root on a mesh node.
    $firstLine = ($text -split "`n", 2)[0]
    if (-not $firstLine.StartsWith('#!')) {
        return @{ Verdict = 'SKIP'; Reason = 'no #! on line 1' }
    }

    # The interpreter, as a bare name: "#!/usr/bin/env python3" -> python3,
    # "#!/usr/bin/perl -w" -> perl.
    $words  = ($firstLine.Substring(2).Trim() -split '\s+')
    $interp = if ($words[0] -match '/env$' -and $words.Count -gt 1) { $words[1] } else { $words[0] }
    $interp = ($interp -split '[/\\]')[-1]

    $note = ''
    if ($ADDITIONAL_SCRIPTS_NODE_INTERPRETERS -notcontains $interp) {
        $note = " - $interp is not installed on a stock node"
    }

    # Checked against the corrected text, not the file on disk. A UTF-16 file
    # would choke bash before it got as far as the syntax.
    $tmp = [System.IO.Path]::GetTempFileName()
    [System.IO.File]::WriteAllText($tmp, $text, (New-Object System.Text.UTF8Encoding($false)))

    try {
        # Any interpreter is accepted. Only those that can be checked *without
        # executing the script* are checked: shell via `bash -n`, python via
        # ast.parse. perl is deliberately excluded - `perl -c` executes BEGIN
        # blocks and resolves `use` against the host's module path, so it would
        # run operator code on the wrong machine and fail wrongly on modules
        # that exist only on the node. A wrong FAIL blocks a flash.
        switch -Regex ($interp) {
            '^(sh|bash|dash)$' {
                $syntaxError = Test-ShellSyntax -Path $tmp
                if ($null -eq $syntaxError) {
                    # Nothing here can parse shell, so fall back to what can be
                    # checked without any tool at all.
                    $hint = Test-ShellSanity -Text $text
                    if ($hint) {
                        return @{ Verdict = 'OK'; Reason = "shell, not checked - but $hint$note$fixed" }
                    }
                    return @{ Verdict = 'OK'; Reason = "shell, not checked (nothing here parses shell)$note$fixed" }
                }
                if ($syntaxError -ne "") {
                    return @{ Verdict = 'FAIL'; Reason = "shell syntax error: $syntaxError" }
                }
                return @{ Verdict = 'OK'; Reason = "bash -n clean$note$fixed" }
            }
            '^python[23]?$' {
                $py = Get-Command python3 -ErrorAction SilentlyContinue
                if (-not $py) { $py = Get-Command python -ErrorAction SilentlyContinue }
                if ($py) {
                    $code = @'
import ast,sys
try:
    ast.parse(open(sys.argv[1], encoding="utf-8", errors="replace").read())
except SyntaxError as e:
    sys.stderr.write("line %s: %s" % (e.lineno, e.msg)); sys.exit(1)
'@
                    $checker = [System.IO.Path]::GetTempFileName() + '.py'
                    [System.IO.File]::WriteAllText($checker, $code)
                    # Bounded, like the shell check. The Microsoft Store stub
                    # that answers to "python" on a machine with no Python
                    # installed opens the Store and never returns.
                    $r = Invoke-CheckerProcess -Path $py.Source -Arguments @($checker, $tmp)
                    Remove-Item $checker -Force -ErrorAction SilentlyContinue
                    if ($r.TimedOut -or $r.Failed) {
                        return @{ Verdict = 'OK'; Reason = "$interp, not checked (python did not answer)$note$fixed" }
                    }
                    if ($r.ExitCode -ne 0) {
                        if (Test-ShellCheckerUnusable -Text $r.Output) {
                            return @{ Verdict = 'OK'; Reason = "$interp, not checked (python could not read it)$note$fixed" }
                        }
                        return @{ Verdict = 'FAIL'; Reason = "python syntax error: $($r.Output)" }
                    }
                    return @{ Verdict = 'OK'; Reason = "python syntax clean$note$fixed" }
                }
                return @{ Verdict = 'OK'; Reason = "$interp, not checked (no python on this PC)$note$fixed" }
            }
        }

        return @{ Verdict = 'OK'; Reason = "$interp, not checked$note$fixed" }
    } finally {
        Remove-Item $tmp -Force -ErrorAction SilentlyContinue
    }
}

function Get-AdditionalScriptReport {
    param([scriptblock]$OnProgress)

    $report = [pscustomobject]@{
        Directory   = $ADDITIONAL_SCRIPTS_DIR
        Results     = @()
        Accepted    = @()
        TotalBytes  = 0
        Failed      = $false
        OverMax     = $false
        OverWarn    = $false
        MaxBytes    = $ADDITIONAL_SCRIPTS_MAX_BYTES
        WarnBytes   = $ADDITIONAL_SCRIPTS_WARN_BYTES
    }

    if (-not (Test-Path $ADDITIONAL_SCRIPTS_DIR)) { return $report }

    $found = @(Get-ChildItem -Path $ADDITIONAL_SCRIPTS_DIR -File -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -notmatch '^\.' -and
                       $_.Name -notmatch '\.(disabled|bak|orig)$' -and
                       $_.Name -notmatch '~$' })

    if ($found.Count -eq 0) { return $report }

    # Ordinal sort, to match `LC_ALL=C sort` in flash-a-radio.sh exactly. A culture
    # sort would order 10-/20-/90- differently from the Linux flasher on some
    # locales, and the whole point of the numeric prefix convention is that
    # the operator can predict the order.
    $names = @($found | ForEach-Object { $_.Name })
    [Array]::Sort($names, [System.StringComparer]::Ordinal)
    $byName = @{}
    foreach ($f in $found) { $byName[$f.Name] = $f }
    $candidates = @($names | ForEach-Object { $byName[$_] })

    $results    = New-Object System.Collections.ArrayList
    $accepted   = New-Object System.Collections.ArrayList
    $totalBytes = 0

    $index = 0
    foreach ($file in $candidates) {
        $index++
        # Checking a file runs a parser, and on some machines that is not
        # instant. The caller is told where it has got to so a window can show
        # it rather than appearing to have died.
        # Voided: whatever the callback happens to emit would otherwise join
        # this function's output and end up in front of the report.
        if ($OnProgress) { $null = & $OnProgress $index $candidates.Count $file.Name }

        $result = Test-AdditionalScript -File $file

        # Same reason the validator does not trust FileInfo.Length: the
        # directory entry can lag what is actually on disk.
        $size = 0
        try { $size = [System.IO.File]::ReadAllBytes($file.FullName).Length } catch { }

        [void]$results.Add([pscustomobject]@{
            Name    = $file.Name
            Verdict = $result.Verdict
            Reason  = $result.Reason
            Bytes   = $size
            File    = $file
        })
        switch ($result.Verdict) {
            'OK'   { [void]$accepted.Add($file); $totalBytes += $size }
            'FAIL' { $report.Failed = $true }
        }
    }

    $report.Results    = $results.ToArray()
    $report.Accepted   = $accepted.ToArray()
    $report.TotalBytes = $totalBytes
    $report.OverMax    = ($totalBytes -gt $ADDITIONAL_SCRIPTS_MAX_BYTES)
    $report.OverWarn   = ($totalBytes -gt $ADDITIONAL_SCRIPTS_WARN_BYTES)
    return $report
}

function Test-AdditionalScripts {
    $Script:ADDITIONAL_SCRIPTS = @()

    $report = Get-AdditionalScriptReport
    if ($report.Results.Count -eq 0) { return }

    Write-Host ""
    Write-Host "==============================================" -ForegroundColor Cyan
    Write-Host " Additional setup scripts" -ForegroundColor Cyan
    Write-Host "==============================================" -ForegroundColor Cyan
    Write-Host " From: $ADDITIONAL_SCRIPTS_DIR"
    Write-Host ""

    foreach ($r in $report.Results) {
        $label = $r.Name.PadRight(36)
        switch ($r.Verdict) {
            'OK'   { Write-Host "   $label ok    $($r.Reason)" }
            'SKIP' { Write-Host "   $label SKIP  $($r.Reason)" -ForegroundColor DarkGray }
            'FAIL' { Write-Host "   $label FAIL  $($r.Reason)" -ForegroundColor Red }
        }
    }

    if ($report.Failed) {
        Write-Host ""
        Write-Host " ERROR: one or more scripts did not pass validation." -ForegroundColor Red
        Write-Host "        Nothing has been written to any card. Fix the files"
        Write-Host "        above (or rename them to .disabled) and run again."
        exit 1
    }

    if ($report.Accepted.Count -eq 0) {
        Write-Host ""
        Write-Host " Nothing to embed."
        return
    }

    if ($report.OverMax) {
        Write-Host ""
        Write-Host " ERROR: embedded scripts total $($report.TotalBytes) bytes, over the" -ForegroundColor Red
        Write-Host "        $ADDITIONAL_SCRIPTS_MAX_BYTES-byte limit."
        Write-Host "        Have a script fetch the bulk at run time instead - the"
        Write-Host "        node has confirmed internet before these are run."
        exit 1
    }
    if ($report.OverWarn) {
        Write-Host ""
        Write-Host " NOTE: $($report.TotalBytes) bytes of scripts is a lot to bake into an" -ForegroundColor Yellow
        Write-Host "       image. Consider fetching large payloads at run time."
    }

    $Script:ADDITIONAL_SCRIPTS = $report.Accepted

    Write-Host ""
    Write-Host " $($report.Accepted.Count) script(s) will be embedded and run ONCE as"
    Write-Host " root on each node, after setup completes."
    Write-Host ""
    Write-Host " Note: firstrun.sh is stored unencrypted on the boot partition and" -ForegroundColor Yellow
    Write-Host " is not deleted. Anyone who reads the card reads these scripts. Do" -ForegroundColor Yellow
    Write-Host " not put private keys or long-lived secrets in them." -ForegroundColor Yellow
    Write-Host "==============================================" -ForegroundColor Cyan
    Write-Host ""
}

# Pick a heredoc terminator that cannot appear in the file. A quoted heredoc
# ends at the first line consisting solely of the delimiter, so an operator
# script that legitimately contains our default - one that embeds its own
# heredoc, say - would truncate itself and leave the rest as loose shell.
function Get-HeredocDelimiter {
    param([string[]]$Lines)

    $delim = 'MANET_USER_SCRIPT_EOF'
    $i = 0
    while ($Lines -ccontains $delim) {
        $i++
        if ($i -gt 64) { return $null }
        $delim = "MANET_USER_SCRIPT_EOF_$i"
    }
    return $delim
}

# Build the embedding block to append to an already-generated setup script.
#
# Called AFTER token substitution, deliberately. The flasher rewrites every
# __TOKEN__ in the template with -replace; running that over operator content
# would silently rewrite a script that happens to mention __ADMIN_PW__ or any
# other token, which is both wrong and invisible.
function Get-AdditionalScriptsBlock {
    if ($Script:ADDITIONAL_SCRIPTS.Count -eq 0) { return "" }

    $sb = New-Object System.Text.StringBuilder
    [void]$sb.Append("`n")
    [void]$sb.Append("# ====================================================================`n")
    [void]$sb.Append("# Operator setup scripts, embedded at flash time from`n")
    [void]$sb.Append("# additional-scripts/. Written out here; run once by`n")
    [void]$sb.Append("# manet-user-scripts.service, which radio-setup.sh starts after`n")
    [void]$sb.Append("# provisioning completes.`n")
    [void]$sb.Append("# ====================================================================`n")
    [void]$sb.Append("echo `"Writing operator setup scripts...`"`n")
    [void]$sb.Append("mkdir -p /var/lib/manet-user-scripts`n")

    foreach ($file in $Script:ADDITIONAL_SCRIPTS) {
        # The same reader the validator used, so what lands on the card is
        # exactly what was checked: byte order mark gone, UTF-16 decoded, LF
        # line endings, and a trailing newline the heredoc delimiter needs.
        $content = (Read-AdditionalScriptContent -Path $file.FullName).Text

        $delim = Get-HeredocDelimiter -Lines ($content -split "`n")
        if ($null -eq $delim) {
            Write-Host "ERROR: could not find a safe heredoc delimiter for $($file.Name)" -ForegroundColor Red
            exit 1
        }


        [void]$sb.Append("`n")
        [void]$sb.Append("cat > '/var/lib/manet-user-scripts/$($file.Name)' << '$delim'`n")
        [void]$sb.Append($content)
        [void]$sb.Append("$delim`n")
        [void]$sb.Append("chmod 0755 '/var/lib/manet-user-scripts/$($file.Name)'`n")
    }

    [void]$sb.Append("`n")
    [void]$sb.Append("echo `"Operator setup scripts staged: `$(ls -1 /var/lib/manet-user-scripts | wc -l)`"`n")

    Write-Host "Embedded $($Script:ADDITIONAL_SCRIPTS.Count) operator setup script(s)."
    return $sb.ToString()
}

# Substitute the block for the anchor line in an already-generated setup
# script. Called with content whose newlines are already normalised to LF.
#
# The block replaces the anchor rather than being appended, because neither
# template runs off the end - firstrun.sh has trailing completion echoes and
# rock3a-provision.sh ends with `reboot`. A run with no scripts still comes
# through here, so the marker is stripped out of every generated image.
function Add-AdditionalScriptsBlock {
    param([string]$Content)

    $block = Get-AdditionalScriptsBlock

    $lines  = $Content -split "`n"
    $anchor = -1
    for ($i = 0; $i -lt $lines.Count; $i++) {
        if ($lines[$i] -ceq $ADDITIONAL_SCRIPTS_ANCHOR) { $anchor = $i; break }
    }

    if ($anchor -lt 0) {
        if ($Script:ADDITIONAL_SCRIPTS.Count -gt 0) {
            Write-Host "ERROR: template has no anchor line:" -ForegroundColor Red
            Write-Host "       $ADDITIONAL_SCRIPTS_ANCHOR" -ForegroundColor Red
            Write-Host "       Cannot place the operator setup scripts. Aborting." -ForegroundColor Red
            exit 1
        }
        return $Content
    }

    # Drop the trailing newline the block always ends with: the anchor line it
    # replaces did not carry one of its own once the array was split.
    $blockLines = @()
    if ($block -ne "") { $blockLines = @($block.TrimEnd("`n") -split "`n") }

    $out = New-Object System.Collections.ArrayList
    for ($i = 0; $i -lt $lines.Count; $i++) {
        if ($i -eq $anchor) {
            foreach ($bl in $blockLines) { [void]$out.Add($bl) }
        } else {
            [void]$out.Add($lines[$i])
        }
    }
    return ($out -join "`n")
}

function Confirm-Flash {
    param([int]$DiskNumber)
    $disk   = Get-Disk -Number $DiskNumber
    $sizeGB = [math]::Round($disk.Size / 1GB, 2)

    Write-Host ""
    Write-Host "==============================================" -ForegroundColor Yellow
    Write-Host "         *** FINAL CONFIRMATION ***"           -ForegroundColor Yellow
    Write-Host "==============================================" -ForegroundColor Yellow
    Write-Host ""
    Write-Host "You are about to ERASE and FLASH:"
    Write-Host ""
    Write-Host "  Device: Disk $DiskNumber - $($disk.FriendlyName)"
    Write-Host "  Size:   ${sizeGB}GB"
    Write-Host ""
    Write-Host "  Hardware:  $($Script:HARDWARE_MODEL)"
    Write-Host "  Mesh SSID: $($Script:MESH_SSID)"
    Write-Host "  Network:   $($Script:LAN_CIDR_BLOCK)"
    Write-Host ""
    Write-Host "WARNING: ALL DATA ON DISK $DiskNumber WILL BE DESTROYED!" -ForegroundColor Red
    Write-Host ""
    Write-Host "==============================================" -ForegroundColor Yellow
    Write-Host ""

    $confirm = Read-Host "Type 'yes' to proceed, anything else to abort"
    if ($confirm -ne "yes") { Write-Host ""; Write-Host "Aborted by user."; exit 0 }
    Write-Host ""; Write-Host "Proceeding with flash..."
}

# Configuration Questions / Save / Load

function Ask-LanCidr {
    param([int]$maxEuds)

    $defaultCidr = "10.30.2.0/24"

    while ($true) {
        $confirm = Read-Host "Use default mesh network range ( $defaultCidr )? (Y/n)"
        if ([string]::IsNullOrWhiteSpace($confirm) -or $confirm -match "^[Yy]") {
            $Script:LAN_CIDR_BLOCK = $defaultCidr
        } else {
            while ($true) {
                $custom = Read-Host "Enter custom CIDR block for the mesh (e.g., 10.10.0.0/16)"
                if ($custom -notmatch '^\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}/(\d{1,2})$') {
                    Write-Host "ERROR: Invalid format. Must be x.x.x.x/yy" -ForegroundColor Red
                    continue
                }
                $prefix = [int]$Matches[1]
                if ($prefix -lt 16 -or $prefix -gt 26) {
                    Write-Host "ERROR: Prefix /$prefix is invalid. Must be between /16 and /26." -ForegroundColor Red
                    continue
                }
                $ipPart = ($custom -split '/')[0]
                $octets = $ipPart -split '\.'
                $o1 = [int]$octets[0]; $o2 = [int]$octets[1]
                $isPrivate = ($o1 -eq 10) -or
                             ($o1 -eq 172 -and $o2 -ge 16 -and $o2 -le 31) -or
                             ($o1 -eq 192 -and $o2 -eq 168)
                if (-not $isPrivate) {
                    Write-Host "ERROR: $ipPart is not in a private range (10.x, 172.16-31.x, 192.168.x)." -ForegroundColor Red
                    continue
                }
                $Script:LAN_CIDR_BLOCK = $custom
                break
            }
        }

        if ($maxEuds -gt 0) {
            $cap = Calculate-Capacity -cidr $Script:LAN_CIDR_BLOCK -maxEuds $maxEuds
            if ($cap) {
                Write-Host ""
                Write-Host "=== Network Capacity Analysis ==="
                Write-Host "Network: $($Script:LAN_CIDR_BLOCK)"
                Write-Host "  Total usable IPs        : $($cap.Total)"
                Write-Host "  Reserved for services   : $($cap.Services)"
                Write-Host "  Reserved for EUD pool   : $($cap.EudPool) (${maxEuds} EUDs x $($cap.MaxNodes) nodes)"
                Write-Host "  Available for mesh nodes: $($cap.MaxNodes)"
                Write-Host "=================================="
                if ($cap.MaxNodes -lt 5) {
                    Write-Host "WARNING: Only $($cap.MaxNodes) mesh node addresses. Consider a larger network or fewer EUDs." -ForegroundColor Yellow
                }
                $accept = Read-Host "Accept this configuration? (Y/n)"
                if ([string]::IsNullOrWhiteSpace($accept) -or $accept -match "^[Yy]") { break }
                Write-Host "Let's reconfigure..."
            } else {
                Write-Host "Using network: $($Script:LAN_CIDR_BLOCK)"
                break
            }
        } else {
            Write-Host "Using network: $($Script:LAN_CIDR_BLOCK)"
            break
        }
    }
}

function Ask-Questions {
    Write-Host "--- Starting New Configuration ---"

    Write-Host "`nSelect EUD (client) connection type:"
    Write-Host "1. Wired"
    Write-Host "2. Wireless"
    Write-Host "3. Auto"
    do {
        $choice = Read-Host "Enter choice (1-3)"
        switch ($choice) {
            "1" { $Script:EUD_CONNECTION = "wired";    break }
            "2" { $Script:EUD_CONNECTION = "wireless"; break }
            "3" { $Script:EUD_CONNECTION = "auto";     break }
        }
    } while ($choice -notmatch "^[123]$")

    if ($Script:EUD_CONNECTION -eq "wireless" -or $Script:EUD_CONNECTION -eq "auto") {
        Write-Host "EUD wifi network name. This name will have the last 4 of the ethernet MAC address appended to it for node identification."
        $Script:LAN_AP_SSID = Read-Host "Enter EUD access point SSID name"
        while ($true) {
            $key = Read-Host "Enter LAN AP WPA2 Key (8-63 chars) [or press Enter to generate]"
            Write-Host ""
            if ([string]::IsNullOrWhiteSpace($key)) {
                # Sixteen letters and digits, matching flash-a-radio.sh's
                # 'generate_password 16'. Base64 of ten bytes ends in '=='
                # padding every time, and this is the key somebody types into
                # a phone by hand, so it does without '+' and '/' as well.
                $Script:LAN_AP_KEY = Generate-Password -length 16
                Write-Host "Generated LAN AP Key: $($Script:LAN_AP_KEY)"
                break
            }
            if ($key.Length -lt 8 -or $key.Length -gt 63) {
                Write-Host "ERROR: Key must be between 8 and 63 characters." -ForegroundColor Red
            } else { $Script:LAN_AP_KEY = $key; break }
        }
    } else {
        $Script:LAN_AP_SSID       = ""
        $Script:LAN_AP_KEY        = ""
        $Script:MAX_EUDS_PER_NODE = 0
    }

    $r = Read-Host "Install MediaMTX Server? (y/N)"
    $Script:INSTALL_MEDIAMTX = if ($r -match "^[Yy]") { "y" } else { "n" }

    $r = Read-Host "Install Mumble Server (murmur)? (y/N)"
    $Script:INSTALL_MUMBLE = if ($r -match "^[Yy]") { "y" } else { "n" }

    # Mesh PTT voice is on by default: a node that ships with the OpenVLM board
    # fitted is the normal build now. Without the board the daemon simply has
    # nothing to drive; turning it off later is a mesh.conf edit and a restart.
    $r = Read-Host "Enable mesh PTT voice (needs an OpenVLM board)? (Y/n)"
    $Script:VOICE_ENABLED = if ([string]::IsNullOrWhiteSpace($r) -or $r -match "^[Yy]") { "y" } else { "n" }

    $Script:MESH_SSID = Read-Host "Enter MESH SSID Name"

    while ($true) {
        $key = Read-Host "Enter MESH SAE Key (WPA3 password, 8-63 chars) [or press Enter to generate]"
        Write-Host ""
        if ([string]::IsNullOrWhiteSpace($key)) {
            $bytes = New-Object byte[] 33
            [Security.Cryptography.RNGCryptoServiceProvider]::Create().GetBytes($bytes)
            $Script:MESH_SAE_KEY = [Convert]::ToBase64String($bytes)
            Write-Host "Generated SAE Key: $($Script:MESH_SAE_KEY)"
            break
        }
        if ($key.Length -lt 8 -or $key.Length -gt 63) {
            Write-Host "ERROR: Key must be between 8 and 63 characters." -ForegroundColor Red
        } else { $Script:MESH_SAE_KEY = $key; break }
    }

    while ($true) {
        $domain = Read-Host "Enter WiFi regulatory domain (2-letter country code, default: US)"
        if ([string]::IsNullOrWhiteSpace($domain)) { $domain = "US" }
        $validated = Test-RegulatoryDomain -domain $domain
        if ($validated) {
            $Script:REGULATORY_DOMAIN       = $validated
            $Script:HALOW_REGULATORY_DOMAIN = Get-HalowRegulatoryDomain -wifiDomain $validated
            Write-Host "Using regulatory domain: $($Script:REGULATORY_DOMAIN)"
            if ($Script:HALOW_REGULATORY_DOMAIN -ne $Script:REGULATORY_DOMAIN) {
                Write-Host "Using HaLow regulatory region: $($Script:HALOW_REGULATORY_DOMAIN)"
            }
            break
        } else {
            Write-Host "ERROR: Invalid regulatory domain: $domain" -ForegroundColor Red
            Write-Host "Enter a valid 2-letter ISO country code (e.g., US, GB, DE, JP, AU)"
            Write-Host "NOTE: EU is not a country code, use your actual country"
        }
    }

    do {
        $name = Read-Host 'SSH username [radio]'
        $Script:RADIO_USER = if ($name -eq '') { 'radio' } else { $name }
        $valid = Test-SshUsername $Script:RADIO_USER
        if (-not $valid) { Write-Host $Script:SshUsernameHelp -ForegroundColor Yellow }
    } until ($valid)
    $pw = Read-Host "SSH password for '$($Script:RADIO_USER)' [radio]"
    Write-Host ""
    $Script:RADIO_PW = if ([string]::IsNullOrWhiteSpace($pw)) { Write-Host "Setting default password"; "radio" } else { $pw }
    Write-Host "SSH password set to: $($Script:RADIO_PW)"

    Write-Host ""
    Write-Host "The network administrator password is used to access the mesh admin interface."
    $adminPw = Read-Host "Enter network admin password [or press Enter to generate 10-char random]"
    Write-Host ""
    if ([string]::IsNullOrWhiteSpace($adminPw)) {
        $Script:ADMIN_PW = Generate-Password -length 10
        Write-Host "Generated network admin password: $($Script:ADMIN_PW)"
    } else {
        $Script:ADMIN_PW = $adminPw
        Write-Host "Network admin password set."
    }

    Write-Host ""
    $r = Read-Host "Enable automatic updates for MANET tools? (Y/n)"
    if ([string]::IsNullOrWhiteSpace($r) -or $r -match "^[Yy]") {
        $Script:AUTO_UPDATE = "y"; Write-Host "Automatic updates enabled."
    } else {
        $Script:AUTO_UPDATE = "n"; Write-Host "Automatic updates disabled."
    }

    if ($Script:EUD_CONNECTION -eq "wireless" -or $Script:EUD_CONNECTION -eq "auto") {
        while ($true) {
            $input = Read-Host "Maximum EUDs per node's AP (1-20)"
            if ($input -match '^\d+$' -and [int]$input -ge 1 -and [int]$input -le 20) {
                $Script:MAX_EUDS_PER_NODE = [int]$input; break
            } else {
                Write-Host "ERROR: Please enter a number between 1 and 20." -ForegroundColor Red
            }
        }
    }

    Ask-LanCidr -maxEuds $Script:MAX_EUDS_PER_NODE

    if ($Script:EUD_CONNECTION -eq "wireless") {
        $Script:AUTO_CHANNEL = "n"
        Write-Host "Automatic WiFi Channel Selection disabled (not compatible with Wireless EUD mode)"
    } else {
        $r = Read-Host "Use Automatic WiFi Channel Selection? (Y/n)"
        $Script:AUTO_CHANNEL = if ([string]::IsNullOrWhiteSpace($r) -or $r -match "^[Yy]") { "y" } else { "n" }
    }

    Write-Host "----------------------------------"
}

function Save-Config {
    param([string]$ConfigFile)
    if (-not $ConfigFile) {
        Write-Host ""
        $save_choice = Read-Host "Save this configuration? (Y/n)"
        if (-not ([string]::IsNullOrWhiteSpace($save_choice) -or $save_choice -match "^[Yy]")) { return }
        $config_name = Read-Host "Enter a name for this config"
        if ([string]::IsNullOrWhiteSpace($config_name)) { return }
        $ConfigFile = Join-Path $CONFIG_DIR "$config_name.conf"
    } else {
        $config_name = Split-Path -Leaf (Split-Path -Parent $ConfigFile)
    }
    $content = @"
# Mesh Config: $config_name
EUD_CONNECTION="$($Script:EUD_CONNECTION)"
LAN_AP_SSID="$($Script:LAN_AP_SSID)"
LAN_AP_KEY="$($Script:LAN_AP_KEY)"
MAX_EUDS_PER_NODE="$($Script:MAX_EUDS_PER_NODE)"
INSTALL_MEDIAMTX="$($Script:INSTALL_MEDIAMTX)"
INSTALL_MUMBLE="$($Script:INSTALL_MUMBLE)"
INSTALL_OTS="$(if ($Script:OTS_HOST) { 'y' } else { 'n' })"
VOICE_ENABLED="$($Script:VOICE_ENABLED)"
REGULATORY_DOMAIN="$($Script:REGULATORY_DOMAIN)"
HALOW_REGULATORY_DOMAIN="$($Script:HALOW_REGULATORY_DOMAIN)"
MESH_SSID="$($Script:MESH_SSID)"
MESH_SAE_KEY="$($Script:MESH_SAE_KEY)"
LAN_CIDR_BLOCK="$($Script:LAN_CIDR_BLOCK)"
AUTO_CHANNEL="$($Script:AUTO_CHANNEL)"
RADIO_USER="$($Script:RADIO_USER)"
RADIO_PW="$($Script:RADIO_PW)"
ADMIN_PW="$($Script:ADMIN_PW)"
AUTO_UPDATE="$($Script:AUTO_UPDATE)"
"@
    [System.IO.File]::WriteAllText($ConfigFile, $content.Replace("`r`n", "`n"))
    Write-Host "Configuration saved to $ConfigFile"
}

function Get-MeshProfiles {
    $matched = @{}
    foreach ($directory in @(Get-ChildItem -LiteralPath $MESH_PROFILE_DIR -Directory -ErrorAction SilentlyContinue)) {
        $config = Join-Path $directory.FullName 'config.conf'
        if (-not (Test-Path -LiteralPath $config -PathType Leaf)) { continue }
        $matched[$directory.Name] = $true
        [PSCustomObject]@{ Name = $directory.Name; Label = $directory.Name; Config = $config; Directory = $directory.FullName }
    }
    foreach ($file in @(Get-ChildItem -LiteralPath $CONFIG_DIR -Filter '*.conf' -File -ErrorAction SilentlyContinue)) {
        if ($matched.ContainsKey($file.BaseName)) { continue }
        [PSCustomObject]@{ Name = $file.BaseName; Label = "$($file.BaseName) (legacy settings)"; Config = $file.FullName; Directory = $null }
    }
}

function Get-MeshProfilePath {
    param([string]$Name)
    if ($Name -cnotmatch '\A[A-Za-z0-9][A-Za-z0-9 _-]{0,62}\z' -or $Name.EndsWith(' ') -or
        $Name -match '\A(CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9])\z') {
        throw 'Use a mesh name with letters, numbers, spaces, hyphens or underscores.'
    }
    return Join-Path $MESH_PROFILE_DIR $Name
}

function Initialize-MeshProfile {
    param([string]$Name, [Security.SecureString]$Password)
    if (-not $Password -or $Password.Length -lt 12) { throw 'The mesh CA password must be at least 12 characters.' }
    $directory = Get-MeshProfilePath $Name
    if (Test-Path -LiteralPath $directory) { throw 'A mesh profile with that name already exists.' }
    [void][IO.Directory]::CreateDirectory($MESH_PROFILE_DIR)
    $stage = Join-Path $MESH_PROFILE_DIR ('.new-mesh-' + [guid]::NewGuid().ToString('N'))
    [void][IO.Directory]::CreateDirectory($stage)
    try {
        Save-Config -ConfigFile (Join-Path $stage 'config.conf')
        New-MeshRoot -Directory $stage -Password $Password
        [IO.Directory]::Move($stage, $directory)
    } finally {
        if ([IO.Directory]::Exists($stage)) { [IO.Directory]::Delete($stage, $true) }
    }
    $Script:MESH_PROFILE = $directory
    $Script:MESH_CA_PASSWORD = $Password
    Write-Host "Mesh profile saved in $directory"
}

function Select-MeshProfileConsole {
    $profiles = @(Get-MeshProfiles)
    :meshMenu while ($true) {
        Write-Host 'Are you setting up a new mesh or provisioning a radio on an existing mesh?'
        Write-Host '1. Set up a new mesh'
        Write-Host '2. Provision a radio on an existing mesh'
        Write-Host '3. Cancel'
        switch (Read-Host 'Select mesh setup') {
            '1' { Ask-Questions; break }
            '2' {
                if ($profiles.Count -eq 0) {
                    Write-Host "No existing profiles in $MESH_PROFILE_DIR. Restore the original profile or choose a new mesh."
                    continue meshMenu
                }
                for ($i = 0; $i -lt $profiles.Count; $i++) { Write-Host "$($i + 1). $($profiles[$i].Label)" }
                $number = 0
                if (-not [int]::TryParse((Read-Host 'Select a mesh'), [ref]$number) -or
                    $number -lt 1 -or $number -gt $profiles.Count) { continue meshMenu }
                $profile = $profiles[$number - 1]
                Load-Config -ConfigFile $profile.Config
                if ($profile.Directory) {
                    $Script:MESH_PROFILE = $profile.Directory
                    $Script:MESH_CA_PASSWORD = Read-Host 'Mesh CA password' -AsSecureString
                    try {
                        $unlocked = Open-MeshRoot -Directory $Script:MESH_PROFILE -Password $Script:MESH_CA_PASSWORD
                        $unlocked.Root.Dispose()
                    } catch {
                        Write-Host ("Unable to unlock mesh CA: " + $_.Exception.Message) -ForegroundColor Red
                        $Script:MESH_CA_PASSWORD.Dispose()
                        $Script:MESH_CA_PASSWORD = $null
                        continue meshMenu
                    }
                    return $true
                }
                Write-Host 'This legacy profile has settings only. If a CA already exists, restore its mesh folder.'
                if ((Read-Host 'Initialize the first CA for this legacy mesh? (y/N)') -notmatch '^y$') { return $false }
                break
            }
            '3' { return $false }
            default { continue meshMenu }
        }
        Read-MeshOtsOptions
        $name = Read-Host 'Name for the mesh profile'
        $password = Read-Host 'Set a mesh CA password (at least 12 characters)' -AsSecureString
        $repeat = Read-Host 'Repeat mesh CA password' -AsSecureString
        try {
            if ([PSCredential]::new('mesh', $password).GetNetworkCredential().Password -cne
                [PSCredential]::new('mesh', $repeat).GetNetworkCredential().Password) {
                throw 'CA passwords do not match.'
            }
            Initialize-MeshProfile -Name $name -Password $password
        } finally { $repeat.Dispose() }
        return $true
    }
}

$Script:SshUsernameHelp = 'SSH username: use 1-32 lowercase letters, digits, underscores or hyphens; start with a letter or underscore. The names root and nobody are reserved.'
function Test-SshUsername {
    param([string]$Name)
    return ($Name -cmatch '\A[a-z_][a-z0-9_-]{0,31}\z' -and $Name -cnotin @('root', 'nobody'))
}

function Load-Config {
    param([string]$ConfigFile)
    Write-Host "Loading config from $ConfigFile..."
    # Reset for every load, including older files loaded after a custom user.
    $Script:RADIO_USER = 'radio'
    $Script:OTS_HOST = ''
    $Script:OTS_BUNDLE_HASH = ''

    Get-Content $ConfigFile | ForEach-Object {
        if ($_ -match '^([A-Z_]+)="(.*)"\s*$') {
            switch ($Matches[1]) {
                "EUD_CONNECTION"          { $Script:EUD_CONNECTION          = $Matches[2] }
                "LAN_AP_SSID"             { $Script:LAN_AP_SSID             = $Matches[2] }
                "LAN_AP_KEY"              { $Script:LAN_AP_KEY               = $Matches[2] }
                "MAX_EUDS_PER_NODE"       { $Script:MAX_EUDS_PER_NODE        = [int]$Matches[2] }
                "INSTALL_MEDIAMTX"        { $Script:INSTALL_MEDIAMTX         = $Matches[2] }
                "INSTALL_MUMBLE"          { $Script:INSTALL_MUMBLE            = $Matches[2] }
                "INSTALL_OTS"             { if ($Matches[2] -eq 'y') { $Script:OTS_HOST = 'tak.mesh.local' } }
                # Profiles saved before 0.589 have a bundle digest instead.
                "OTS_BUNDLE_HASH"         { if ($Matches[2]) { $Script:OTS_HOST = 'tak.mesh.local' } }
                # Absent from configs saved before voice existed; the defaults
                # at the top of the script stand in that case.
                "VOICE_ENABLED"           { $Script:VOICE_ENABLED             = $Matches[2] }
                "REGULATORY_DOMAIN"       { $Script:REGULATORY_DOMAIN        = $Matches[2] }
                "HALOW_REGULATORY_DOMAIN" { $Script:HALOW_REGULATORY_DOMAIN  = $Matches[2] }
                "MESH_SSID"               { $Script:MESH_SSID                = $Matches[2] }
                "MESH_SAE_KEY"            { $Script:MESH_SAE_KEY              = $Matches[2] }
                "LAN_CIDR_BLOCK"          { $Script:LAN_CIDR_BLOCK            = $Matches[2] }
                "AUTO_CHANNEL"            { $Script:AUTO_CHANNEL              = $Matches[2] }
                "RADIO_USER"              { $Script:RADIO_USER                = $Matches[2] }
                "RADIO_PW"                { $Script:RADIO_PW                  = $Matches[2] }
                "ADMIN_PW"                { $Script:ADMIN_PW                  = $Matches[2] }
                "AUTO_UPDATE"             { $Script:AUTO_UPDATE               = $Matches[2] }
            }
        }
    }

    if (-not $Script:HALOW_REGULATORY_DOMAIN) {
        $Script:HALOW_REGULATORY_DOMAIN = Get-HalowRegulatoryDomain -wifiDomain $Script:REGULATORY_DOMAIN
    }

    Write-Host "--- Loaded Configuration ---"
    Write-Host "  EUD Connection: $($Script:EUD_CONNECTION)"
    if ($Script:EUD_CONNECTION -eq "wireless" -or $Script:EUD_CONNECTION -eq "auto") {
        Write-Host "  LAN AP SSID: $($Script:LAN_AP_SSID)"
        Write-Host "  LAN AP Key: $($Script:LAN_AP_KEY)"
        Write-Host "  Max EUDs per node: $($Script:MAX_EUDS_PER_NODE)"
    }
    Write-Host "  Install MediaMTX: $($Script:INSTALL_MEDIAMTX)"
    Write-Host "  Install Mumble: $($Script:INSTALL_MUMBLE)"
    if ($Script:OTS_HOST) { Write-Host "  OpenTAKServer mesh endpoint: $($Script:OTS_HOST)" }
    Write-Host "  Mesh PTT voice: $($Script:VOICE_ENABLED)"
    Write-Host "  Regulatory Domain: $($Script:REGULATORY_DOMAIN)"
    Write-Host "  HaLow Regulatory Region: $($Script:HALOW_REGULATORY_DOMAIN)"
    Write-Host "  Mesh SSID: $($Script:MESH_SSID)"
    Write-Host "  Mesh SAE Key: $($Script:MESH_SAE_KEY)"
    Write-Host "  LAN CIDR Block: $($Script:LAN_CIDR_BLOCK)"
    Write-Host "  Auto Channel: $($Script:AUTO_CHANNEL)"
    if (-not (Test-SshUsername $Script:RADIO_USER)) { throw $Script:SshUsernameHelp }
    Write-Host "  SSH username: $($Script:RADIO_USER)"
    Write-Host "  SSH password: $($Script:RADIO_PW)"
    Write-Host "  Network admin password: $(if ($Script:ADMIN_PW) { $Script:ADMIN_PW } else { '(not set)' })"
    Write-Host "  Auto Update: $(if ($Script:AUTO_UPDATE) { $Script:AUTO_UPDATE } else { 'n' })"
    Write-Host "----------------------------"
}


# Image content builders and flash primitives
#
# Pure enough to be called twice, and callable from a host script. Everything
# that decides what lands on a card lives here so the console flow and the
# window front end cannot produce different images from the same answers.

# The one token list in this file. Both templates take the same set, so the
# two copies that used to sit inline in the Rock 3A and Raspberry Pi paths
# were an invitation to update one and not the other. Adding a flash-time
# setting still means the token in both templates and the substitution list in
# both flashers, as the provisioning README says - it is just one list here
# now instead of two.
# What the release manifest pins for the selected board: the install package
# and, when the release has one, the offline bundle.
function Get-ReleaseInstallAsset {
    if (-not $env:MANET_RELEASE_FILE) { throw 'Start the flasher through Flash a Radio.cmd.' }
    $release = Get-Content -LiteralPath $env:MANET_RELEASE_FILE -Raw | ConvertFrom-Json
    if ($release.schema -ne 1 -or $release.tag -notmatch '^v[0-9]+(?:\.[0-9]+)+$' -or $release.tag -ne ('v' + $release.version)) {
        throw 'Invalid MANET release manifest.'
    }
    $board = if ($Script:HARDWARE_MODEL -eq 'rpi4') { 'cm4' } else { $Script:HARDWARE_MODEL }
    if ($board -notin @('cm4', 'r3a', 'rpi5')) { throw 'Unknown board.' }
    $filename = "$board-install.tar.gz"
    $asset = $release.assets.$filename
    if ($asset.sha256 -notmatch '^[0-9a-f]{64}$') { throw 'Missing install checksum.' }
    $offlineName = "$board-offline.tar"
    $offline = $release.assets.$offlineName
    if ($offline -and $offline.sha256 -notmatch '^[0-9a-f]{64}$') { throw 'Invalid offline bundle checksum.' }
    $ots = $release.assets.$OTS_BUNDLE
    if ($ots -and ($ots.sha256 -notmatch '^[0-9a-f]{64}$' -or $release.ots_bundle.sums_sha256 -notmatch '^[0-9a-f]{64}$' -or
                   $release.ots_bundle.version -notmatch '^[A-Za-z0-9][A-Za-z0-9._+~-]*$')) {
        throw 'Invalid OpenTAKServer bundle checksum.'
    }
    $download = "https://github.com/very-srs/MANET/releases/download/$($release.tag)"
    return [pscustomobject]@{
        Version       = $release.version
        Name          = $filename
        Url           = "$download/$filename"
        Sha256        = $asset.sha256
        OfflineName   = $(if ($offline) { $offlineName } else { '' })
        OfflineUrl    = $(if ($offline) { "$download/$offlineName" } else { '' })
        OfflineSha256 = $(if ($offline) { $offline.sha256 } else { '' })
        OtsUrl        = $(if ($ots) { "$download/$OTS_BUNDLE" } else { '' })
        OtsSha256     = $(if ($ots) { $ots.sha256 } else { '' })
        OtsSumsSha256 = $(if ($ots) { $release.ots_bundle.sums_sha256 } else { '' })
        OtsVersion    = $(if ($ots) { $release.ots_bundle.version } else { '' })
    }
}

function Expand-ProvisioningTokens {
    param([string]$Content)

    if (-not (Test-SshUsername $Script:RADIO_USER)) { throw $Script:SshUsernameHelp }

    $install = Get-ReleaseInstallAsset
    # Empty unless this flash is offline. The template then ignores the card.
    $offlineToken = if ($Script:OFFLINE) { $install.OfflineSha256 } else { '' }
    # The radio cannot use the release's download in place of another bundle.
    $download = $Script:OTS_BUNDLE_HASH -eq $install.OtsSumsSha256
    $otsUrl = if ($download) { $install.OtsUrl } else { '' }
    $otsSha256 = if ($download) { $install.OtsSha256 } else { '' }

    return ($Content `
        -replace '__RELEASE_VERSION__',         $install.Version `
        -replace '__INSTALL_URL__',             $install.Url `
        -replace '__INSTALL_SHA256__',          $install.Sha256 `
        -replace '__OFFLINE_SHA256__',          $offlineToken `
        -replace '__OTS_URL__',                 $otsUrl `
        -replace '__OTS_SHA256__',              $otsSha256 `
        -replace '__HARDWARE_MODEL__',          $Script:HARDWARE_MODEL `
        -replace '__EUD_CONNECTION__',          $Script:EUD_CONNECTION `
        -replace '__LAN_AP_SSID__',             $Script:LAN_AP_SSID `
        -replace '__LAN_AP_KEY__',              $Script:LAN_AP_KEY `
        -replace '__MAX_EUDS_PER_NODE__',       $Script:MAX_EUDS_PER_NODE `
        -replace '__INSTALL_MEDIAMTX__',        $Script:INSTALL_MEDIAMTX `
        -replace '__INSTALL_MUMBLE__',          $Script:INSTALL_MUMBLE `
        -replace '__VOICE_ENABLED__',           $Script:VOICE_ENABLED `
        -replace '__MESH_SSID__',               $Script:MESH_SSID `
        -replace '__MESH_SAE_KEY__',            $Script:MESH_SAE_KEY `
        -replace '__LAN_CIDR_BLOCK__',          $Script:LAN_CIDR_BLOCK `
        -replace '__AUTO_CHANNEL__',            $Script:AUTO_CHANNEL `
        -replace '__RADIO_USER__',              $Script:RADIO_USER `
        -replace '__RADIO_PW__',                $Script:RADIO_PW `
        -replace '__REGULATORY_DOMAIN__',       $Script:REGULATORY_DOMAIN `
        -replace '__HALOW_REGULATORY_DOMAIN__', $Script:HALOW_REGULATORY_DOMAIN `
        -replace '__ADMIN_PW__',                $Script:ADMIN_PW `
        -replace '__AUTO_UPDATE__',             $Script:AUTO_UPDATE)
}

# Substitute, normalise, then embed the operator scripts. The order matters:
# operator scripts must not have their own __TOKEN__-looking text rewritten,
# and the anchor is matched line by line so CRLF has to go first.
function Build-ProvisioningScript {
    param([string]$TemplatePath)

    if (-not (Test-Path $TemplatePath)) {
        throw "Template file '$TemplatePath' not found."
    }
    if ($Script:MESH_PROFILE) { Select-OtsBundle }
    $content = [System.IO.File]::ReadAllText($TemplatePath)
    $content = Expand-ProvisioningTokens -Content $content
    $content = $content.Replace("`r`n", "`n")
    if ($Script:MESH_PROFILE) {
        $content = Add-MeshPkiBlock -Content $content -Directory $Script:MESH_PROFILE `
            -Password $Script:MESH_CA_PASSWORD -Fragment (Join-Path $ScriptDir 'mesh-pki-install.sh') `
            -BundleHash $Script:OTS_BUNDLE_HASH
    }
    return (Add-AdditionalScriptsBlock -Content $content)
}

function Read-MeshOtsOptions {
    $Script:OTS_HOST = ''
    if ((Read-Host 'Run OpenTAKServer on this mesh? (y/N)') -notmatch '^y$') {
        Write-Host "You can install it later from a radio's web admin page."
        return
    }
    $Script:OTS_HOST = 'tak.mesh.local'
    Write-Host 'Every radio gets OpenTAKServer, switched off. Start it on one radio later, in its web admin page.'
}

# Find or download one release file and check its digest. A run from an
# offline kit takes it from the kit and never downloads. Throws when no
# verified copy can be had.
function Get-ReleaseFile {
    param([string]$Name, [string]$Url, [string]$Sha256)
    if ($env:MANET_KIT_DIR) {
        $file = Join-Path $env:MANET_KIT_DIR $Name
        if (-not (Test-Path -LiteralPath $file) -or
            (Get-FileHash -LiteralPath $file -Algorithm SHA256).Hash -ne $Sha256) {
            throw "$Name in the offline kit is missing or damaged. Make the kit again."
        }
        return $file
    }
    $file = Join-Path $OFFLINE_FILE_DIR $Name
    if ((Test-Path -LiteralPath $file) -and
        (Get-FileHash -LiteralPath $file -Algorithm SHA256).Hash -eq $Sha256) {
        return $file
    }
    New-Item -ItemType Directory -Path $OFFLINE_FILE_DIR -Force | Out-Null
    $partial = "$file.partial"
    Write-Host "Downloading $Name..."
    # The progress bar slows Windows PowerShell 5.1 downloads many times over.
    $ProgressPreference = 'SilentlyContinue'
    try {
        [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
        Invoke-WebRequest -Uri $Url -OutFile $partial -UseBasicParsing
    } catch {
        Remove-Item -LiteralPath $partial -Force -ErrorAction SilentlyContinue
        throw "Could not download ${Url}: $($_.Exception.Message)"
    }
    if ((Get-FileHash -LiteralPath $partial -Algorithm SHA256).Hash -ne $Sha256) {
        Remove-Item -LiteralPath $partial -Force -ErrorAction SilentlyContinue
        throw "The downloaded $Name does not match the release checksum."
    }
    Move-Item -LiteralPath $partial -Destination $file -Force
    return $file
}

# The install package and offline bundle every offline card carries, each as
# a Path and its Sha256. Sets $Script:OFFLINE_FILES and throws when either
# cannot be had.
function Get-OfflineFiles {
    if ($Script:HARDWARE_MODEL -notin @('cm4', 'rpi4')) {
        throw 'Offline setup is available for the Compute Module 4 and Raspberry Pi 4B only.'
    }
    $install = Get-ReleaseInstallAsset
    if (-not $install.OfflineName) { throw "Release $($install.Version) has no offline bundle for this board." }
    $Script:OFFLINE_FILES = @(
        [pscustomobject]@{ Path = (Get-ReleaseFile $install.Name $install.Url $install.Sha256); Sha256 = $install.Sha256 },
        [pscustomobject]@{ Path = (Get-ReleaseFile $install.OfflineName $install.OfflineUrl $install.OfflineSha256); Sha256 = $install.OfflineSha256 })
    # Before the first-boot script is built: the radio's certificates name the
    # digest of the OTS bundle the card carries.
    Select-OtsBundle
    return $Script:OFFLINE_FILES
}

# Offline setup copies files onto the card after the imager finishes, which
# only works with an imager that can leave the card attached.
function Assert-ImagerKeepsCard {
    if (@(Get-RpiImagerExtraArgs $Script:RPI_IMAGER_PATH).Count -eq 0) {
        $source = if ($env:MANET_KIT_DIR) { 'Install the one in the offline kit''s tools folder' }
                  else { 'Install the current one from https://www.raspberrypi.com/software/' }
        throw ('Offline setup needs Raspberry Pi Imager 1.9 or later. This one ejects the card ' +
               "before the offline files can be copied onto it. $source, then run this again.")
    }
}

# rpi-imager ejects the card when it finishes, which on Windows takes it off
# the bus before the install package can be copied on. 1.9 and later take
# --disable-eject. Older builds refuse the whole run over an unknown option,
# so the flag goes only to a build known to be 1.9 or later. Only 2.x ships
# rpi-imager-cli.cmd, so a .cmd counts as new enough unless the program beside
# it says otherwise.
function Get-RpiImagerExtraArgs {
    param([string]$ImagerPath)
    if (-not $ImagerPath) { return @() }
    $exe = $ImagerPath
    if ([System.IO.Path]::GetExtension($ImagerPath) -in @('.cmd', '.bat')) {
        $exe = Join-Path (Split-Path -Parent $ImagerPath) 'rpi-imager.exe'
        if (-not (Test-Path -LiteralPath $exe)) { return @('--disable-eject') }
    }
    $version = [version]'0.0'
    try {
        $info = (Get-Item -LiteralPath $exe).VersionInfo
        $version = New-Object Version($info.FileMajorPart, $info.FileMinorPart)
    } catch { }
    if ($version -ge [version]'1.9') { return @('--disable-eject') }
    return @()
}

# Copy files to the boot partition of a card rpi-imager has just written. Each
# file has a Path and the Sha256 its copy on the card must match. Windows does
# not always give that partition a drive letter, so one is added for the copy
# and taken away after. Either every file lands or none is left behind.
# Returns '' on success, otherwise the reason.
function Copy-FilesToCard {
    param([int]$DiskNumber, [object[]]$Files)

    $partition = $null
    for ($t = 0; $t -lt 15 -and -not $partition; $t++) {
        try { Update-HostStorageCache -ErrorAction SilentlyContinue } catch { }
        $partition = Get-Partition -DiskNumber $DiskNumber -ErrorAction SilentlyContinue |
                     Sort-Object PartitionNumber | Select-Object -First 1
        if (-not $partition) { Start-Sleep -Seconds 1 }
    }
    if (-not $partition) { return 'the card was ejected before the copy' }

    $number = $partition.PartitionNumber
    $added  = $false
    $letter = $null
    try {
        if (-not $partition.DriveLetter -or $partition.DriveLetter -eq "`0") {
            Add-PartitionAccessPath -DiskNumber $DiskNumber -PartitionNumber $number -AssignDriveLetter -ErrorAction Stop
            $added = $true
            Start-Sleep -Seconds 2
            $partition = Get-Partition -DiskNumber $DiskNumber -PartitionNumber $number
        }
        if (-not $partition.DriveLetter -or $partition.DriveLetter -eq "`0") {
            return 'Windows did not give the boot partition a drive letter'
        }
        $letter = $partition.DriveLetter
        $volume = Get-Volume -DriveLetter $letter -ErrorAction Stop
        if ($volume.FileSystem -notmatch '^FAT') {
            return "the first partition is $($volume.FileSystem), not the boot partition"
        }
        # Room for the files, plus the kernel files first boot adds beside them.
        $need = 32MB
        foreach ($file in $Files) { $need += (Get-Item -LiteralPath $file.Path).Length }
        if ($volume.SizeRemaining -lt $need) {
            return 'the boot partition has too little free space'
        }
        foreach ($file in $Files) {
            $name = Split-Path -Leaf $file.Path
            Copy-Item -LiteralPath $file.Path -Destination "${letter}:\$name.partial" -Force -ErrorAction Stop
            Move-Item -LiteralPath "${letter}:\$name.partial" -Destination "${letter}:\$name" -Force -ErrorAction Stop
            # Catches a source replaced since it was checked, such as by
            # another flasher sharing packages\.
            if ((Get-FileHash -LiteralPath "${letter}:\$name" -Algorithm SHA256).Hash -ne $file.Sha256) {
                throw "$name on the card does not match the release checksum"
            }
        }
        Write-VolumeCache -DriveLetter $letter -ErrorAction SilentlyContinue
        return ''
    } catch {
        if ($letter) {
            foreach ($file in $Files) {
                $name = Split-Path -Leaf $file.Path
                Remove-Item -LiteralPath "${letter}:\$name.partial", "${letter}:\$name" -Force -ErrorAction SilentlyContinue
            }
        }
        return $_.Exception.Message
    } finally {
        if ($added -and $letter) {
            Remove-PartitionAccessPath -DiskNumber $DiskNumber -PartitionNumber $number `
                -AccessPath "${letter}:\" -ErrorAction SilentlyContinue
        }
    }
}

# --- OpenTAKServer on an offline card ---------------------------------------
# The release carries the OTS bundle (about 500 MB). An ordinary flash has the
# radio download it at first boot. It does not fit in the boot partition, and
# Windows cannot write the root filesystem, so an offline flash puts the
# bundle in a FAT32 partition labelled MANET_OTS at the end of the card. First
# boot grows root up to it, installs OTS from it, then deletes it and grows
# root to the end of the card. See "card root growth" in firstrun.sh.template.
# An offline flash takes the bundle from the folder MANET_OTS_BUNDLE names,
# from ots-bundle in the offline kit, or downloads the release's once and keeps
# it unpacked in the packages folder.
$OTS_BUNDLE = 'manet-ots-arm64.tar'
$Script:OtsBundleFetched = ''
$Script:OtsBundleChecked = ''
# Root keeps at least 8 GiB in front of the partition: the system, MANET, and
# the 3 GiB the OTS installer asks for.
$OTS_ROOT_MIN_BYTES = 8GB
# The pinned Raspberry Pi OS image starts root at 520 MiB.
$PI_OS_ROOT_START_BYTES = 520MB

function Get-OtsBundleDir {
    if ($env:MANET_OTS_BUNDLE) { return $env:MANET_OTS_BUNDLE }
    return $Script:OtsBundleFetched
}

# Download the release's bundle and unpack it, unless it is already there.
function Get-ReleaseOtsBundle {
    param($Install)
    if ($env:MANET_KIT_DIR) {
        # A kit folder used for several releases can hold an older bundle.
        $dir = Join-Path $env:MANET_KIT_DIR 'ots-bundle'
        $sums = Join-Path $dir 'SHA256SUMS'
        if (-not (Test-Path -LiteralPath $sums) -or (Get-FileHash -LiteralPath $sums -Algorithm SHA256).Hash -ne $Install.OtsSumsSha256) {
            throw "The offline kit does not hold the OpenTAKServer bundle of release $($Install.Version). Make the kit again."
        }
        $Script:OtsBundleFetched = $dir
        return
    }
    $dir = Join-Path $OFFLINE_FILE_DIR 'ots-bundle'
    $sums = Join-Path $dir 'SHA256SUMS'
    $Script:OtsBundleFetched = $dir
    if ((Test-Path -LiteralPath $sums) -and (Get-FileHash -LiteralPath $sums -Algorithm SHA256).Hash -eq $Install.OtsSumsSha256) {
        try { Assert-OtsBundle; return } catch { Write-Host $_.Exception.Message }
    }
    $archive = Get-ReleaseFile $OTS_BUNDLE $Install.OtsUrl $Install.OtsSha256
    Write-Host 'Unpacking the OpenTAKServer bundle...'
    if (Test-Path -LiteralPath $dir) { Remove-Item -LiteralPath $dir -Recurse -Force }
    $null = New-Item -ItemType Directory -Path $dir -Force
    & tar -x -f $archive -C $dir
    if ($LASTEXITCODE -ne 0) { throw 'Could not unpack the OpenTAKServer bundle.' }
    Remove-Item -LiteralPath $archive -Force
}

# Set OTS_BUNDLE_HASH, which the radio's certificates name, for the bundle this
# radio gets. An offline flash also gathers and checks that bundle.
function Select-OtsBundle {
    $Script:OTS_BUNDLE_HASH = ''
    if (-not $Script:OTS_HOST) { return }
    if (-not ($Script:OFFLINE -and (Get-OtsBundleDir))) {
        $install = Get-ReleaseInstallAsset
        if (-not $install.OtsUrl) {
            throw "Release $($install.Version) does not include OpenTAKServer. Use a newer release, or answer no to it."
        }
        if (-not $Script:OFFLINE) {
            $Script:OTS_BUNDLE_HASH = $install.OtsSumsSha256
            return
        }
        Get-ReleaseOtsBundle $install
    }
    Assert-OtsBundle
}

# The files SHA256SUMS lists, with their digests.
function Get-OtsBundleFiles {
    param([string]$Dir)
    $files = @()
    foreach ($line in [IO.File]::ReadAllLines((Join-Path $Dir 'SHA256SUMS'))) {
        if ($line -notmatch '^([0-9a-fA-F]{64}) [ *]([A-Za-z0-9_.~%/+-]+)$' -or $Matches[2] -match '(^|/)\.\.(/|$)') {
            throw 'The OTS bundle''s SHA256SUMS is damaged. Build or copy the bundle again.'
        }
        $files += [pscustomobject]@{ Name = $Matches[2]; Sha256 = $Matches[1] }
    }
    if (-not $files) { throw 'The OTS bundle''s SHA256SUMS is empty.' }
    foreach ($required in @('VERSION', 'images.tar.gz', 'debs/Packages')) {
        if ($required -cnotin $files.Name) { throw "The OTS bundle's SHA256SUMS does not list $required." }
    }
    return $files
}

# Check the bundle once per run and set OTS_BUNDLE_HASH to its digest, the
# SHA-256 of its SHA256SUMS, which the radio checks again before installing.
# The radio's certificates name that digest. Throws when the bundle is
# missing or damaged.
function Assert-OtsBundle {
    if ($Script:OtsBundleChecked) { $Script:OTS_BUNDLE_HASH = $Script:OtsBundleChecked; return }
    $dir = Get-OtsBundleDir
    if (-not $dir -or -not (Test-Path -LiteralPath (Join-Path $dir 'SHA256SUMS') -PathType Leaf)) {
        throw ('Offline setup with OpenTAKServer needs an OTS bundle with SHA256SUMS, in the kit''s ots-bundle ' +
               'folder or the folder MANET_OTS_BUNDLE names.')
    }
    Write-Host "Checking the OTS bundle in $dir..."
    foreach ($file in (Get-OtsBundleFiles $dir)) {
        $path = Join-Path $dir ($file.Name -replace '/', '\')
        if (-not (Test-Path -LiteralPath $path) -or (Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash -ne $file.Sha256) {
            throw "The OTS bundle in $dir is damaged: $($file.Name). Build or copy it again."
        }
    }
    # Latin-1 keeps every byte, so a byte order mark is refused here as on the radio.
    $version = [Text.Encoding]::GetEncoding(28591).GetString([IO.File]::ReadAllBytes((Join-Path $dir 'VERSION'))).TrimEnd("`n")
    if ($version -cnotmatch '\A[A-Za-z0-9][A-Za-z0-9._+~-]*:arm64\z') {
        throw "The OTS bundle's VERSION must have the form <version>:arm64."
    }
    # The installer on the radio takes only the version it was made for.
    $release = Get-ReleaseInstallAsset
    if ($release.OtsVersion -and $version -cne "$($release.OtsVersion):arm64") {
        throw "The OTS bundle in $dir is version $($version -replace ':arm64$', ''). MANET $($release.Version) needs $($release.OtsVersion)."
    }
    $Script:OtsBundleChecked = (Get-FileHash -LiteralPath (Join-Path $dir 'SHA256SUMS') -Algorithm SHA256).Hash.ToLowerInvariant()
    $Script:OTS_BUNDLE_HASH = $Script:OtsBundleChecked
}

function Get-OtsPartitionSize {
    param([string]$Dir, [object[]]$Files)
    $bytes = (Get-Item -LiteralPath (Join-Path $Dir 'SHA256SUMS') -ErrorAction Stop).Length
    foreach ($file in $Files) {
        $bytes += (Get-Item -LiteralPath (Join-Path $Dir ($file.Name -replace '/', '\')) -ErrorAction Stop).Length
    }
    # FAT32 overhead and cluster slack, rounded up to whole MiB.
    return [int64][math]::Ceiling(($bytes + [math]::Floor($bytes / 20) + 32MB) / 1MB) * 1MB
}

function Assert-OtsCardSize {
    param([int]$DiskNumber)
    $dir = Get-OtsBundleDir
    $size = Get-OtsPartitionSize $dir (Get-OtsBundleFiles $dir)
    $disk = Get-Disk -Number $DiskNumber -ErrorAction Stop
    if ($disk.Size -lt ($PI_OS_ROOT_START_BYTES + $OTS_ROOT_MIN_BYTES + $size)) {
        throw 'The card is too small for OpenTAKServer. Use one of 16 GB or more.'
    }
}

# Add the MANET_OTS partition to a card rpi-imager has just written and copy
# the checked bundle onto it. On failure the partition is deleted again.
# Returns '' on success, otherwise the reason.
function Add-OtsPartition {
    param([int]$DiskNumber)

    $partition = $null
    try {
        $dir = Get-OtsBundleDir
        $files = @(Get-OtsBundleFiles $dir)
        $size = Get-OtsPartitionSize $dir $files
        $files += [pscustomobject]@{ Name = 'SHA256SUMS'; Sha256 = $Script:OtsBundleChecked }

        $disk = Get-Disk -Number $DiskNumber -ErrorAction Stop
        $partitions = @(Get-Partition -DiskNumber $DiskNumber -ErrorAction Stop)
        if (($partitions.PartitionNumber | Sort-Object) -join ',' -ne '1,2') {
            return 'the imaged card must have exactly two partitions, boot and root, before MANET_OTS can be added'
        }
        $root = $partitions | Where-Object PartitionNumber -eq 2
        $offset = [int64][math]::Floor(($disk.Size - $size) / 1MB) * 1MB
        if ($offset - $root.Offset -lt $OTS_ROOT_MIN_BYTES) {
            return 'the card is too small for OpenTAKServer. Use one of 16 GB or more'
        }

        Write-Host 'Adding the OpenTAKServer bundle to the card...'
        $partition = New-Partition -DiskNumber $DiskNumber -Offset $offset -Size $size -MbrType FAT32 -ErrorAction Stop
        $null = Format-Volume -Partition $partition -FileSystem FAT32 -NewFileSystemLabel 'MANET_OTS' `
            -Confirm:$false -Force -ErrorAction Stop
        $letter = (Get-Partition -DiskNumber $DiskNumber -PartitionNumber $partition.PartitionNumber -ErrorAction Stop).DriveLetter
        $added = -not $letter -or $letter -eq "`0"
        if ($added) {
            Add-PartitionAccessPath -DiskNumber $DiskNumber -PartitionNumber $partition.PartitionNumber `
                -AssignDriveLetter -ErrorAction Stop
            Start-Sleep -Seconds 2
            $letter = (Get-Partition -DiskNumber $DiskNumber -PartitionNumber $partition.PartitionNumber -ErrorAction Stop).DriveLetter
            if (-not $letter -or $letter -eq "`0") { throw 'Windows did not give the MANET_OTS partition a drive letter' }
        }
        foreach ($file in $files) {
            $relative = $file.Name -replace '/', '\'
            $target = "${letter}:\$relative"
            $null = New-Item -ItemType Directory -Force -Path (Split-Path -Parent $target) -ErrorAction Stop
            Copy-Item -LiteralPath (Join-Path $dir $relative) -Destination $target -Force -ErrorAction Stop
        }
        Write-VolumeCache -DriveLetter $letter -ErrorAction SilentlyContinue
        foreach ($file in $files) {
            if ((Get-FileHash -LiteralPath "${letter}:\$($file.Name -replace '/', '\')" -Algorithm SHA256 -ErrorAction Stop).Hash -ne $file.Sha256) {
                throw "$($file.Name) on the card does not match the OTS bundle"
            }
        }
        if ($added) {
            Remove-PartitionAccessPath -DiskNumber $DiskNumber -PartitionNumber $partition.PartitionNumber `
                -AccessPath "${letter}:\" -ErrorAction Stop
        }
        return ''
    } catch {
        $problem = $_.Exception.Message
        if ($partition) {
            try {
                Remove-Partition -DiskNumber $DiskNumber -PartitionNumber $partition.PartitionNumber `
                    -Confirm:$false -ErrorAction Stop
            } catch {
                $problem += ". Could not remove the MANET_OTS partition: $($_.Exception.Message)"
            }
        }
        return $problem
    }
}

# Everything an offline card gets after rpi-imager: the offline files, and the
# OTS bundle when the mesh runs OpenTAKServer. Returns '' or the reason.
function Copy-OfflineToCard {
    param([int]$DiskNumber)
    $problem = Copy-FilesToCard -DiskNumber $DiskNumber -Files $Script:OFFLINE_FILES
    if (-not $problem -and $Script:OTS_HOST) { $problem = Add-OtsPartition -DiskNumber $DiskNumber }
    return $problem
}

# One card, one rpi-imager run. Returns a result rather than printing a verdict
# so a caller with a window can show it its own way. Dropping a bad remembered
# path stays here: it must happen however the flash was started.
function Invoke-RpiImagerFlash {
    param([int]$DiskNumber, [string]$ScriptPath)

    if ($Script:OFFLINE -and $Script:OTS_HOST) {
        try { Assert-OtsCardSize -DiskNumber $DiskNumber }
        catch { return [pscustomobject]@{ Ok = $false; Error = $_.Exception.Message } }
    }

    $targetDrive = "\\.\PhysicalDrive$DiskNumber"
    $imagerArgs  = @('--cli')
    if ($Script:OFFLINE) { $imagerArgs += @(Get-RpiImagerExtraArgs $Script:RPI_IMAGER_PATH) }
    $imagerArgs += @($OS_IMAGE_URL, $targetDrive, '--first-run-script', $ScriptPath)

    try {
        & $Script:RPI_IMAGER_PATH @imagerArgs
        if ($LASTEXITCODE -ne 0) {
            Remove-CachedToolPath -Key 'rpi-imager' -Reason "it did not flash the card"
            return [pscustomobject]@{ Ok = $false; Error = "exited with code $LASTEXITCODE" }
        }
    } catch {
        # Could not be executed at all - the surest sign the path is wrong.
        Remove-CachedToolPath -Key 'rpi-imager' -Reason "it could not be run"
        return [pscustomobject]@{ Ok = $false; Error = "could not be run: $($_.Exception.Message)" }
    }

    return [pscustomobject]@{ Ok = $true; Error = "" }
}

# Raw sector write, used by the Rock 3A path. OnProgress is handed a percentage
# so a window can drive a progress bar; without one it falls back to
# Write-Progress, which is what the console flow has always shown.
function Write-RawImageToDisk {
    param(
        [string]      $ImagePath,
        [int]         $DiskNumber,
        [scriptblock] $OnProgress
    )

    $bufferSize = 4MB
    $buffer     = New-Object byte[] $bufferSize
    $physDrive  = "\\.\PhysicalDrive$DiskNumber"

    $src  = [System.IO.File]::OpenRead($ImagePath)
    $dest = [System.IO.File]::Open($physDrive, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Write, [System.IO.FileShare]::None)
    try {
        $totalBytes = $src.Length
        $written    = 0
        $lastPct    = -1
        while (($read = $src.Read($buffer, 0, $buffer.Length)) -gt 0) {
            $dest.Write($buffer, 0, $read)
            $written += $read
            $pct = [math]::Round(($written / $totalBytes) * 100, 1)
            if ($pct -ne $lastPct) {
                $lastPct = $pct
                if ($OnProgress) { & $OnProgress $pct }
                else { Write-Progress -Activity "Flashing" -Status "$pct% complete" -PercentComplete $pct }
            }
        }
        $dest.Flush()
    } finally {
        $src.Close()
        $dest.Close()
        if (-not $OnProgress) { Write-Progress -Activity "Flashing" -Completed }
    }
}

# Populate an unprovisioned Rock 3A root filesystem without touching a disk.
function Initialize-Rock3aSshAccount {
    param([string]$RootPath, [string]$PasswordHash)
    if (-not (Test-SshUsername $Script:RADIO_USER)) { throw $Script:SshUsernameHelp }
    $radioUser = $Script:RADIO_USER
    $radioHash = $PasswordHash
    # Refuse collisions with image accounts before changing login files.
    foreach ($accountFile in @('passwd', 'group')) {
        foreach ($line in [IO.File]::ReadAllLines((Join-Path $rootPath "etc\$accountFile"))) {
            $fields = $line -split ':'
            if ($fields[0] -ceq $radioUser -or ($fields.Count -gt 2 -and $fields[2] -eq '1000')) {
                throw "The image already contains the SSH account name or UID/GID 1000."
            }
        }
    }
    $passwdPath    = Join-Path $rootPath "etc\passwd"
    $passwdContent = [System.IO.File]::ReadAllText($passwdPath)
    if ($passwdContent -notmatch "(?m)^${radioUser}:") {
        [System.IO.File]::WriteAllText($passwdPath, ($passwdContent.TrimEnd() + "`n${radioUser}:x:1000:1000:${radioUser}:/home/${radioUser}:/bin/bash`n").Replace("`r`n", "`n"))
    }

    # Done line by line. The old one-liner anchored its ",radio" tidy-up to
    # the end of the *string*, so a memberless sudo line anywhere but the
    # last line of the file was left as "sudo:x:27:,radio" - an empty member
    # name - and the ",," collapse was a blind replace over the whole file.
    $groupPath  = Join-Path $rootPath "etc\group"
    $groupLines = @(([System.IO.File]::ReadAllText($groupPath).Replace("`r`n", "`n")).TrimEnd("`n") -split "`n")

    if (-not ($groupLines -match "^${radioUser}:")) {
        $groupLines += "${radioUser}:x:1000:"
    }

    $groupLines = @($groupLines | ForEach-Object {
        if ($_ -match '^(sudo:[^:]*:[0-9]+:)(.*)$') {
            $prefix  = $Matches[1]
            $members = @($Matches[2] -split ',' | Where-Object { $_ -ne '' })
            if ($members -notcontains $radioUser) { $members += $radioUser }
            "$prefix$($members -join ',')"
        } else {
            $_
        }
    })

    [System.IO.File]::WriteAllText($groupPath, (($groupLines -join "`n") + "`n"))

    $shadowPath    = Join-Path $rootPath "etc\shadow"
    $shadowContent = [System.IO.File]::ReadAllText($shadowPath)
    if ($shadowContent -notmatch "(?m)^${radioUser}:") {
        $shadowContent = $shadowContent.TrimEnd() + "`n${radioUser}:${radioHash}:19700:0:99999:7:::`n"
        [System.IO.File]::WriteAllText($shadowPath, $shadowContent.Replace("`r`n", "`n"))
    }

    $sudoersDir = Join-Path $rootPath "etc\sudoers.d"
    if (-not (Test-Path $sudoersDir)) { New-Item -ItemType Directory -Path $sudoersDir | Out-Null }
    [System.IO.File]::WriteAllText((Join-Path $sudoersDir "manet-login"), "$radioUser ALL=(ALL) NOPASSWD: ALL`n")

    $radioHome = Join-Path $rootPath "home\$radioUser"
    if (-not (Test-Path $radioHome)) { New-Item -ItemType Directory -Path $radioHome | Out-Null }

}

# Copy the Armbian image, mount its ext4 root through Ext2Fsd, install the
# provisioning script and unit, and hand back the path to the
# customised copy. The caller writes it to one card and deletes it. Throws rather than exiting so a window can
# report the failure and stay open.
function New-Rock3aCustomImage {
    if (-not (Test-SshUsername $Script:RADIO_USER)) { throw $Script:SshUsernameHelp }
    $radioUser = $Script:RADIO_USER
    $tempImage = [System.IO.Path]::GetTempFileName() -replace '\.tmp$', '.img'
    Write-Host "Creating temporary copy of $($Script:ARMBIAN_IMAGE)..."
    Copy-Item $Script:ARMBIAN_IMAGE $tempImage

    try {
        Write-Host "Mounting image as virtual disk..."
        $vdisk = Mount-DiskImage -ImagePath $tempImage -PassThru
        Start-Sleep -Seconds 3
        $disk = Get-Disk | Where-Object { $_.Location -eq $tempImage }
        if (-not $disk) { throw "Could not find mounted virtual disk." }

        $partition = Get-Partition -DiskNumber $disk.Number | Where-Object { $_.PartitionNumber -eq 1 }
        if (-not $partition) { throw "Could not find root partition (partition 1) on mounted image." }

        if (-not $partition.DriveLetter -or $partition.DriveLetter -eq "`0") {
            Add-PartitionAccessPath -DiskNumber $disk.Number -PartitionNumber 1 -AssignDriveLetter
            Start-Sleep -Seconds 3
            $partition = Get-Partition -DiskNumber $disk.Number -PartitionNumber 1
        }

        $driveLetter = $partition.DriveLetter
        if (-not $driveLetter -or $driveLetter -eq "`0") {
            throw "Failed to assign a drive letter to the root partition."
        }

        $rootPath = "${driveLetter}:"
        Write-Host "Root partition mounted at: $rootPath" -ForegroundColor Green

        if (-not (Test-Path (Join-Path $rootPath "etc"))) {
            throw "Cannot access /etc on mounted partition. Ext2Fsd may not be working correctly."
        }

        Write-Host "Removing .not_logged_in_yet to bypass interactive setup..."
        $notLoggedIn = Join-Path $rootPath "root\.not_logged_in_yet"
        if (Test-Path $notLoggedIn) { Remove-Item $notLoggedIn -Force }

        Write-Host "Generating password hash..."
        $radioHash = Get-LinuxPasswordHash -password $Script:RADIO_PW
        if (-not $radioHash) {
            Write-Host ""
            Write-Host "  WARNING: Could not generate password hash." -ForegroundColor Yellow
            Write-Host "         openssl and WSL were both unavailable."
            Write-Host "         The SSH user '$radioUser' will be created with a locked password."
            Write-Host "         You will need to set it manually after first boot:"
            Write-Host "         (log in as root with password '1234', then: passwd $radioUser)"
            $radioHash = "!"
        }
        $Script:R3A_RADIO_HASH = $radioHash

        Write-Host "Creating SSH user '$radioUser'..."

        Initialize-Rock3aSshAccount -RootPath $rootPath -PasswordHash $radioHash

        Write-Host "Installing provisioning script from template..."
        $provisionScript = Build-ProvisioningScript -TemplatePath $ROCK3A_TEMPLATE

        # The ext4 driver controls file modes. Keep the staged private key
        # under Armbian's root-only home and let Bash open the script.
        [System.IO.File]::WriteAllText((Join-Path $rootPath "root\provision-mesh.sh"), $provisionScript)

        Write-Host "Creating mesh-provision systemd service..."
        $serviceContent = @"
[Unit]
Description=Mesh Network First Boot Provisioning
ConditionPathExists=/root/.mesh-not-provisioned
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=/bin/bash /root/provision-mesh.sh
ExecStartPost=/bin/rm -f /root/.mesh-not-provisioned
RemainAfterExit=yes
StandardOutput=journal+console
StandardError=journal+console

[Install]
WantedBy=multi-user.target
"@
        $systemdDir = Join-Path $rootPath "etc\systemd\system"
        if (-not (Test-Path $systemdDir)) { New-Item -ItemType Directory -Path $systemdDir | Out-Null }
        [System.IO.File]::WriteAllText((Join-Path $systemdDir "mesh-provision.service"), $serviceContent.Replace("`r`n", "`n"))

        Write-Host "Creating provisioning trigger flag..."
        [System.IO.File]::WriteAllText((Join-Path $rootPath "root\.mesh-not-provisioned"), "")

        $wantsDir = Join-Path $systemdDir "multi-user.target.wants"
        if (-not (Test-Path $wantsDir)) { New-Item -ItemType Directory -Path $wantsDir | Out-Null }
        Copy-Item (Join-Path $systemdDir "mesh-provision.service") (Join-Path $wantsDir "mesh-provision.service")

        Write-Host "Unmounting image..."
        Dismount-DiskImage -ImagePath $tempImage | Out-Null
        Start-Sleep -Seconds 2

        return $tempImage

    } catch {
        try { Dismount-DiskImage -ImagePath $tempImage -ErrorAction SilentlyContinue | Out-Null } catch { }
        if (Test-Path $tempImage) { Remove-Item $tempImage -Force -ErrorAction SilentlyContinue }
        throw
    }
}


# Main Script
#
# Everything below is the console flow. It is a function so that a host script
# can dot-source this file with -NoRun and drive the pieces itself; nothing
# here is called when it does.

function Invoke-Main {

    $currentPrincipal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
    if (-not $currentPrincipal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        Write-Host "ERROR: This script must be run as Administrator!" -ForegroundColor Red
        Write-Host "Right-click PowerShell and select 'Run as Administrator'"
        exit 1
    }

    Write-Host "Script directory: $ScriptDir"

    if (-not (Select-MeshProfileConsole)) { return }
    Select-HardwareAndTargetDevice

    # Offline bundles are built for the CM4's Raspberry Pi OS image only.
    if ($Script:OFFLINE -and $Script:HARDWARE_MODEL -notin @('cm4', 'rpi4')) {
        Write-Host "ERROR: Offline setup is available for the Compute Module 4 and Raspberry Pi 4B only." -ForegroundColor Red
        exit 1
    }

    if (-not (Test-Path $TEMPLATE_FILE)) {
        Write-Host "ERROR: Template file '$TEMPLATE_FILE' not found." -ForegroundColor Red
        exit 1
    }
    if ($Script:HARDWARE_MODEL -eq "r3a" -and -not (Test-Path $ROCK3A_TEMPLATE)) {
        Write-Host "ERROR: Rock 3A template '$ROCK3A_TEMPLATE' not found." -ForegroundColor Red
        exit 1
    }

    # Validate operator setup scripts before anything is written to any card: a
    # bad script here is a wasted flash, and the operator should find out while
    # the card is still safely in their hand.
    Test-AdditionalScripts

    if ($Script:HARDWARE_MODEL -eq "r3a") {
        $imageOk = Get-ArmbianImage
        if (-not $imageOk) {
            Write-Host "ERROR: Could not obtain Armbian image." -ForegroundColor Red
            exit 1
        }
    }

    if ($Script:OFFLINE) {
        Write-Host "Offline setup: each card gets the install package and the offline bundle."
        try {
            Assert-ImagerKeepsCard
            [void](Get-OfflineFiles)
        } catch {
            Write-Host "ERROR: $($_.Exception.Message)" -ForegroundColor Red
            exit 1
        }
    }

    # Rock 3A Flashing Path

    if ($Script:HARDWARE_MODEL -eq "r3a") {

        Write-Host ""
        Write-Host "Checking for ext4 filesystem driver (Ext2Fsd)..."
        if (-not (Test-Ext4Driver)) {
            Write-Host ""
            Write-Host "ERROR: Ext2Fsd service not found or not running." -ForegroundColor Red
            Write-Host ""
            Write-Host "To flash Rock 3A images on Windows you need Ext2Fsd installed."
            Write-Host "Download from: https://sourceforge.net/projects/ext2fsd/"
            Write-Host ""
            Write-Host "After installing:"
            Write-Host "  1. Run 'Ext2 Volume Manager' from the Start Menu"
            Write-Host "  2. Go to Tools -> Service Management -> Start"
            Write-Host "  3. Re-run this script"
            Write-Host ""

            $installer = Get-ChildItem -Path $ScriptDir -Filter "Ext2Fsd*.exe" -ErrorAction SilentlyContinue | Select-Object -First 1
            if ($installer) {
                Write-Host "Found installer: $($installer.Name)" -ForegroundColor Green
                $run = Read-Host "Run the installer now? (y/N)"
                if ($run -match "^[Yy]") {
                    Write-Host "Launching installer. Please complete it and then re-run this script."
                    Start-Process $installer.FullName -Wait
                }
            }
            exit 1
        }
        Write-Host "Ext2Fsd service is running." -ForegroundColor Green

        $r3aFlashCount = 0
        $r3aKeepFlashing = $true
        while ($r3aKeepFlashing) {
            if ($r3aFlashCount -gt 0) {
                Write-Host ""
                Read-Host "Insert the next SD card and then press Enter"
                Write-Host "Select the target device."
                $picked2 = Select-TargetDiskConsole -LastChoiceLabel "Done (stop flashing)"
                if ($null -eq $picked2) { break }
                $Script:TARGET_DEVICE = $picked2
            }

            Confirm-Flash -DiskNumber $Script:TARGET_DEVICE

            $tempImage = $null
            try {
                $tempImage = New-Rock3aCustomImage
                Write-Host "Wiping target disk..."
                Clear-Disk -Number $Script:TARGET_DEVICE -RemoveData -Confirm:$false -ErrorAction SilentlyContinue
                Write-Host "Flashing image to Disk $($Script:TARGET_DEVICE)..."
                Write-RawImageToDisk -ImagePath $tempImage -DiskNumber $Script:TARGET_DEVICE
            } finally {
                if ($tempImage) { Remove-Item -LiteralPath $tempImage -Force -ErrorAction SilentlyContinue }
            }

            $r3aFlashCount++
            Write-Host ""
            Write-Host "==============================================" -ForegroundColor Green
            Write-Host "           DONE: Flash complete!" -ForegroundColor Green
            Write-Host "==============================================" -ForegroundColor Green
            Write-Host ""
            Write-Host "You can now remove the SD card and boot your Rock 3A."
            Write-Host "First boot provisioning will run automatically when connected to the internet."
            Write-Host ""
            Write-Host "  - Root password: 1234 (Armbian default - change this)"
            Write-Host "  - SSH username: $($Script:RADIO_USER)"
            Write-Host "  - SSH password: $($Script:RADIO_PW)"
            if ($Script:R3A_RADIO_HASH -eq "!") {
                Write-Host ""
                Write-Host "  WARNING: Password hash could not be generated." -ForegroundColor Yellow
                Write-Host "     Log in as root and run: passwd $($Script:RADIO_USER)" -ForegroundColor Yellow
            }
            Write-Host ""
            Write-Host " ONCE BOOTED, THE MESH NODE WILL AUTOMATICALLY START"
            Write-Host " SETTING ITSELF UP AND WILL REBOOT MULTIPLE TIMES"
            Write-Host " Just leave it alone, this process takes about ten minutes"
            Write-Host ""

            Write-Host "==============================================" -ForegroundColor Cyan
            $again = Read-Host "Flash another card with the same settings? (y/N)"
            if ($again -notmatch "^[Yy]") { $r3aKeepFlashing = $false }
        }

        Write-Host ""
        Write-Host "=============================================="
        Write-Host "  Done. $r3aFlashCount Rock 3A card(s) flashed."
        Write-Host "=============================================="
        Write-Host ""

    # Raspberry Pi Flashing Path (all Pi models including CM4)

    } else {

        $flashCount = 0
        $keepFlashing = $true

        while ($keepFlashing) {

            Confirm-Flash -DiskNumber $Script:TARGET_DEVICE
            $tempScript = [IO.Path]::GetTempFileName()
            try {
                Write-Host "Generating firstrun script from template..."
                $templateContent = Build-ProvisioningScript -TemplatePath $TEMPLATE_FILE
                [IO.File]::WriteAllText($tempScript, $templateContent)
                Write-Host "Running Raspberry Pi Imager..."
                $result = Invoke-RpiImagerFlash -DiskNumber $Script:TARGET_DEVICE -ScriptPath $tempScript
            } finally {
                Remove-Item -LiteralPath $tempScript -Force -ErrorAction SilentlyContinue
            }

            $offlineProblem = ''
            if ($result.Ok -and $Script:OFFLINE) {
                Write-Host "Copying the offline setup files to the card..."
                $offlineProblem = Copy-OfflineToCard -DiskNumber $Script:TARGET_DEVICE
            }

            if ($offlineProblem) {
                Write-Host ""
                Write-Host "ERROR: The card was written but is NOT ready for offline setup:" -ForegroundColor Red
                Write-Host "       $offlineProblem." -ForegroundColor Red
                Write-Host "       Without internet it cannot set itself up. Flash it again." -ForegroundColor Red
                Write-Host ""
            } elseif ($result.Ok) {
                $flashCount++
                Write-Host ""
                Write-Host "==============================================" -ForegroundColor Green
                Write-Host "           DONE: Flash complete!" -ForegroundColor Green
                Write-Host "==============================================" -ForegroundColor Green
                Write-Host ""
                if ($Script:OFFLINE) {
                    Write-Host "  Offline setup: the card carries everything the radio needs,"
                    Write-Host "  so it sets itself up without internet."
                    Write-Host ""
                }
                Write-Host " ONCE BOOTED, THE MESH NODE WILL AUTOMATICALLY START"
                Write-Host " SETTING ITSELF UP AND WILL REBOOT MULTIPLE TIMES"
                Write-Host " Just leave it alone, this process takes about ten minutes"
                Write-Host ""
            } else {
                Write-Host ""
                Write-Host "ERROR: $($Script:RPI_IMAGER_PATH)" -ForegroundColor Red
                Write-Host "       $($result.Error)" -ForegroundColor Red
                Write-Host ""
            }

            Write-Host "==============================================" -ForegroundColor Cyan
            $again = Read-Host "Flash another card with the same settings? (y/N)"
            if ($again -notmatch "^[Yy]") {
                $keepFlashing = $false
            } else {
                Write-Host ""
                Read-Host "Insert the next SD card and then press Enter"
                Write-Host "Select the target device."

                $pickedNext = Select-TargetDiskConsole -LastChoiceLabel "Done (stop flashing)"
                if ($null -eq $pickedNext) {
                    $keepFlashing = $false
                } else {
                    $Script:TARGET_DEVICE = $pickedNext
                }
            }
        }

        Write-Host ""
        Write-Host "=============================================="
        Write-Host "  Done. $flashCount card(s) flashed."
        Write-Host "=============================================="
        Write-Host ""
    }
}

if (-not $NoRun) { Invoke-Main }

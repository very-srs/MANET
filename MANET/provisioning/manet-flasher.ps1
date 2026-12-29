#Requires -RunAsAdministrator
<#
.SYNOPSIS
    A window for flashing mesh radio nodes on Windows.
.DESCRIPTION
    A front end over windows.ps1, not a second flasher. It dot-sources
    windows.ps1 with -NoRun and calls the same functions the console flow
    calls, so the image a card receives is decided in exactly one place and
    stays in step with flash-a-radio.sh.

    It needs nothing installed. Windows PowerShell 5.1 and Windows Forms are
    part of Windows, and rpi-imager and rpiboot are downloaded and installed
    from the Prerequisites page for anyone who does not have them.

    Start it by double-clicking "Flash a Radio.cmd", which asks for
    Administrator and gets past the execution policy. Running this .ps1
    directly works too, from an elevated prompt.
#>

param(
    # Skip the elevation and Windows-only checks and just build the window.
    # For looking at the layout, nothing else; every flash path needs admin.
    [switch]$Preview,
    [switch]$Development,
    [switch]$Offline
)

$ErrorActionPreference = 'Stop'
if (-not $Preview -and -not $env:MANET_RELEASE_FILE) {
    $launchArgs = @()
    if ($Development) { $launchArgs += '--development' }
    if ($Offline) { $launchArgs += '--offline' }
    & (Join-Path $PSScriptRoot 'Flash a Radio.cmd') @launchArgs
    exit $LASTEXITCODE
}

# Bootstrap

$FlasherDir = if ($PSScriptRoot) { $PSScriptRoot } else { Split-Path -Parent $MyInvocation.MyCommand.Path }
$EnginePath = Join-Path $FlasherDir 'windows.ps1'

if (-not (Test-Path $EnginePath)) {
    [void][System.Reflection.Assembly]::LoadWithPartialName('System.Windows.Forms')
    [System.Windows.Forms.MessageBox]::Show(
        "windows.ps1 is missing from:`r`n$FlasherDir`r`n`r`nThis window is only the front end; the flashing itself lives in windows.ps1.`r`n`r`nStart 'Flash a Radio.cmd' instead. It fetches whatever is missing.",
        "Files are missing", 'OK', 'Error') | Out-Null
    exit 1
}

Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing

# Without this the window is drawn at 96 DPI and scaled up by Windows, which
# on the laptop screens these get run on looks like a blurred screenshot.
# SetProcessDPIAware has to be called before the first window is created.
try {
    Add-Type -Namespace Win32 -Name Dpi -MemberDefinition @'
[System.Runtime.InteropServices.DllImport("user32.dll")]
public static extern bool SetProcessDPIAware();
'@
    [void][Win32.Dpi]::SetProcessDPIAware()
} catch { }

[System.Windows.Forms.Application]::EnableVisualStyles()
[System.Windows.Forms.Application]::SetCompatibleTextRenderingDefault($false)

# Anything that escapes a button handler reaches the Windows Forms message
# loop, which puts up its own dialog. That dialog shows Exception.Message and
# hides the rest behind a Details box whose contents are awkward to copy in
# full, so a report of a failure can arrive without the one line that would
# identify it. Catching it here means the whole thing, stack included, goes to
# a file that can simply be sent on.
[System.Windows.Forms.Application]::SetUnhandledExceptionMode(
    [System.Windows.Forms.UnhandledExceptionMode]::CatchException)

# Every position and size in this file is written for a 96 DPI screen and put
# through S() to reach the real one. Telling Windows we are DPI aware, above,
# stops it scaling the window for us, and a font measured in points then grows
# with the display while a box measured in pixels does not: at 125% the text
# is a quarter too big for the space it was given and every label is clipped.
# Fonts are deliberately NOT scaled here. Points are already a physical unit,
# so they come out right on their own; it is only the pixels that need it.
$Script:UiScale = 1.0
try {
    $g = [System.Drawing.Graphics]::FromHwnd([System.IntPtr]::Zero)
    if ($g.DpiX -gt 0) { $Script:UiScale = $g.DpiX / 96.0 }
    $g.Dispose()
} catch { }

# Keep font and geometry scaling in step. Fit the window to the display by
# reducing the viewport, never by shrinking boxes around full-size fonts.
$DESIGN_W = 838.0
$DESIGN_H = 740.0
if ($Script:UiScale -lt 1.0) { $Script:UiScale = 1.0 }

function S {
    param([double]$n)
    return [int][math]::Round($n * $Script:UiScale)
}

# Dot-sourced, so the engine's $Script: variables land in this script's scope.
# Setting $Script:MESH_SSID here is the same variable Build-ProvisioningScript
# reads there.
. $EnginePath -NoRun

# Which build is actually running, from the bytes of the two files themselves
# rather than a number somebody has to remember to bump. It goes in the title
# bar because that is what ends up in a screenshot, and because the launcher
# fetches these files from a CDN that can serve a stale copy for a few minutes
# after a change: without this, "it looks the same" is unanswerable.
$Script:BuildId = 'unknown'
try {
    $h1 = (Get-FileHash -Algorithm SHA256 -LiteralPath $PSCommandPath).Hash
    $h2 = (Get-FileHash -Algorithm SHA256 -LiteralPath $EnginePath).Hash
    $sha = [System.Security.Cryptography.SHA256]::Create()
    $Script:BuildId = ([System.BitConverter]::ToString(
        $sha.ComputeHash([System.Text.Encoding]::ASCII.GetBytes($h1 + $h2))
    ) -replace '-','').Substring(0, 8).ToLower()
    $sha.Dispose()
} catch { }

# Look and feel

$Script:UI = @{
    Bg        = [System.Drawing.Color]::FromArgb(250, 250, 250)
    Panel     = [System.Drawing.Color]::White
    Header    = [System.Drawing.Color]::FromArgb(31, 56, 84)
    HeaderTxt = [System.Drawing.Color]::White
    Text      = [System.Drawing.Color]::FromArgb(28, 28, 28)
    Muted     = [System.Drawing.Color]::FromArgb(105, 105, 105)
    Good      = [System.Drawing.Color]::FromArgb(21, 128, 61)
    Warn      = [System.Drawing.Color]::FromArgb(180, 83, 9)
    Bad       = [System.Drawing.Color]::FromArgb(185, 28, 28)
    Font      = New-Object System.Drawing.Font("Segoe UI", 9.75)
    FontBold  = New-Object System.Drawing.Font("Segoe UI", 9.75, [System.Drawing.FontStyle]::Bold)
    FontTitle = New-Object System.Drawing.Font("Segoe UI", 15, [System.Drawing.FontStyle]::Regular)
    FontSmall = New-Object System.Drawing.Font("Segoe UI", 8.75)
    FontMono  = New-Object System.Drawing.Font("Consolas", 9)
}

function New-Text {
    param([string]$Text, [int]$X, [int]$Y, [int]$W = 560, [int]$H = 20,
          $Font = $null, $Color = $null)
    $l          = New-Object System.Windows.Forms.Label
    $l.Text     = $Text
    $l.Location = New-Object System.Drawing.Point((S $X), (S $Y))
    $l.Size     = New-Object System.Drawing.Size((S $W), (S $H))
    # Untyped, and resolved here rather than in the parameter defaults. Color
    # is a struct, so binding a null to a [System.Drawing.Color] parameter is
    # a hard cast failure, not an empty value.
    $l.Font      = if ($Font)  { $Font }  else { $Script:UI.Font }
    $l.ForeColor = if ($Color) { $Color } else { $Script:UI.Text }
    return $l
}

function New-Input {
    param([int]$X, [int]$Y, [int]$W = 300, [switch]$Password)
    $t          = New-Object System.Windows.Forms.TextBox
    $t.Location = New-Object System.Drawing.Point((S $X), (S $Y))
    $t.Size     = New-Object System.Drawing.Size((S $W), (S 24))
    $t.Font     = $Script:UI.Font
    if ($Password) { $t.UseSystemPasswordChar = $false }
    return $t
}

function New-Btn {
    param([string]$Text, [int]$X, [int]$Y, [int]$W = 110, [int]$H = 28, [scriptblock]$OnClick)
    $b           = New-Object System.Windows.Forms.Button
    $b.Text      = $Text
    $b.Location  = New-Object System.Drawing.Point((S $X), (S $Y))
    $b.Size      = New-Object System.Drawing.Size((S $W), (S $H))
    $b.Font      = $Script:UI.Font
    $b.FlatStyle = 'System'
    if ($OnClick) { $b.Add_Click($OnClick) }
    return $b
}

function New-Check {
    param([string]$Text, [int]$X, [int]$Y, [int]$W = 420, [bool]$Checked = $false)
    $c           = New-Object System.Windows.Forms.CheckBox
    $c.Text      = $Text
    $c.Location  = New-Object System.Drawing.Point((S $X), (S $Y))
    $c.Size      = New-Object System.Drawing.Size((S $W), (S 22))
    $c.Font      = $Script:UI.Font
    $c.Checked   = $Checked
    return $c
}

function New-Combo {
    param([int]$X, [int]$Y, [int]$W = 300, [string[]]$Items)
    $c               = New-Object System.Windows.Forms.ComboBox
    $c.Location      = New-Object System.Drawing.Point((S $X), (S $Y))
    $c.Size          = New-Object System.Drawing.Size((S $W), (S 24))
    $c.Font          = $Script:UI.Font
    $c.DropDownStyle = 'DropDownList'
    foreach ($i in $Items) { [void]$c.Items.Add($i) }
    return $c
}

function New-GroupBox {
    param([string]$Text, [int]$X, [int]$Y, [int]$W, [int]$H)
    $g          = New-Object System.Windows.Forms.GroupBox
    $g.Text     = $Text
    $g.Location = New-Object System.Drawing.Point((S $X), (S $Y))
    $g.Size     = New-Object System.Drawing.Size((S $W), (S $H))
    $g.Font     = $Script:UI.FontBold
    $g.ForeColor= $Script:UI.Header
    return $g
}

# Window state

$Script:PageOrder   = @('Config', 'Hardware', 'Prereqs', 'Scripts', 'Target', 'Confirm', 'Flash', 'Done')
$Script:PageIndex   = 0
$Script:Pages       = @{}
$Script:PageTitles  = @{
    Hardware = 'Which radio are you building?'
    Prereqs  = 'Checking what this computer needs'
    Config   = 'Set up a new mesh or choose an existing mesh'
    Scripts  = 'Your own setup scripts'
    Target   = 'Which card to write to'
    Confirm  = 'Last chance to check'
    Flash    = 'Writing the card'
    Done     = 'Finished'
}
$Script:PageBlurbs  = @{
    Hardware = 'Choose the board type. Next, check the tools needed to prepare it.'
    Prereqs  = 'Anything missing can be installed from here. Nothing is downloaded until you ask for it.'
    Config   = 'All radios on the same mesh must use the same mesh name and mesh password.'
    Scripts  = 'Files in the additional-scripts folder are embedded and run once on the node after setup.'
    Target   = 'Everything on the disk you pick will be destroyed. Check the size and the label.'
    Confirm  = 'Read this back before anything is written.'
    Flash    = 'Leave the card in place until this finishes.'
    Done     = 'Write these down before you close the window. They are not shown again.'
}

# Long jobs never run on the window thread. Each one is a step function the
# timer calls a few times a second; it returns $true while it has more to do.
# That keeps the window painting and the Cancel button alive without a second
# runspace, and every job in here uses the same shape.
#
# A list, not one slot. With one slot, starting a second download replaced the
# first: its progress bar jumped back to the new file, and worse, the stream
# and file handle of the abandoned one were never closed and its .part file
# was left behind. Each job now carries its own state, its own progress bar
# and its own status label, and the tick below drives all of them.
$Script:Jobs = New-Object System.Collections.ArrayList

$Script:FlashCount    = 0
$Script:FlashRunning  = $false
$Script:ScriptReport  = $null
$Script:CandidateList = @()
$Script:R3aTempImage  = ''
$Script:LoadedConfig  = ''
$Script:LegacyMeshSelected = $false
$Script:TemporaryFirstRun = $null

# Routing the engine's output into the window
#
# windows.ps1 reports what it is doing with Write-Host, and it is dot-sourced
# into this scope, so a function of that name here wins over the cmdlet and
# every one of those lines lands in the log pane instead of a console nobody
# can see. Read-Host is stubbed to throw for the same reason in reverse: the
# functions this window calls are the non-interactive ones, and if that ever
# stops being true it must fail loudly rather than block on a hidden prompt.

$Script:LogBox = $null
$Script:LogBuf = New-Object System.Collections.ArrayList

function Add-Log {
    param([string]$Line)
    [void]$Script:LogBuf.Add($Line)
    if ($Script:LogBox) {
        $Script:LogBox.AppendText($Line + "`r`n")
        $Script:LogBox.SelectionStart = $Script:LogBox.TextLength
        $Script:LogBox.ScrollToCaret()
    }
}

function Write-Host {
    param(
        [Parameter(Position = 0, ValueFromPipeline = $true)] $Object,
        $ForegroundColor, $BackgroundColor, $Separator,
        [switch]$NoNewline
    )
    $text = if ($null -eq $Object) { "" } else { [string]$Object }
    Add-Log $text
}

# Only the engine calls this, and only from the one thing the window runs on
# its own account, so it reports to the flashing page.
function Write-Progress {
    param($Activity, $Status, $PercentComplete, $Id, $CurrentOperation, [switch]$Completed)
    if ($Script:LblFlashStatus -and $Status) { $Script:LblFlashStatus.Text = [string]$Status }
    if ($Script:FlashProgress -and $PSBoundParameters.ContainsKey('PercentComplete')) {
        try { $Script:FlashProgress.Value = [math]::Max(0, [math]::Min(100, [int]$PercentComplete)) } catch { }
    }
}

function Read-Host {
    param($Prompt, [switch]$AsSecureString)
    throw "Read-Host was reached from the window ('$Prompt'). That code path is console-only."
}

# The console behind the window is only noise for the people this is for.
# It is hidden rather than not created, because a .ps1 needs a host process
# and PowerShell always brings one.
$Script:CrashLog = $null

function Write-CrashLog {
    param($Problem, [string]$Context = '')

    if (-not $Script:CrashLog) {
        $dir = if ($ScriptDir) { $ScriptDir } else { $FlasherDir }
        $Script:CrashLog = Join-Path $dir 'flasher-error.log'
    }

    $lines = New-Object System.Collections.ArrayList
    [void]$lines.Add('')
    [void]$lines.Add('=' * 72)
    [void]$lines.Add("$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')   build $($Script:BuildId)")
    if ($Context) { [void]$lines.Add("while: $Context") }
    [void]$lines.Add("host: PowerShell $($PSVersionTable.PSVersion) on $([System.Environment]::OSVersion.VersionString)")
    [void]$lines.Add('=' * 72)

    try {
        if ($Problem -is [System.Management.Automation.ErrorRecord]) {
            [void]$lines.Add("message : $($Problem.Exception.Message)")
            [void]$lines.Add("type    : $($Problem.Exception.GetType().FullName)")
            [void]$lines.Add("category: $($Problem.CategoryInfo)")
            [void]$lines.Add("target  : $($Problem.TargetObject)")
            [void]$lines.Add("at line $($Problem.InvocationInfo.ScriptLineNumber) of $($Problem.InvocationInfo.ScriptName)")
            [void]$lines.Add("  $($Problem.InvocationInfo.Line.Trim())")
            [void]$lines.Add('script stack:')
            [void]$lines.Add($Problem.ScriptStackTrace)
            if ($Problem.Exception.InnerException) {
                [void]$lines.Add("inner   : $($Problem.Exception.InnerException.Message)")
            }
            [void]$lines.Add('.NET stack:')
            [void]$lines.Add($Problem.Exception.StackTrace)
        } else {
            [void]$lines.Add("message : $($Problem.Message)")
            [void]$lines.Add("type    : $($Problem.GetType().FullName)")
            if ($Problem.InnerException) { [void]$lines.Add("inner   : $($Problem.InnerException.Message)") }
            [void]$lines.Add('.NET stack:')
            [void]$lines.Add($Problem.StackTrace)
        }
    } catch {
        [void]$lines.Add("(could not describe the error: $($_.Exception.Message))")
    }

    try { [System.IO.File]::AppendAllText($Script:CrashLog, (($lines -join "`r`n") + "`r`n")) } catch { }
    foreach ($l in $lines) { Add-Log $l }
    return $Script:CrashLog
}

function Show-CrashDialog {
    param($Problem, [string]$Context = '')
    $path = Write-CrashLog -Problem $Problem -Context $Context
    $msg  = if ($Problem -is [System.Management.Automation.ErrorRecord]) { $Problem.Exception.Message } else { $Problem.Message }
    try {
        [System.Windows.Forms.MessageBox]::Show(
            "Something went wrong$(if ($Context) { " while $Context" } else { '' }).`r`n`r`n$msg`r`n`r`n" +
            "The whole thing, stack and all, has been written to:`r`n$path`r`n`r`n" +
            "Send that file on. Nothing has been written to any card.",
            "MANET radio flasher", 'OK', 'Error') | Out-Null
    } catch { }
}

function Set-ConsoleWindowVisible {
    param([bool]$Visible)
    try {
        if (-not ('Win32.Con' -as [type])) {
            Add-Type -Namespace Win32 -Name Con -MemberDefinition @'
[System.Runtime.InteropServices.DllImport("kernel32.dll")]
public static extern System.IntPtr GetConsoleWindow();
[System.Runtime.InteropServices.DllImport("user32.dll")]
public static extern bool ShowWindow(System.IntPtr hWnd, int nCmdShow);
'@
        }
        $h = [Win32.Con]::GetConsoleWindow()
        if ($h -ne [System.IntPtr]::Zero) { [void][Win32.Con]::ShowWindow($h, $(if ($Visible) { 5 } else { 0 })) }
    } catch { }
}

# Prerequisites
#
# The console flow finds these when it needs them and sends the user away to
# install anything missing. Here they are all checked up front and installed
# from inside the window, because "download this from GitHub, find the right
# asset, run it" is the step that loses people.

function Get-PrereqList {
    param([string]$Hardware, [bool]$IsCm4)

    $list = New-Object System.Collections.ArrayList

    if ($Hardware -ne 'r3a') {
        [void]$list.Add([pscustomobject]@{
            Key      = 'rpi-imager'
            Name     = 'Raspberry Pi Imager'
            Why      = 'Writes the operating system to the card.'
            Required = $true
            Source   = 'direct'
            Url      = 'https://downloads.raspberrypi.com/imager/imager_latest.exe'
            Page     = 'https://www.raspberrypi.com/software/'
            File     = 'imager_latest.exe'
            Found    = $false
            # Found, but too old for offline setup. See Test-Prereq.
            Upgrade  = $false
            Detail   = ''
            Path     = $null
            Busy     = $false
            Ui       = $null
        })
    }

    if ($IsCm4) {
        [void]$list.Add([pscustomobject]@{
            Key      = 'rpiboot'
            Name     = 'rpiboot (usbboot)'
            Why      = 'Makes the CM4 eMMC appear as a disk over USB. Needed for CM4 only.'
            Required = $true
            Source   = 'github'
            Repo     = 'raspberrypi/usbboot'
            Match    = 'setup'
            Page     = 'https://github.com/raspberrypi/usbboot/releases'
            File     = 'rpiboot_setup.exe'
            Found    = $false
            Detail   = ''
            Path     = $null
            Busy     = $false
            Ui       = $null
        })
    }

    if ($Hardware -eq 'r3a') {
        [void]$list.Add([pscustomobject]@{
            Key      = 'ext2fsd'
            # SourceForge, not GitHub: github.com/matt-wu/Ext2Fsd answers 404
            # and has done for a while, so anything pointing there sends people
            # to a dead page. There is no release API here to pick an asset
            # from, so this one is a link rather than an install button.
            Name     = 'Ext2Fsd'
            Why      = 'Lets Windows write to the Linux root partition of the Armbian image. After installing it, open Ext2 Volume Manager and start the service from Tools, Service Management.'
            Required = $true
            Source   = 'page'
            Page     = 'https://sourceforge.net/projects/ext2fsd/'
            Found    = $false
            Detail   = ''
            Path     = $null
            Busy     = $false
            Ui       = $null
        })
        [void]$list.Add([pscustomobject]@{
            Key      = 'xz'
            Name     = '7-Zip'
            Why      = 'Unpacks the .img.xz Armbian download. WSL will do instead if you have it.'
            Required = $true
            Source   = 'page'
            Page     = 'https://www.7-zip.org/download.html'
            Found    = $false
            Detail   = ''
            Path     = $null
            Busy     = $false
            Ui       = $null
        })
        [void]$list.Add([pscustomobject]@{
            Key      = 'openssl'
            Name     = 'openssl or WSL'
            Why      = 'Hashes the SSH password. Without it the SSH account ships locked and you set the password from the console on first boot.'
            Required = $false
            Source   = 'page'
            Page     = 'https://gitforwindows.org/'
            Found    = $false
            Detail   = ''
            Path     = $null
            Busy     = $false
            Ui       = $null
        })
    }

    # No leading comma here. Every caller wraps this in @(), which turns a
    # one-tool board's bare object back into an array; a comma as well would
    # nest the whole list inside a one-element array instead.
    return $list.ToArray()
}

function Test-Prereq {
    param($P)

    switch ($P.Key) {
        'rpi-imager' {
            $p1 = Find-InstalledProgram -CommandNames @('rpi-imager-cli.cmd','rpi-imager.exe','rpi-imager') `
                    -RelativePaths @(
                        'Raspberry Pi Ltd\Imager\rpi-imager-cli.cmd',
                        'Raspberry Pi Ltd\Imager\rpi-imager.exe',
                        'Raspberry Pi Imager\rpi-imager.exe',
                        'Raspberry Pi\Imager\rpi-imager.exe') `
                    -CacheKey 'rpi-imager'
            $P.Path = $p1; $P.Found = [bool]$p1; $P.Upgrade = $false
            $P.Detail = if ($p1) { $p1 } else { 'not installed' }
            # Offline setup copies files onto the card after the imager writes
            # it, which an imager that ejects the card cannot do. Started for
            # offline setup, or from a kit, that imager is not enough.
            if ($p1 -and @(Get-RpiImagerExtraArgs $p1).Count -eq 0) {
                $P.Upgrade = $true
                if ($env:MANET_OFFLINE -eq '1') {
                    $P.Found  = $false
                    $P.Detail = "$p1 ejects the card when it finishes. Offline setup needs version 1.9 or later."
                } else {
                    $P.Detail = "$p1 (offline setup needs version 1.9 or later)"
                }
            }
        }
        'rpiboot' {
            $p1 = Find-InstalledProgram -CommandNames @('rpiboot.exe','rpiboot') `
                    -RelativePaths @(
                        'Raspberry Pi\rpiboot.exe',
                        'Raspberry Pi\usbboot\rpiboot.exe',
                        'Raspberry Pi Ltd\rpiboot\rpiboot.exe',
                        'usbboot\rpiboot.exe',
                        'rpiboot\rpiboot.exe',
                        'rpiboot.exe') `
                    -CacheKey 'rpiboot'
            $P.Path = $p1; $P.Found = [bool]$p1
            $P.Detail = if ($p1) { $p1 } else { 'not installed' }
        }
        'ext2fsd' {
            $ok = Test-Ext4Driver
            $P.Found  = $ok
            $P.Detail = if ($ok) { 'service Ext2Srv is running' } else { 'service Ext2Srv not found or stopped' }
        }
        'xz' {
            $sz = @('C:\Program Files\7-Zip\7z.exe','C:\Program Files (x86)\7-Zip\7z.exe') |
                  Where-Object { Test-Path $_ } | Select-Object -First 1
            if (-not $sz) { $sz = (Get-Command 7z -ErrorAction SilentlyContinue).Source }
            if ($sz) {
                $P.Found = $true; $P.Path = $sz; $P.Detail = $sz
            } elseif (Get-Command wsl -ErrorAction SilentlyContinue) {
                $P.Found = $true; $P.Detail = 'WSL is available and will be used'
            } else {
                $P.Found = $false; $P.Detail = 'no 7-Zip and no WSL'
            }
        }
        'openssl' {
            if (Get-Command openssl -ErrorAction SilentlyContinue) {
                $P.Found = $true;  $P.Detail = 'openssl is on PATH'
            } elseif (Get-Command wsl -ErrorAction SilentlyContinue) {
                $P.Found = $true;  $P.Detail = 'WSL is available and will be used'
            } else {
                $P.Found = $false; $P.Detail = 'the SSH account will ship with no password set'
            }
        }
    }
    return $P.Found
}

# The search half of Find-ProgramPath with the asking half left out. The window
# asks in its own way, so the console dialogs must not appear behind it.
function Find-InstalledProgram {
    param([string[]]$CommandNames = @(), [string[]]$RelativePaths = @(), [string]$CacheKey)

    if ($CacheKey) {
        $cached = Get-CachedToolPath -Key $CacheKey
        if ($cached) { return $cached }
    }
    foreach ($name in $CommandNames) {
        $onPath = (Get-Command $name -ErrorAction SilentlyContinue | Select-Object -First 1).Source
        if ($onPath -and (Test-Path -LiteralPath $onPath -PathType Leaf)) { return $onPath }
    }
    foreach ($root in (Get-ProgramSearchRoots)) {
        foreach ($relative in $RelativePaths) {
            $candidate = Join-Path $root $relative
            if (Test-Path -LiteralPath $candidate -PathType Leaf) { return $candidate }
        }
    }
    return $null
}

# The download URL for the newest release asset whose name contains $Match.
# Pinning a version would mean editing this file every time upstream releases,
# and an old rpiboot does not know about new silicon revisions.
function Get-GithubAssetUrl {
    param([string]$Repo, [string]$Match)
    [System.Net.ServicePointManager]::SecurityProtocol = [System.Net.SecurityProtocolType]::Tls12
    $headers = @{ 'User-Agent' = 'manet-flasher' }

    # /releases/latest answers 404 on a repo whose newest release is a
    # pre-release, or that has none marked latest at all, so the full list is
    # the fallback rather than an immediate give-up.
    foreach ($url in @("https://api.github.com/repos/$Repo/releases/latest",
                       "https://api.github.com/repos/$Repo/releases")) {
        try {
            $json     = Invoke-RestMethod -Uri $url -Headers $headers -TimeoutSec 20
            $releases = if ($json -is [array]) { $json } else { @($json) }
            foreach ($rel in $releases) {
                $asset = $rel.assets |
                         Where-Object { $_.name -like "*$Match*" -and $_.name -like '*.exe' } |
                         Select-Object -First 1
                if ($asset) { return $asset.browser_download_url }
            }
        } catch { }
    }
    return $null
}

# The step machine for long jobs

function New-Job {
    param([string]$Kind, [string]$Status = '', $Bar = $null, $StatusLabel = $null,
          [hashtable]$State = $null)

    $job = @{
        Kind        = $Kind
        Status      = $Status
        Percent     = 0
        Cancel      = $false
        Done        = $false
        Error       = ''
        ExitCode    = 0
        Bar         = $Bar
        StatusLabel = $StatusLabel
        Step        = $null
        Finish      = $null
    }
    if ($State) { foreach ($k in $State.Keys) { $job[$k] = $State[$k] } }
    return $job
}

function Add-Job {
    param([hashtable]$Job)
    [void]$Script:Jobs.Add($Job)
    Update-Nav
}

function Stop-AllJobs {
    foreach ($job in @($Script:Jobs)) { $job.Cancel = $true }
}

function Invoke-WorkerTick {
    if ($Script:Jobs.Count -eq 0) { return }

    # A snapshot each way round: a step can finish, and a Finish handler can
    # start the next job, so neither loop may hold the live collection.
    foreach ($job in @($Script:Jobs)) {
        if ($job.Done) { continue }

        $more = $false
        try {
            $more = [bool](@(& $job.Step $job) | Select-Object -Last 1)
        } catch {
            $job.Error = $_.Exception.Message
            Add-Log "ERROR: $($job.Error)"
            $more = $false
        }

        if ($job.Bar)         { try { $job.Bar.Value = [math]::Max(0, [math]::Min(100, [int]$job.Percent)) } catch { } }
        if ($job.StatusLabel) { $job.StatusLabel.Text = $job.Status }

        if (-not $more) { $job.Done = $true }
    }

    foreach ($job in @($Script:Jobs)) {
        if (-not $job.Done) { continue }
        $Script:Jobs.Remove($job)
        Update-Nav
        if ($job.Finish) { & $job.Finish $job (-not $job.Error) $job.Error }
    }
}

# Streams a download a chunk at a time so the window keeps painting and the
# progress bar means something. Invoke-WebRequest would be one line and would
# freeze everything for the length of a 500 MB transfer.
#
# Every job keeps its state on its own job object rather than in a closure.
# GetNewClosure binds a scriptblock to a new module, where $Script: is that
# module's scope and not this script's, so a step that captured its state that
# way would be writing progress somewhere nothing reads.
function Start-DownloadJob {
    param([string]$Url, [string]$OutFile, [string]$Label, [scriptblock]$OnDone,
          $Bar = $null, $StatusLabel = $null, [hashtable]$State = $null)

    [System.Net.ServicePointManager]::SecurityProtocol = [System.Net.SecurityProtocolType]::Tls12
    $req  = [System.Net.HttpWebRequest]::Create($Url)
    $req.UserAgent = 'manet-flasher'
    $req.Timeout   = 30000
    $resp = $req.GetResponse()

    $job = New-Job -Kind 'download' -Status $Label -Bar $Bar -StatusLabel $StatusLabel -State $State
    $job.DlResp   = $resp
    $job.DlStream = $resp.GetResponseStream()
    $job.DlOut    = [System.IO.File]::Open($OutFile, [System.IO.FileMode]::Create, [System.IO.FileAccess]::Write)
    $job.DlBuf    = New-Object byte[] (256KB)
    $job.DlGot    = 0
    $job.DlTotal  = $resp.ContentLength
    $job.DlFile   = $OutFile
    $job.DlLabel  = $Label
    $job.Step     = $Script:DownloadStep
    $job.Finish   = $OnDone

    Add-Log "Downloading $Label"
    Add-Log "  from $Url"
    Add-Job $job
    return $job
}

$Script:DownloadStep = {
    param($w)
    if ($w.Cancel) {
        $w.DlOut.Close(); $w.DlStream.Close(); $w.DlResp.Close()
        Remove-Item $w.DlFile -Force -ErrorAction SilentlyContinue
        throw "Cancelled."
    }
    # A handful of chunks per tick: enough throughput to not be the
    # bottleneck, short enough that the window still feels alive with two or
    # three of these going at once.
    for ($i = 0; $i -lt 8; $i++) {
        $read = $w.DlStream.Read($w.DlBuf, 0, $w.DlBuf.Length)
        if ($read -le 0) {
            $w.DlOut.Flush(); $w.DlOut.Close(); $w.DlStream.Close(); $w.DlResp.Close()
            $w.Percent = 100
            $w.Status  = "downloaded $([math]::Round($w.DlGot/1MB,1)) MB"
            Add-Log "  done, $([math]::Round($w.DlGot/1MB,1)) MB"
            return $false
        }
        $w.DlOut.Write($w.DlBuf, 0, $read)
        $w.DlGot += $read
    }
    if ($w.DlTotal -gt 0) {
        $w.Percent = [int](($w.DlGot / $w.DlTotal) * 100)
        $w.Status  = "downloading, $([math]::Round($w.DlGot/1MB,1)) MB of $([math]::Round($w.DlTotal/1MB,1)) MB"
    } else {
        $w.Status  = "downloading, $([math]::Round($w.DlGot/1MB,1)) MB"
    }
    return $true
}

# Start-Process joins an argument array with plain spaces and quotes nothing,
# so a path with a space in it - C:\Users\Anne Smith\Downloads\provisioning -
# arrives at the child as two arguments. The console flow never hit this
# because the call operator quotes for you.
function Format-ProcessArgument {
    param([string]$Value)
    if ($Value -match '[\s"]') { return '"' + ($Value -replace '"', '\"') + '"' }
    return $Value
}

# Runs a program and waits without blocking the window. Output is redirected to
# a file and tailed into the log, so rpi-imager's progress is visible here
# rather than in a console that has been hidden.
function Start-ProcessJob {
    param([string]$Path, [string[]]$Arguments = @(), [string]$Label, [scriptblock]$OnDone,
          $Bar = $null, $StatusLabel = $null, [hashtable]$State = $null,
          [string]$WorkingDirectory = '')

    $job = New-Job -Kind 'process' -Status $Label -Bar $Bar -StatusLabel $StatusLabel -State $State
    $job.PrOut   = [System.IO.Path]::GetTempFileName()
    $job.PrErr   = [System.IO.Path]::GetTempFileName()
    $job.PrShown = 0
    $job.PrLabel = $Label
    $job.Said    = New-Object System.Collections.ArrayList
    $job.Step    = $Script:ProcessStep
    $job.Finish  = $OnDone

    $argLine = (@($Arguments | ForEach-Object { Format-ProcessArgument $_ }) -join ' ')

    # Redirecting output means CreateProcess rather than ShellExecute, and that
    # cannot start a .cmd or .bat on its own. rpi-imager installs as
    # rpi-imager-cli.cmd, so this is the normal case, not an edge one.
    $exe = $Path
    if ([System.IO.Path]::GetExtension($Path) -in @('.cmd', '.bat')) {
        $exe = $env:ComSpec
        # The outer quote pair round the whole command is not decoration. With
        # more than two quotes on the line, cmd /c strips the leading one and
        # the last one and runs what is left, so a quoted program path plus a
        # quoted argument becomes the program "C:\Program". Wrapping the lot in
        # one more pair gives cmd something to strip that is not ours. This is
        # the documented workaround in cmd /?.
        $inner   = (Format-ProcessArgument $Path) + $(if ($argLine) { " $argLine" } else { "" })
        $argLine = '/c "' + $inner + '"'
    }

    Add-Log "Running $Label"
    $splat = @{
        FilePath               = $exe
        NoNewWindow            = $true
        PassThru               = $true
        RedirectStandardOutput = $job.PrOut
        RedirectStandardError  = $job.PrErr
    }
    if ($argLine) { $splat['ArgumentList'] = $argLine }
    # Without this the child inherits ours, which is wherever the launcher
    # ended up. rpiboot looks for its boot files relative to the current
    # folder, so from anywhere else it finds nothing and exits having done
    # nothing at all.
    if ($WorkingDirectory -and (Test-Path -LiteralPath $WorkingDirectory)) {
        $splat['WorkingDirectory'] = $WorkingDirectory
    }
    $job.PrProc = Start-Process @splat

    Add-Job $job
    return $job
}

$Script:ProcessStep = {
    param($w)

    # Tail whatever the child has written since the last tick.
    $lines = @()
    try { $lines = @(Get-Content -LiteralPath $w.PrOut -ErrorAction SilentlyContinue) } catch { }
    if ($lines.Count -gt $w.PrShown) {
        for ($i = $w.PrShown; $i -lt $lines.Count; $i++) {
            Add-Log "  $($lines[$i])"
            if ($w.Said) { [void]$w.Said.Add($lines[$i]) }
        }
        $w.PrShown = $lines.Count
    }

    if ($w.PrProc.HasExited) {
        try {
            $tail = @(Get-Content -LiteralPath $w.PrOut -ErrorAction SilentlyContinue)
            for ($i = $w.PrShown; $i -lt $tail.Count; $i++) { Add-Log "  $($tail[$i])" }
            for ($i = $w.PrShown; $i -lt $tail.Count; $i++) { if ($w.Said) { [void]$w.Said.Add($tail[$i]) } }
            $err = (Get-Content -LiteralPath $w.PrErr -Raw -ErrorAction SilentlyContinue)
            if ($err -and $err.Trim()) {
                Add-Log "  $($err.Trim())"
                if ($w.Said) { [void]$w.Said.Add($err.Trim()) }
            }
        } catch { }
        Remove-Item $w.PrOut, $w.PrErr -Force -ErrorAction SilentlyContinue
        # Reading ExitCode can throw depending on how the process object was
        # obtained, and a null there reported "exited with code ." which says
        # nothing at all.
        $code = $null
        try { $code = $w.PrProc.ExitCode } catch { }
        $w.ExitCode = if ($null -ne $code) { [int]$code } else { -1 }
        return $false
    }
    return $true
}

# The Rock 3A raw write, one buffer per tick for the same reason.
function Start-RawWriteJob {
    param([string]$ImagePath, [int]$DiskNumber, [scriptblock]$OnDone,
          $Bar = $null, $StatusLabel = $null)

    $job = New-Job -Kind 'rawwrite' -Status 'Writing the image' -Bar $Bar -StatusLabel $StatusLabel
    $job.WrSrc = [System.IO.File]::OpenRead($ImagePath)
    $job.WrDst = [System.IO.File]::Open("\\.\PhysicalDrive$DiskNumber",
                     [System.IO.FileMode]::Open, [System.IO.FileAccess]::Write, [System.IO.FileShare]::None)
    $job.WrBuf     = New-Object byte[] (4MB)
    $job.WrWritten = 0
    $job.WrTotal   = $job.WrSrc.Length
    $job.Step      = $Script:RawWriteStep
    $job.Finish    = $OnDone

    Add-Job $job
    return $job
}

$Script:RawWriteStep = {
    param($w)
    if ($w.Cancel) {
        $w.WrSrc.Close(); $w.WrDst.Close()
        throw "Cancelled part way through writing. The card is not usable; flash it again."
    }
    for ($i = 0; $i -lt 4; $i++) {
        $read = $w.WrSrc.Read($w.WrBuf, 0, $w.WrBuf.Length)
        if ($read -le 0) {
            $w.WrDst.Flush(); $w.WrSrc.Close(); $w.WrDst.Close()
            $w.Percent = 100
            return $false
        }
        $w.WrDst.Write($w.WrBuf, 0, $read)
        $w.WrWritten += $read
    }
    $w.Percent = [int](($w.WrWritten / $w.WrTotal) * 100)
    $w.Status  = "Writing - $([math]::Round($w.WrWritten/1GB,2)) GB of $([math]::Round($w.WrTotal/1GB,2)) GB"
    return $true
}

# Page 2: hardware

$Script:CONTENT_W = 838
$Script:CONTENT_H = 424

function New-ContentPanel {
    $p           = New-Object System.Windows.Forms.Panel
    $p.Size      = New-Object System.Drawing.Size((S $Script:CONTENT_W), (S $Script:CONTENT_H))
    $p.Location  = New-Object System.Drawing.Point((S 0), (S 0))
    $p.BackColor = $Script:UI.Panel
    $p.Dock      = 'Fill'
    $p.AutoScroll = $true
    $p.Visible   = $false
    return $p
}

function Build-HardwarePage {
    $p = New-ContentPanel

    $p.Controls.Add((New-Text 'Pick the board you are flashing. This decides which tools are needed and how the card is written.' 24 18 780 20 $Script:UI.Font $Script:UI.Muted))

    $Script:RbCm4  = New-Object System.Windows.Forms.RadioButton
    $Script:RbRpi5 = New-Object System.Windows.Forms.RadioButton
    $Script:RbRpi4 = New-Object System.Windows.Forms.RadioButton
    $Script:RbR3a  = New-Object System.Windows.Forms.RadioButton

    $rows = @(
        @{ Rb = $Script:RbCm4;  T = 'Compute Module 4 (CM4)';  D = 'The current reference board. Written over USB with the module in boot mode.' },
        @{ Rb = $Script:RbRpi5; T = 'Raspberry Pi 5';           D = 'SD card. Supported, but deprioritized: it runs hot in a sealed enclosure.' },
        @{ Rb = $Script:RbRpi4; T = 'Raspberry Pi 4B';          D = 'SD card.' },
        @{ Rb = $Script:RbR3a;  T = 'Radxa Rock 3A';            D = 'SD card. Needs Ext2Fsd and 7-Zip. Not a priority platform.' }
    )

    $y = 58
    foreach ($r in $rows) {
        $rb           = $r.Rb
        $rb.Text      = $r.T
        $rb.Font      = $Script:UI.FontBold
        $rb.ForeColor = $Script:UI.Text
        $rb.Location  = New-Object System.Drawing.Point((S 28), (S $y))
        $rb.Size      = New-Object System.Drawing.Size((S 500), (S 24))
        $p.Controls.Add($rb)
        $p.Controls.Add((New-Text $r.D 50 ($y + 24) 720 18 $Script:UI.FontSmall $Script:UI.Muted))
        $y += 62
    }

    $Script:RbCm4.Checked = $true

    return $p
}

function Get-SelectedHardware {
    if ($Script:RbR3a.Checked)  { return @{ Model = 'r3a';  IsCm4 = $false } }
    if ($Script:RbRpi5.Checked) { return @{ Model = 'rpi5'; IsCm4 = $false } }
    if ($Script:RbRpi4.Checked) { return @{ Model = 'rpi4'; IsCm4 = $false } }
    return @{ Model = 'rpi4'; IsCm4 = $true }     # CM4 flashes as rpi4, same as the console flow
}

# Page 3: prerequisites

function Build-PrereqPage {
    $p = New-ContentPanel

    $Script:PrereqHost            = New-Object System.Windows.Forms.Panel
    $Script:PrereqHost.Location   = New-Object System.Drawing.Point((S 20), (S 10))
    $Script:PrereqHost.Size       = New-Object System.Drawing.Size((S 798), (S 352))
    $Script:PrereqHost.AutoScroll = $true
    $p.Controls.Add($Script:PrereqHost)

    $Script:PrereqStatus = New-Text '' 20 370 640 20 $Script:UI.FontSmall $Script:UI.Muted
    $p.Controls.Add($Script:PrereqStatus)

    $p.Controls.Add((New-Btn 'Check again' 706 366 112 28 { Update-PrereqPage }))

    return $p
}

# Built once per set of prerequisites, then only ever updated in place. The
# rows used to be torn down and recreated on every check, which is fine until
# one of them owns a progress bar for a download that is still running.
function Build-PrereqRows {
    $host_ = $Script:PrereqHost
    $host_.Controls.Clear()

    $y = 6
    foreach ($item in $Script:PrereqItems) {
        $row = @{}

        $row.Mark   = New-Text ''         4  ($y + 2)  84  20 $Script:UI.FontBold
        $row.Name   = New-Text $item.Name 92 ($y + 2)  340 20 $Script:UI.FontBold $Script:UI.Text
        $row.Why    = New-Text $item.Why  92 ($y + 22) 560 34 $Script:UI.FontSmall $Script:UI.Muted
        $row.Detail = New-Text ''         92 ($y + 56) 560 18 $Script:UI.FontSmall $Script:UI.Muted

        $row.Bar          = New-Object System.Windows.Forms.ProgressBar
        $row.Bar.Location = New-Object System.Drawing.Point((S 92), (S ($y + 76)))
        $row.Bar.Size     = New-Object System.Drawing.Size((S 560), (S 12))
        $row.Bar.Visible  = $false

        # The prerequisite each button acts on rides on the button's Tag. A
        # closure would capture it into a module scope where $Script: no
        # longer means this script.
        $row.Install     = New-Btn 'Install it' 664 ($y + 4) 118 28
        $row.Install.Tag = $item
        $row.Install.Add_Click({ Install-Prereq $this.Tag })

        $row.Locate      = New-Btn 'I have it...' 664 ($y + 36) 118 26
        $row.Locate.Tag  = $item
        $row.Locate.Font = $Script:UI.FontSmall
        $row.Locate.Add_Click({ Locate-Prereq $this.Tag })

        $row.Sep             = New-Object System.Windows.Forms.Label
        $row.Sep.Location    = New-Object System.Drawing.Point((S 4), (S ($y + 96)))
        $row.Sep.Size        = New-Object System.Drawing.Size((S 778), (S 1))
        $row.Sep.BorderStyle = 'Fixed3D'

        foreach ($c in @($row.Mark, $row.Name, $row.Why, $row.Detail, $row.Bar,
                         $row.Install, $row.Locate, $row.Sep)) {
            $host_.Controls.Add($c)
        }

        $item.Ui = $row
        $y += 110
    }
}

# Re-checks what is installed and repaints the rows. A row with a download or
# an installer running is left alone: its detail line is that job's status.
function Update-PrereqRows {
    foreach ($item in $Script:PrereqItems) {
        if (-not $item.Ui) { continue }
        if ($item.Busy)    { continue }

        [void](Test-Prereq $item)

        $row = $item.Ui
        $row.Mark.Text      = if ($item.Found) { 'OK' } elseif ($item.Required) { 'MISSING' } else { 'optional' }
        $row.Mark.ForeColor = if ($item.Found) { $Script:UI.Good } elseif ($item.Required) { $Script:UI.Bad } else { $Script:UI.Warn }
        $row.Detail.Text      = $item.Detail
        $row.Detail.ForeColor = $row.Mark.ForeColor
        $row.Bar.Visible      = $false

        $row.Install.Visible = (-not $item.Found) -or [bool]$item.Upgrade
        $row.Locate.Visible  = -not $item.Found
        $row.Install.Enabled = $true
        $row.Install.Text    = if ($item.Source -eq 'page') { 'Get it...' }
                               elseif ($item.Found) { 'Update it' } else { 'Install it' }
    }
    Update-Nav
}

function Update-PrereqPage {
    $hw = Get-SelectedHardware
    if (-not $Script:PrereqItems) {
        $Script:PrereqItems = @(Get-PrereqList -Hardware $hw.Model -IsCm4 $hw.IsCm4)
    }
    $needRows = $false
    foreach ($i in $Script:PrereqItems) { if (-not $i.Ui) { $needRows = $true } }
    if ($needRows) { Build-PrereqRows }
    Update-PrereqRows
}

function Test-PrereqsSatisfied {
    if (-not $Script:PrereqItems) { return $false }
    foreach ($i in $Script:PrereqItems) {
        if ($i.Required -and -not $i.Found) { return $false }
    }
    return $true
}

# Point at an existing copy. Reuses the console flow's picker and its cache, so
# an answer given here is the answer windows.ps1 finds on its own next time.
function Locate-Prereq {
    param($P)
    $picked = Show-ProgramFilePicker -DisplayName $P.Name `
                -Filter 'Programs (*.exe;*.cmd)|*.exe;*.cmd|All files (*.*)|*.*' `
                -InitialDirectory $env:ProgramFiles
    if (-not $picked) { return }
    if ($P.Key -in @('rpi-imager','rpiboot','xz')) {
        Set-CachedToolPath -Key $P.Key -Path $picked
    }
    $P.Path = $picked; $P.Found = $true; $P.Detail = $picked
    Update-PrereqRows
}

function Install-Prereq {
    param($P)

    if ($P.Busy) { return }

    # A computer running an offline kit has no network to download from. The
    # kit carries Raspberry Pi Imager and rpiboot installers instead.
    if ($env:MANET_KIT_DIR) {
        $kitTool = Get-KitToolPath -Tool $P.Key
        if (-not $kitTool) {
            $P.Ui.Detail.Text      = 'running from an offline kit: install this on the computer first'
            $P.Ui.Detail.ForeColor = $Script:UI.Warn
            return
        }
        # A copy, because the installer file is deleted once it has run.
        $copy = Join-Path ([System.IO.Path]::GetTempPath()) $kitTool.Name
        Copy-Item -LiteralPath $kitTool.Path -Destination $copy -Force
        Add-Log "Installing $($P.Name) $($kitTool.Version) from the offline kit"
        $P.Busy = $true
        $P.Ui.Install.Enabled = $false
        Add-InstallerToQueue @{ Prereq = $P; Installer = $copy }
        return
    }

    # Nothing to download for these: there is no release API to pick an asset
    # from, so the browser is the answer.
    if ($P.Source -eq 'page') { Start-Process $P.Page; return }

    $row = $P.Ui
    $url = $P.Url
    if ($P.Source -eq 'github') {
        $row.Detail.Text      = "looking up the latest release..."
        $row.Detail.ForeColor = $Script:UI.Muted
        [System.Windows.Forms.Application]::DoEvents()
        $url = Get-GithubAssetUrl -Repo $P.Repo -Match $P.Match
        if (-not $url) {
            $row.Detail.Text      = "could not reach GitHub; the download page is opening instead"
            $row.Detail.ForeColor = $Script:UI.Warn
            Start-Process $P.Page
            return
        }
    }

    $dest = Join-Path ([System.IO.Path]::GetTempPath()) $P.File

    $P.Busy             = $true
    $row.Install.Enabled = $false
    $row.Bar.Style       = 'Blocks'
    $row.Bar.Value       = 0
    $row.Bar.Visible     = $true
    $row.Detail.ForeColor = $Script:UI.Muted

    try {
        [void](Start-DownloadJob -Url $url -OutFile $dest -Label "$($P.Name) installer" `
                   -Bar $row.Bar -StatusLabel $row.Detail `
                   -State @{ Prereq = $P; Installer = $dest } `
                   -OnDone $Script:AfterPrereqDownload)
    } catch {
        $P.Busy = $false
        $row.Install.Enabled  = $true
        $row.Bar.Visible      = $false
        $row.Detail.Text      = "could not start the download: $($_.Exception.Message)"
        $row.Detail.ForeColor = $Script:UI.Bad
        Update-Nav
    }
}

$Script:AfterPrereqDownload = {
    param($job, $ok, $err)

    $P  = $job.Prereq
    $row = $P.Ui
    if (-not $ok) {
        $P.Busy = $false
        $row.Install.Enabled  = $true
        $row.Bar.Visible      = $false
        $row.Detail.Text      = "download failed: $err"
        $row.Detail.ForeColor = $Script:UI.Bad
        Update-Nav
        return
    }
    Add-InstallerToQueue $job
}

# Downloads happily run side by side. Installers do not: two third-party
# setup programs asking for attention at once is confusing at best, and
# Windows Installer serialises them anyway. So the second one waits.
$Script:InstallerQueue   = New-Object System.Collections.ArrayList
$Script:InstallerRunning = $false

function Add-InstallerToQueue {
    param($Job)
    [void]$Script:InstallerQueue.Add($Job)
    if ($Script:InstallerRunning) {
        $Job.Prereq.Ui.Detail.Text = "downloaded, waiting for the other installer to finish"
        $Job.Prereq.Ui.Bar.Style   = 'Marquee'
    }
    Start-NextInstaller
}

function Start-NextInstaller {
    if ($Script:InstallerRunning)            { return }
    if ($Script:InstallerQueue.Count -eq 0)  { return }

    $queued = $Script:InstallerQueue[0]
    $Script:InstallerQueue.RemoveAt(0)
    $Script:InstallerRunning = $true

    $P  = $queued.Prereq
    $row = $P.Ui
    $row.Bar.Style        = 'Marquee'
    $row.Bar.Visible      = $true
    $row.Detail.Text      = "the installer is open; click through it, then come back here"
    $row.Detail.ForeColor = $Script:UI.Muted

    # No silent switches. These are third-party installers whose flags are not
    # ours to assume, and one that silently does the wrong thing is worse than
    # three clicks the user can see.
    [void](Start-ProcessJob -Path $queued.Installer -Label "$($P.Name) installer" `
               -State @{ Prereq = $P; Installer = $queued.Installer } `
               -OnDone $Script:AfterPrereqInstall)
}

$Script:AfterPrereqInstall = {
    param($job, $ok, $err)

    $Script:InstallerRunning = $false
    $P  = $job.Prereq
    $row = $P.Ui

    Remove-Item $job.Installer -Force -ErrorAction SilentlyContinue
    $P.Busy         = $false
    $row.Bar.Style   = 'Blocks'
    $row.Bar.Visible = $false

    Update-PrereqRows
    if (-not $P.Found) {
        $row.Detail.Text      = "still not showing up. Try 'I have it...' and point at it."
        $row.Detail.ForeColor = $Script:UI.Warn
    }

    Start-NextInstaller
}

# Page 1: mesh settings

function Build-ConfigPage {
    $p = New-ContentPanel
    # Longer explanations and separate login fields need more vertical space.
    $p.AutoScroll = $true

    # --- saved configurations -------------------------------------------
    $g1 = New-GroupBox 'New mesh or existing mesh' 16 6 794 82
    $g1.Controls.Add((New-Text 'Provision a radio on an existing mesh' 12 20 360 20 $Script:UI.FontBold))
    $Script:CmbSaved = New-Combo 12 44 250 @()
    $Script:CmbSaved.AccessibleName = 'Saved configuration'
    $g1.Controls.Add($Script:CmbSaved)
    $Script:BtnLoadConfig = New-Btn 'Select mesh' 270 43 112 26 { Load-SelectedConfig }
    $g1.Controls.Add($Script:BtnLoadConfig)
    $g1.Controls.Add((New-Text 'Set up a new mesh' 410 20 360 20 $Script:UI.FontBold))
    $g1.Controls.Add((New-Btn 'New mesh' 410 43 170 26 { New-Configuration }))
    $Script:LblProfileEmpty = New-Text 'No saved meshes yet.' 590 47 190 20 $Script:UI.FontSmall $Script:UI.Muted
    $g1.Controls.Add($Script:LblProfileEmpty)
    $p.Controls.Add($g1)

    # --- EUDs ---------------------------------------------------------
    $g2 = New-GroupBox 'Client devices (EUDs)' 424 96 386 272
    $Script:LblEudGuidance = New-Text 'Wired EUDs are the intended setup for the fullest feature set.' 12 20 362 32 $Script:UI.FontSmall $Script:UI.Muted
    $g2.Controls.Add($Script:LblEudGuidance)
    $g2.Controls.Add((New-Text 'Connection type' 12 61 132 20))
    $Script:CmbEud = New-Combo 148 58 230 @('Wired', 'Wireless', 'Auto')
    $Script:CmbEud.SelectedItem = 'Wired'
    $Script:CmbEud.Add_SelectedIndexChanged({ Update-ConfigEnablement })
    $g2.Controls.Add($Script:CmbEud)

    $g2.Controls.Add((New-Text 'EUD Wi-Fi name' 12 139 132 20))
    $Script:TxtApSsid = New-Input 148 136 230
    $g2.Controls.Add($Script:TxtApSsid)
    $g2.Controls.Add((New-Text 'Each radio adds four characters from its Ethernet MAC address, for example FieldNet-a1b2.' 12 162 370 34 $Script:UI.FontSmall $Script:UI.Muted))

    $g2.Controls.Add((New-Text 'EUD Wi-Fi password' 12 203 132 20))
    $Script:TxtApKey = New-Input 148 200 136
    $g2.Controls.Add($Script:TxtApKey)
    # Letters and digits, not base64. Ten random bytes encode to sixteen
    # base64 characters of which the last two are always '==' padding, which
    # looks like a mistake and is two characters of nothing. This key is the
    # one that gets typed by hand into a phone or a tablet, so it also does
    # without base64's '+' and '/'.
    $g2.Controls.Add((New-Btn 'Generate' 290 199 88 24 {
        $Script:TxtApKey.Text = Generate-Password -length 16
    }))

    $g2.Controls.Add((New-Text 'EUDs per radio' 12 231 132 20))
    $Script:NumEuds          = New-Object System.Windows.Forms.NumericUpDown
    $Script:NumEuds.Location = New-Object System.Drawing.Point((S 148), (S 228))
    $Script:NumEuds.Size     = New-Object System.Drawing.Size((S 60), (S 24))
    $Script:NumEuds.Font     = $Script:UI.Font
    $Script:NumEuds.Minimum  = 1
    $Script:NumEuds.Maximum  = 20
    $Script:NumEuds.Value    = 4
    $Script:NumEuds.Add_ValueChanged({ Update-CapacityLabel })
    $g2.Controls.Add($Script:NumEuds)
    $Script:LblEudMode = New-Text '' 12 86 362 44 $Script:UI.FontSmall $Script:UI.Muted
    $g2.Controls.Add($Script:LblEudMode)
    $p.Controls.Add($g2)

    # --- services --------------------------------------------------------
    $Script:AdvancedPanel = New-Object System.Windows.Forms.Panel
    $Script:AdvancedPanel.Location = New-Object System.Drawing.Point((S 0), (S 488))
    $Script:AdvancedPanel.Size = New-Object System.Drawing.Size((S 818), (S 302))
    $Script:AdvancedPanel.Visible = $false
    $p.Controls.Add($Script:AdvancedPanel)
    $g3 = New-GroupBox 'Services on the radio' 424 0 386 126
    $Script:ChkMtx    = New-Check 'MediaMTX video server'                12 24 360 $false
    $Script:ChkMumble = New-Check 'Mumble voice server (murmur)'         12 48 360 $false
    $Script:ChkVoice  = New-Check 'Mesh push-to-talk (needs an OpenVLM board)' 12 72 360 $true
    $Script:ChkUpdate = New-Check 'Update MANET tools automatically'     12 96 360 $true
    $g3.Controls.AddRange(@($Script:ChkMtx, $Script:ChkMumble, $Script:ChkVoice, $Script:ChkUpdate))
    $Script:AdvancedPanel.Controls.Add($g3)

    # --- mesh ------------------------------------------------------------
    $g4 = New-GroupBox 'Mesh identity' 16 96 398 114
    $g4.Controls.Add((New-Text 'Mesh name' 12 27 124 20))
    $Script:TxtMeshSsid = New-Input 140 24 230
    $g4.Controls.Add($Script:TxtMeshSsid)

    $g4.Controls.Add((New-Text 'Mesh password' 12 55 124 20))
    $Script:TxtMeshKey = New-Input 140 52 144
    $g4.Controls.Add($Script:TxtMeshKey)
    $g4.Controls.Add((New-Btn 'Generate' 290 51 88 24 {
        $bytes = New-Object byte[] 33
        [Security.Cryptography.RNGCryptoServiceProvider]::Create().GetBytes($bytes)
        $Script:TxtMeshKey.Text = [Convert]::ToBase64String($bytes)
    }))

    $g4.Controls.Add((New-Text 'Country' 12 83 124 20))
    $Script:CmbDomain = New-Combo 140 80 100 (Get-ValidRegulatoryDomains | Sort-Object)
    $Script:CmbDomain.SelectedItem = 'US'
    $Script:CmbDomain.Add_SelectedIndexChanged({ Update-DomainNote })
    $g4.Controls.Add($Script:CmbDomain)
    $Script:LblDomainNote = New-Text '' 248 83 138 20 $Script:UI.FontSmall $Script:UI.Muted
    $g4.Controls.Add($Script:LblDomainNote)

    $gChannels = New-GroupBox 'Mesh channel selection' 424 376 386 104
    $Script:ChkAcs = New-Check 'Automatic channel selection (ACS)' 12 24 362 $false
    $gChannels.Controls.Add($Script:ChkAcs)
    $Script:LblChannelNote = New-Text '' 12 50 362 46 $Script:UI.FontSmall $Script:UI.Muted
    $gChannels.Controls.Add($Script:LblChannelNote)
    $Script:ChkAcs.Add_CheckedChanged({ Update-ChannelDescription })
    $p.Controls.Add($gChannels)
    $p.Controls.Add($g4)

    # --- network ---------------------------------------------------------
    $g5 = New-GroupBox 'Addresses' 16 0 398 150
    $g5.Controls.Add((New-Text 'Network CIDR' 12 27 124 20))
    $Script:TxtCidr = New-Input 140 24 140
    $Script:TxtCidr.Text = '10.30.2.0/24'
    $Script:TxtCidr.Add_TextChanged({ Update-CapacityLabel })
    $g5.Controls.Add($Script:TxtCidr)
    $Script:LblCapacity = New-Text '' 12 52 372 44 $Script:UI.FontSmall $Script:UI.Muted
    $g5.Controls.Add($Script:LblCapacity)
    $g5.Controls.Add((New-Text 'Private network range, /16 to /26; for example 10.30.2.0/24.' 12 104 372 40 $Script:UI.FontSmall $Script:UI.Muted))
    $Script:AdvancedPanel.Controls.Add($g5)

    $ots = New-GroupBox 'OpenTAKServer mesh settings' 16 156 794 138
    $Script:ChkOts = New-Check 'Run OpenTAKServer on this mesh?' 12 22 760 $false
    $ots.Controls.Add($Script:ChkOts)
    $ots.Controls.Add((New-Text 'Installs on every radio flashed with this profile. Choose the host later in the web admin page.' 12 48 760 18 $Script:UI.FontSmall $Script:UI.Muted))
    $ots.Controls.Add((New-Text 'TAK clients connect to tak.mesh.local.' 12 76 740 20))
    $ots.Controls.Add((New-Text 'SHA-256 of OTS SHA256SUMS' 12 108 224 20))
    $Script:TxtOtsDigest = New-Input 242 104 498
    $ots.Controls.Add($Script:TxtOtsDigest)
    $Script:ChkOts.Add_CheckedChanged({
        $Script:TxtOtsDigest.Enabled = $Script:ChkOts.Checked
        # A run started offline can take the digest from the bundle it will
        # carry. The whole bundle is checked before any card is written.
        if ($env:MANET_OFFLINE -ne '1') { return }
        $bundle = Get-OtsBundleDir
        if ($Script:ChkOts.Checked -and -not $Script:TxtOtsDigest.Text.Trim() -and $bundle) {
            $sums = Join-Path $bundle 'SHA256SUMS'
            if (Test-Path -LiteralPath $sums) {
                $Script:TxtOtsDigest.Text = (Get-FileHash -LiteralPath $sums -Algorithm SHA256).Hash.ToLowerInvariant()
            }
        }
    })
    $Script:TxtOtsDigest.Enabled = $false
    $Script:AdvancedPanel.Controls.Add($ots)

    # --- SSH account -----------------------------------------------------
    $g6 = New-GroupBox 'SSH login' 16 218 398 94
    $g6.Controls.Add((New-Text 'SSH username' 12 27 124 20))
    $Script:TxtRadioUser = New-Input 140 24 230
    $Script:TxtRadioUser.Text = 'radio'
    $g6.Controls.Add($Script:TxtRadioUser)
    $g6.Controls.Add((New-Text 'SSH password' 12 59 124 20))
    $Script:TxtRadioPw = New-Input 140 56 230
    $Script:TxtRadioPw.Text = 'radio'
    $g6.Controls.Add($Script:TxtRadioPw)

    $p.Controls.Add($g6)

    # A full-width heading identifies this separate password without clipping.
    $g7 = New-GroupBox 'Web interface admin password' 16 320 398 78
    $Script:TxtAdminPw = New-Input 12 24 272
    $g7.Controls.Add($Script:TxtAdminPw)
    $g7.Controls.Add((New-Btn 'Generate' 290 23 88 24 {
        $Script:TxtAdminPw.Text = Generate-Password -length 10
    }))
    $g7.Controls.Add((New-Text 'Used to change settings on the web management page.' 12 52 372 18 $Script:UI.FontSmall $Script:UI.Muted))
    $p.Controls.Add($g7)
    $Script:BtnAdvanced = New-Btn 'Show services and addressing' 16 442 280 28 { Toggle-AdvancedSettings }
    $p.Controls.Add($Script:BtnAdvanced)

    # The save controls are hosted in the fixed footer, outside the scroll viewport.
    $Script:ConfigSaveBar = New-Object System.Windows.Forms.Panel
    $Script:ConfigSaveBar.Size = New-Object System.Drawing.Size((S 838), (S 56))
    $Script:ConfigSaveBar.Controls.Add((New-Text 'Mesh name' 20 18 110 20))
    $Script:TxtSaveName = New-Input 132 14 180
    $Script:TxtSaveName.AccessibleName = 'Configuration file name'
    $Script:ConfigSaveBar.Controls.Add($Script:TxtSaveName)
    $Script:ConfigSaveBar.Controls.Add((New-Btn 'Save' 320 13 80 28 { [void](Save-ConfigFromPage) }))
    $Script:LblSaveNote = New-Text 'New configuration; not saved yet.' 414 10 400 42 $Script:UI.FontSmall $Script:UI.Muted
    $Script:ConfigSaveBar.Controls.Add($Script:LblSaveNote)
    $Script:ConfigFields = [ordered]@{
        TxtMeshSsid='Mesh name'; TxtMeshKey='Mesh password'; CmbDomain='Country'; ChkAcs='Automatic channel selection (ACS)'
        CmbEud='EUD connection type'; TxtApSsid='EUD Wi-Fi name'; TxtApKey='EUD Wi-Fi password'; NumEuds='EUDs per radio'
        TxtRadioUser='SSH username'; TxtRadioPw='SSH password'; TxtAdminPw='Web interface admin password'
        TxtCidr='Network CIDR'; ChkMtx='MediaMTX video server'; ChkMumble='Mumble voice server'; ChkVoice='Mesh push-to-talk'; ChkUpdate='Automatic MANET updates'
        ChkOts='Run OpenTAKServer on this mesh?'; TxtOtsDigest='SHA-256 of OTS SHA256SUMS'
    }
    $Script:ConfigErrors = New-Object System.Windows.Forms.ErrorProvider
    $Script:ConfigErrors.ContainerControl = $Script:Form
    $Script:ConfigErrors.BlinkStyle = 'NeverBlink'
    $tab = 0
    foreach ($key in $Script:ConfigFields.Keys) {
        $control = Get-Variable -Scope Script -Name $key -ValueOnly
        $control.AccessibleName = $Script:ConfigFields[$key]
        $control.TabIndex = $tab++
        if ($control -is [System.Windows.Forms.CheckBox]) { $control.Add_CheckedChanged({ param($sender, $eventArgs) $Script:ConfigErrors.SetError($sender, ''); Update-ConfigSaveState }) }
        elseif ($control -is [System.Windows.Forms.NumericUpDown]) { $control.Add_ValueChanged({ param($sender, $eventArgs) $Script:ConfigErrors.SetError($sender, ''); Update-ConfigSaveState }) }
        elseif ($control -is [System.Windows.Forms.ComboBox]) { $control.Add_SelectedIndexChanged({ param($sender, $eventArgs) $Script:ConfigErrors.SetError($sender, ''); Update-ConfigSaveState }) }
        else { $control.Add_TextChanged({ param($sender, $eventArgs) $Script:ConfigErrors.SetError($sender, ''); Update-ConfigSaveState }) }
    }
    $g1.TabIndex = 0
    $g4.TabIndex = 1
    $g2.TabIndex = 2
    $g6.TabIndex = 3
    $g7.TabIndex = 4
    $gChannels.TabIndex = 5
    $Script:BtnAdvanced.TabIndex = 6
    $Script:AdvancedPanel.TabIndex = 7
    foreach ($group in @($g2, $g4, $g7)) {
        foreach ($button in $group.Controls) {
            if ($button -is [System.Windows.Forms.Button] -and $button.Text -eq 'Generate') {
                $button.AccessibleName = switch ($group.Text) {
                    'Client devices (EUDs)' { 'Generate EUD Wi-Fi password' }
                    'Mesh identity' { 'Generate mesh password' }
                    default { 'Generate web interface admin password' }
                }
            }
        }
    }
    $Script:ConfigDefaults = Get-ConfigState
    $Script:SavedConfigSnapshot = $null

    return $p
}

function Update-DomainNote {
    $d = [string]$Script:CmbDomain.SelectedItem
    if (-not $d) { return }
    $halow = Get-HalowRegulatoryDomain -wifiDomain $d
    $Script:LblDomainNote.Text = if ($halow -ne $d) { "HaLow region: $halow" } else { '' }
}

function Update-ConfigEnablement {
    $wireless = ([string]$Script:CmbEud.SelectedItem) -in @('Wireless', 'Auto')
    foreach ($c in @($Script:TxtApSsid, $Script:TxtApKey, $Script:NumEuds)) { $c.Enabled = $wireless }

    # Wireless EUD mode always uses the stored mesh channel plan.
    $Script:ChkAcs.Visible = $true
    $Script:ChkAcs.Enabled = ([string]$Script:CmbEud.SelectedItem) -ne 'Wireless'
    if (-not $Script:ChkAcs.Enabled) { $Script:ChkAcs.Checked = $false }
    Update-ChannelDescription
    Update-CapacityLabel
}

function Update-EudDescription {
    $limitedAuto = ([string]$Script:CmbEud.SelectedItem -eq 'Auto') -and $Script:ChkAcs.Checked
    $Script:LblEudMode.ForeColor = if ($limitedAuto) { $Script:UI.Bad } else { $Script:UI.Muted }
    $Script:LblEudMode.Text = switch ([string]$Script:CmbEud.SelectedItem) {
        'Wired' { 'EUDs connect by Ethernet. The EUD access point is off.' }
        'Wireless' { 'The EUD access point stays on. Wired EUDs can also connect.' }
        default {
            if ($Script:ChkAcs.Checked) {
                'Automatic channel selection limits Auto mode. The EUD AP requires this radio on Ethernet as a gateway, with no wired EUD.'
            } else { 'Runs an access point for wireless EUDs when no wired EUD is attached. A wired EUD takes priority.' }
        }
    }
}

function Update-ChannelDescription {
    if (-not $Script:LblChannelNote) { return }
    Update-EudDescription
    $mode = [string]$Script:CmbEud.SelectedItem
    $Script:LblChannelNote.Text = 'When enabled, nodes scan and agree on mesh channels. When disabled, nodes use the stored mesh channel plan.'
    if ($mode -eq 'Wireless') { $Script:LblChannelNote.Text += ' Unavailable in Wireless EUD mode.' }
}

function Update-CapacityLabel {
    $wireless = ([string]$Script:CmbEud.SelectedItem) -in @('Wireless', 'Auto')
    $maxEuds  = if ($wireless) { [int]$Script:NumEuds.Value } else { 0 }
    $cap = Calculate-Capacity -cidr $Script:TxtCidr.Text -maxEuds $maxEuds

    if (-not $cap) {
        $Script:LblCapacity.Text      = 'Not a valid range yet. Use something like 10.30.2.0/24.'
        $Script:LblCapacity.ForeColor = $Script:UI.Muted
        return
    }
    $Script:LblCapacity.Text = ("Room for {0} nodes, {1} EUD addresses, {2} reserved for services." -f `
                                $cap.MaxNodes, $cap.EudPool, $cap.Services)
    $Script:LblCapacity.ForeColor = if ($cap.MaxNodes -lt 5) { $Script:UI.Warn } else { $Script:UI.Muted }
    if ($cap.MaxNodes -lt 5) {
        $Script:LblCapacity.Text += "`r`nThat is very few nodes. Use a bigger range or fewer EUDs per node."
    }
}

function Toggle-AdvancedSettings {
    $Script:AdvancedPanel.Visible = -not $Script:AdvancedPanel.Visible
    $Script:BtnAdvanced.Text = if ($Script:AdvancedPanel.Visible) { 'Hide services and addressing' } else { 'Show services and addressing' }
    $height = if ($Script:AdvancedPanel.Visible) { $Script:AdvancedPanel.Bottom } else { S 480 }
    $Script:Pages.Config.AutoScrollMinSize = New-Object System.Drawing.Size((S 818), $height)
    $Script:Pages.Config.PerformLayout()
    if ($Script:AdvancedPanel.Visible) { $Script:Pages.Config.ScrollControlIntoView($Script:AdvancedPanel) }
}

function Get-ConfigState {
    $state = [ordered]@{}
    foreach ($key in $Script:ConfigFields.Keys) {
        $control = Get-Variable -Scope Script -Name $key -ValueOnly
        $state[$key] = if ($control -is [System.Windows.Forms.CheckBox]) { $control.Checked }
            elseif ($control -is [System.Windows.Forms.NumericUpDown]) { $control.Value }
            elseif ($control -is [System.Windows.Forms.ComboBox]) { [string]$control.SelectedItem }
            else { $control.Text }
    }
    return $state
}

function Test-ConfigUnsaved {
    return ($null -eq $Script:SavedConfigSnapshot -or
        (ConvertTo-Json -InputObject (Get-ConfigState) -Compress) -cne $Script:SavedConfigSnapshot)
}

function Update-ConfigSaveState {
    if ($Script:ConfigUpdating -or -not $Script:ConfigFields) { return }
    $Script:LblSaveNote.Text = if (Test-ConfigUnsaved) { 'Unsaved changes. Save to reuse these settings.' } else { "Saved configuration: $($Script:LoadedConfig)" }
    $Script:LblSaveNote.ForeColor = if (Test-ConfigUnsaved) { $Script:UI.Warn } else { $Script:UI.Good }
}

function Confirm-ReplaceConfig {
    if (-not (Test-ConfigUnsaved)) { return $true }
    # The untouched initial form has nothing to lose.
    if ((ConvertTo-Json -InputObject (Get-ConfigState) -Compress) -ceq
        (ConvertTo-Json -InputObject $Script:ConfigDefaults -Compress)) { return $true }
    return ([System.Windows.Forms.MessageBox]::Show($Script:Form,
        'Replace the unsaved settings currently in this form?', 'Unsaved settings', 'YesNo', 'Warning') -eq 'Yes')
}

function New-Configuration {
    if (-not (Confirm-ReplaceConfig)) { return }
    $Script:ConfigUpdating = $true
    try {
        foreach ($key in $Script:ConfigFields.Keys) {
            $control = Get-Variable -Scope Script -Name $key -ValueOnly
            $value = $Script:ConfigDefaults[$key]
            if ($control -is [System.Windows.Forms.CheckBox]) { $control.Checked = $value }
            elseif ($control -is [System.Windows.Forms.NumericUpDown]) { $control.Value = $value }
            elseif ($control -is [System.Windows.Forms.ComboBox]) { $control.SelectedItem = $value }
            else { $control.Text = $value }
        }
        $Script:TxtSaveName.Clear()
        $Script:TxtSaveName.ReadOnly = $false
        $Script:LoadedConfig = $null
        $Script:MESH_PROFILE = $null
        $Script:LegacyMeshSelected = $false
        if ($Script:MESH_CA_PASSWORD) { $Script:MESH_CA_PASSWORD.Dispose(); $Script:MESH_CA_PASSWORD = $null }
        $Script:SavedConfigSnapshot = $null
        Update-ConfigEnablement
        Update-DomainNote
    } finally { $Script:ConfigUpdating = $false }
    Update-ConfigSaveState
    $Script:Pages.Config.ScrollControlIntoView($Script:TxtMeshSsid.Parent)
    [void]$Script:TxtMeshSsid.Focus()
}

function Update-SavedConfigList {
    $selected = [string]$Script:CmbSaved.SelectedItem
    $Script:CmbSaved.Items.Clear()
    $Script:MeshProfiles = @{}
    foreach ($profile in @(Get-MeshProfiles)) {
        $Script:MeshProfiles[$profile.Label] = $profile
        [void]$Script:CmbSaved.Items.Add($profile.Label)
    }
    $hasSaved = $Script:CmbSaved.Items.Count -gt 0
    $Script:CmbSaved.Enabled = $hasSaved
    $Script:BtnLoadConfig.Enabled = $hasSaved
    $Script:LblProfileEmpty.Visible = -not $hasSaved
    if ($hasSaved) {
        if ($Script:CmbSaved.Items.Contains($selected)) { $Script:CmbSaved.SelectedItem = $selected }
        else { $Script:CmbSaved.SelectedIndex = 0 }
    }
}

function Load-SelectedConfig {
    $name = [string]$Script:CmbSaved.SelectedItem
    if (-not $name) { return }
    $profile = $Script:MeshProfiles[$name]
    if (-not $profile) { return }

    if (-not (Confirm-ReplaceConfig)) { return }
    $Script:ConfigUpdating = $true
    try {
        Load-Config -ConfigFile $profile.Config
        Copy-EngineToPage
    } finally { $Script:ConfigUpdating = $false }
    if ($Script:MESH_CA_PASSWORD) { $Script:MESH_CA_PASSWORD.Dispose(); $Script:MESH_CA_PASSWORD = $null }
    $Script:MESH_PROFILE = $profile.Directory
    $Script:LegacyMeshSelected = -not $profile.Directory
    $name = $profile.Name
    $Script:ConfigErrors.Clear()
    $Script:SavedConfigSnapshot = ConvertTo-Json -InputObject (Get-ConfigState) -Compress
    $Script:LoadedConfig = $name
    $Script:TxtSaveName.Text = $name
    $Script:TxtSaveName.ReadOnly = [bool]$profile.Directory
    $Script:LblSaveNote.Text = "Loaded '$name'."
    $Script:LblSaveNote.ForeColor = $Script:UI.Good
}

# Save and Next validate identically, so they say the same thing. The typed
# parameter also turns a lone problem back into a one-element array, which is
# the shape the caller is entitled to expect.
function Show-ConfigProblems {
    param([string[]]$Problems)
    $Script:ConfigErrors.Clear()
    $first = $null
    foreach ($problem in $Problems) {
        $field = switch -Regex ($problem) {
            'EUD Wi-Fi needs' { 'TxtApSsid'; break }
            'EUD Wi-Fi password' { 'TxtApKey'; break }
            'mesh needs' { 'TxtMeshSsid'; break }
            'mesh password' { 'TxtMeshKey'; break }
            'country' { 'CmbDomain'; break }
            'OTS requires' { 'TxtOtsDigest'; break }
            'range|prefix|address' { 'TxtCidr'; break }
            default { 'TxtRadioUser' }
        }
        $control = Get-Variable -Scope Script -Name $field -ValueOnly
        $Script:ConfigErrors.SetError($control, $problem)
        $Script:ConfigErrors.SetIconAlignment($control, 'MiddleLeft')
        if (-not $first) { $first = $control }
    }
    $Script:LblSaveNote.Text = "Fix $($Problems.Count) setting(s): $($Problems[0])"
    $Script:LblSaveNote.ForeColor = $Script:UI.Bad
    if ($first) {
        if ($Script:AdvancedPanel.Contains($first) -and -not $Script:AdvancedPanel.Visible) { Toggle-AdvancedSettings }
        $Script:Pages.Config.ScrollControlIntoView($first.Parent)
        [void]$first.Focus()
    }
}

function Read-MeshCaPasswordForGui {
    param([switch]$NewMesh)
    $dialog = New-Object System.Windows.Forms.Form
    $dialog.Text = if ($NewMesh) { 'Set the mesh CA password' } else { 'Unlock the mesh CA' }
    $dialog.ClientSize = New-Object System.Drawing.Size((S 420), (S 160))
    $dialog.StartPosition = 'CenterParent'
    $dialog.FormBorderStyle = 'FixedDialog'
    $dialog.MaximizeBox = $false
    $dialog.MinimizeBox = $false
    $dialog.Controls.Add((New-Text 'Mesh CA password' 12 20 145 22))
    $password = New-Input 160 17 245
    $password.UseSystemPasswordChar = $true
    $password.AccessibleName = 'Mesh CA password'
    $dialog.Controls.Add($password)
    if ($NewMesh) {
        $dialog.Controls.Add((New-Text 'Repeat password' 12 55 145 22))
        $repeat = New-Input 160 52 245
        $repeat.UseSystemPasswordChar = $true
        $repeat.AccessibleName = 'Repeat mesh CA password'
        $dialog.Controls.Add($repeat)
    }
    $confirm = {
        if ($password.Text.Length -lt 12) {
            [void][System.Windows.Forms.MessageBox]::Show($dialog, 'Use at least 12 characters.', 'Mesh CA password')
        } elseif ($NewMesh -and $password.Text -cne $repeat.Text) {
            [void][System.Windows.Forms.MessageBox]::Show($dialog, 'The passwords do not match.', 'Mesh CA password')
        } else {
            $dialog.DialogResult = [System.Windows.Forms.DialogResult]::OK
        }
    }
    $ok = New-Btn 'OK' 230 109 82 29 ($confirm.GetNewClosure())
    $cancel = New-Btn 'Cancel' 321 109 82 29 {}
    $cancel.DialogResult = [System.Windows.Forms.DialogResult]::Cancel
    $dialog.Controls.Add($ok)
    $dialog.Controls.Add($cancel)
    $dialog.AcceptButton = $ok
    $dialog.CancelButton = $cancel
    try {
        if ($dialog.ShowDialog($Script:Form) -eq [System.Windows.Forms.DialogResult]::OK) {
            return ConvertTo-SecureString $password.Text -AsPlainText -Force
        }
    } finally {
        $password.Clear()
        if ($NewMesh) { $repeat.Clear() }
        $dialog.Dispose()
    }
}

function Save-ConfigFromPage {
    $name = $Script:TxtSaveName.Text.Trim()
    if (-not $name) {
        [void]$Script:TxtSaveName.Focus()
        $Script:LblSaveNote.Text = 'Give it a name first.'
        $Script:LblSaveNote.ForeColor = $Script:UI.Bad
        return $false
    }
    if ($name -match '[\\/:*?"<>|]') {
        $Script:LblSaveNote.Text = 'That name has characters Windows will not allow in a file.'
        $Script:LblSaveNote.ForeColor = $Script:UI.Bad
        return $false
    }
    $problems = @(Copy-PageToEngine)
    if ($problems.Count -gt 0) {
        $Script:LblSaveNote.Text = if ($problems.Count -eq 1) {
            "Not saved: $($problems[0])"
        } else {
            "Not saved: $($problems.Count) settings need fixing"
        }
        $Script:LblSaveNote.ForeColor = $Script:UI.Bad
        Show-ConfigProblems $problems
        return $false
    }

    try {
        $directory = Get-MeshProfilePath $name
        if ($Script:MESH_PROFILE -and $directory -ne $Script:MESH_PROFILE) {
            throw 'Keep the selected mesh name, or choose New mesh to create a separate CA.'
        }
        if ($directory -eq $Script:MESH_PROFILE) {
            $file = Join-Path $directory 'config.conf'
            $stage = Join-Path $directory ('.settings-' + [guid]::NewGuid().ToString('N'))
            try {
                Save-Config -ConfigFile $stage
                [IO.File]::Replace($stage, $file, $null)
            } finally {
                if ([IO.File]::Exists($stage)) { [IO.File]::Delete($stage) }
            }
        } else {
            if (Test-Path -LiteralPath $directory) { throw 'Select that existing mesh before editing its settings.' }
            if ($Script:LegacyMeshSelected) {
                $result = [System.Windows.Forms.MessageBox]::Show($Script:Form,
                    "This legacy profile has settings only. If a CA already exists, restore its mesh folder.`r`n`r`nInitialize the first CA for this mesh?",
                    'Import legacy mesh', 'YesNo', 'Question')
                if ($result -ne 'Yes') { return $false }
            }
            $secret = Read-MeshCaPasswordForGui -NewMesh
            if (-not $secret) { return $false }
            if ($Script:MESH_CA_PASSWORD) { $Script:MESH_CA_PASSWORD.Dispose(); $Script:MESH_CA_PASSWORD = $null }
            try { Initialize-MeshProfile -Name $name -Password $secret }
            catch { $secret.Dispose(); throw }
            $Script:LegacyMeshSelected = $false
        }
    } catch {
        $Script:LblSaveNote.Text = "Could not save: $($_.Exception.Message)"
        $Script:LblSaveNote.ForeColor = $Script:UI.Bad
        return $false
    }
    $Script:LoadedConfig = $name
    $Script:TxtSaveName.ReadOnly = $true
    $Script:SavedConfigSnapshot = ConvertTo-Json -InputObject (Get-ConfigState) -Compress
    $Script:ConfigErrors.Clear()
    Update-SavedConfigList
    $Script:CmbSaved.SelectedItem = $name
    $Script:LblSaveNote.Text = "Saved as '$name'."
    $Script:LblSaveNote.ForeColor = $Script:UI.Good
    return $true
}

# Page -> engine variables. Returns the list of things that are wrong, so the
# same checks run whether the user pressed Save or Next.
function Copy-PageToEngine {
    $problems = New-Object System.Collections.ArrayList

    $Script:EUD_CONNECTION = ([string]$Script:CmbEud.SelectedItem).ToLower()
    $wireless = $Script:EUD_CONNECTION -in @('wireless', 'auto')

    if ($wireless) {
        $Script:LAN_AP_SSID = $Script:TxtApSsid.Text.Trim()
        $Script:LAN_AP_KEY  = $Script:TxtApKey.Text
        $Script:MAX_EUDS_PER_NODE = [int]$Script:NumEuds.Value
        if (-not $Script:LAN_AP_SSID) { [void]$problems.Add('the EUD Wi-Fi needs a name') }
        if ($Script:LAN_AP_KEY.Length -lt 8 -or $Script:LAN_AP_KEY.Length -gt 63) {
            [void]$problems.Add('the EUD Wi-Fi password must be 8 to 63 characters')
        }
    } else {
        $Script:LAN_AP_SSID = ''
        $Script:LAN_AP_KEY  = ''
        $Script:MAX_EUDS_PER_NODE = 0
    }

    $Script:INSTALL_MEDIAMTX = if ($Script:ChkMtx.Checked)    { 'y' } else { 'n' }
    $Script:INSTALL_MUMBLE   = if ($Script:ChkMumble.Checked) { 'y' } else { 'n' }
    $Script:OTS_HOST = ''
    $Script:OTS_BUNDLE_HASH = ''
    if ($Script:ChkOts.Checked) {
        $Script:OTS_HOST = 'tak.mesh.local'
        $Script:OTS_BUNDLE_HASH = $Script:TxtOtsDigest.Text.Trim()
        try { Test-MeshOtsOptions $Script:OTS_HOST $Script:OTS_BUNDLE_HASH }
        catch { [void]$problems.Add($_.Exception.Message) }
    }
    $Script:VOICE_ENABLED    = if ($Script:ChkVoice.Checked)  { 'y' } else { 'n' }
    $Script:AUTO_UPDATE      = if ($Script:ChkUpdate.Checked) { 'y' } else { 'n' }
    $Script:AUTO_CHANNEL     = if ($Script:ChkAcs.Checked -and $Script:EUD_CONNECTION -ne 'wireless') { 'y' } else { 'n' }

    $Script:MESH_SSID    = $Script:TxtMeshSsid.Text.Trim()
    $Script:MESH_SAE_KEY = $Script:TxtMeshKey.Text
    if (-not $Script:MESH_SSID) { [void]$problems.Add('the mesh needs a name') }
    if ($Script:MESH_SAE_KEY.Length -lt 8 -or $Script:MESH_SAE_KEY.Length -gt 63) {
        [void]$problems.Add('the mesh password must be 8 to 63 characters')
    }

    $domain = Test-RegulatoryDomain -domain ([string]$Script:CmbDomain.SelectedItem)
    if ($domain) {
        $Script:REGULATORY_DOMAIN       = $domain
        $Script:HALOW_REGULATORY_DOMAIN = Get-HalowRegulatoryDomain -wifiDomain $domain
    } else {
        [void]$problems.Add('pick a country')
    }

    # The same rules Ask-LanCidr enforces on the console: private space only,
    # and a prefix that leaves a usable mesh without wasting a /8.
    $cidr = $Script:TxtCidr.Text.Trim()
    if ($cidr -notmatch '^\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}/(\d{1,2})$') {
        [void]$problems.Add('the address range must look like 10.30.2.0/24')
    } else {
        $prefix = [int]$Matches[1]
        $octets = ($cidr -split '/')[0] -split '\.'
        $o1 = [int]$octets[0]; $o2 = [int]$octets[1]
        $isPrivate = ($o1 -eq 10) -or ($o1 -eq 172 -and $o2 -ge 16 -and $o2 -le 31) -or ($o1 -eq 192 -and $o2 -eq 168)
        if ($prefix -lt 16 -or $prefix -gt 26) {
            [void]$problems.Add('the range prefix must be between /16 and /26')
        } elseif (-not $isPrivate) {
            [void]$problems.Add('the range must be private (10.x, 172.16-31.x or 192.168.x)')
        } elseif (($octets | Where-Object { [int]$_ -gt 255 }).Count -gt 0) {
            [void]$problems.Add('that is not a valid address')
        } else {
            $Script:LAN_CIDR_BLOCK = $cidr
        }
    }

    $Script:RADIO_USER = $Script:TxtRadioUser.Text
    if (-not (Test-SshUsername $Script:RADIO_USER)) { [void]$problems.Add($Script:SshUsernameHelp) }
    $Script:RADIO_PW = if ($Script:TxtRadioPw.Text) { $Script:TxtRadioPw.Text } else { 'radio' }
    if (-not $Script:TxtAdminPw.Text) { $Script:TxtAdminPw.Text = Generate-Password -length 10 }
    $Script:ADMIN_PW = $Script:TxtAdminPw.Text

    # Both callers wrap this in @(). That is what stops a lone problem coming
    # back as a bare string, whose [0] would be its first letter: the
    # "Fix the settings first: t" report. A comma here as well would nest it.
    return $problems.ToArray()
}

# Engine variables -> page, after Load-Config has read a saved file.
function Copy-EngineToPage {
    $Script:CmbEud.SelectedItem = switch ($Script:EUD_CONNECTION) {
        'wired'    { 'Wired' }
        'wireless' { 'Wireless' }
        default    { 'Auto' }
    }
    $Script:TxtApSsid.Text  = $Script:LAN_AP_SSID
    $Script:TxtApKey.Text   = $Script:LAN_AP_KEY
    if ($Script:MAX_EUDS_PER_NODE -ge 1 -and $Script:MAX_EUDS_PER_NODE -le 20) {
        $Script:NumEuds.Value = $Script:MAX_EUDS_PER_NODE
    }
    $Script:ChkMtx.Checked    = ($Script:INSTALL_MEDIAMTX -eq 'y')
    $Script:ChkMumble.Checked = ($Script:INSTALL_MUMBLE   -eq 'y')
    $Script:ChkOts.Checked = [bool]($Script:OTS_HOST -or $Script:OTS_BUNDLE_HASH)
    $Script:TxtOtsDigest.Text = $Script:OTS_BUNDLE_HASH
    $Script:ChkVoice.Checked  = ($Script:VOICE_ENABLED    -eq 'y')
    $Script:ChkUpdate.Checked = ($Script:AUTO_UPDATE      -ne 'n')
    $Script:TxtMeshSsid.Text  = $Script:MESH_SSID
    $Script:TxtMeshKey.Text   = $Script:MESH_SAE_KEY
    if ($Script:REGULATORY_DOMAIN) { $Script:CmbDomain.SelectedItem = $Script:REGULATORY_DOMAIN }
    if ($Script:LAN_CIDR_BLOCK)    { $Script:TxtCidr.Text = $Script:LAN_CIDR_BLOCK }
    $Script:TxtRadioUser.Text = $Script:RADIO_USER
    $Script:TxtRadioPw.Text = $Script:RADIO_PW
    $Script:TxtAdminPw.Text = $Script:ADMIN_PW
    Update-ConfigEnablement
    $Script:ChkAcs.Checked = ($Script:AUTO_CHANNEL -eq 'y')
    Update-DomainNote
    Update-CapacityLabel
}

# Page 4: operator setup scripts

# Widen each column to whatever it is actually showing, but never below the
# width it was laid out with. A Details list view silently truncates with an
# ellipsis, so a reason that does not fit simply is not readable, and the
# operator has no way to see the rest. Overflowing into a horizontal scrollbar
# is the lesser evil.
function Expand-ListViewColumns {
    param($List, [int[]]$Minimums)

    if (-not $List -or $List.Items.Count -eq 0) { return }
    for ($i = 0; $i -lt $List.Columns.Count; $i++) {
        $floor = if ($i -lt $Minimums.Count) { S $Minimums[$i] } else { 0 }
        try {
            $List.AutoResizeColumn($i, [System.Windows.Forms.ColumnHeaderAutoResizeStyle]::ColumnContent)
        } catch { }
        if ($List.Columns[$i].Width -lt $floor) { $List.Columns[$i].Width = $floor }
    }
}

function Build-ScriptsPage {
    $p = New-ContentPanel

    $Script:LvScripts               = New-Object System.Windows.Forms.ListView
    $Script:LvScripts.Location      = New-Object System.Drawing.Point((S 20), (S 72))
    $Script:LvScripts.Size          = New-Object System.Drawing.Size((S 798), (S 210))
    $Script:LvScripts.View          = 'Details'
    $Script:LvScripts.FullRowSelect = $true
    $Script:LvScripts.GridLines     = $false
    $Script:LvScripts.Font          = $Script:UI.Font
    [void]$Script:LvScripts.Columns.Add('File', (S 210))
    [void]$Script:LvScripts.Columns.Add('Status', (S 85))
    [void]$Script:LvScripts.Columns.Add('Why', (S 495))
    $p.Controls.Add($Script:LvScripts)

    # Shown only while a check is running. Marquee rather than a percentage:
    # what takes the time is a parser starting, not a measurable amount of
    # work, so a bar that crawled to 40% and sat there would be a worse lie
    # than one that simply says something is happening.
    $Script:ScriptsProgress          = New-Object System.Windows.Forms.ProgressBar
    $Script:ScriptsProgress.Location = New-Object System.Drawing.Point((S 20), (S 320))
    $Script:ScriptsProgress.Size     = New-Object System.Drawing.Size((S 798), (S 12))
    $Script:ScriptsProgress.Style    = 'Marquee'
    $Script:ScriptsProgress.MarqueeAnimationSpeed = 30
    $Script:ScriptsProgress.Visible  = $false
    $p.Controls.Add($Script:ScriptsProgress)

    $Script:LblScriptsSummary = New-Text '' 20 14 798 50 $Script:UI.Font $Script:UI.Text
    $p.Controls.Add($Script:LblScriptsSummary)
    $Script:ChkIgnoredScripts = New-Check 'Show ignored files and documentation' 20 290 600 $false
    $Script:ChkIgnoredScripts.Add_CheckedChanged({ Update-ScriptReportView })
    $p.Controls.Add($Script:ChkIgnoredScripts)
    $Script:LblScriptsEmpty = New-Text 'Custom setup scripts are optional. Use Open the folder to add one, then Check again.' 30 104 760 60 $Script:UI.Font $Script:UI.Muted
    $p.Controls.Add($Script:LblScriptsEmpty)

    $warn = New-Text ('These are written into the card unencrypted and are not deleted afterwards. ' +
                      'Anyone who reads the card reads them, so keep private keys and long-lived secrets out.') 20 342 798 36 $Script:UI.FontSmall $Script:UI.Warn
    $p.Controls.Add($warn)

    $Script:BtnOpenScripts = New-Btn 'Open the folder' 20 390 140 28 {
        if (-not (Test-Path $ADDITIONAL_SCRIPTS_DIR)) { New-Item -ItemType Directory -Path $ADDITIONAL_SCRIPTS_DIR | Out-Null }
        Start-Process explorer.exe $ADDITIONAL_SCRIPTS_DIR
    }
    $p.Controls.Add($Script:BtnOpenScripts)

    $Script:BtnCheckScripts = New-Btn 'Check again' 170 390 140 28 { Update-ScriptsPage }
    $p.Controls.Add($Script:BtnCheckScripts)

    return $p
}

function Update-ScriptsPage {
    $Script:LvScripts.Items.Clear()

    # Re-entrant otherwise: the pump below lets Check again be clicked while a
    # check is already running.
    if ($Script:ScriptsChecking) { return }
    $Script:ScriptsChecking = $true

    # Checking runs a parser per file on this thread, so the window would
    # otherwise stop painting for as long as that takes. The bar moves and the
    # line underneath names the file, and the pump in the callback is what
    # keeps both alive.
    $Script:LblScriptsSummary.Text      = 'Looking in the folder...'
    $Script:LblScriptsSummary.ForeColor = $Script:UI.Muted
    $Script:ScriptsProgress.Visible     = $true
    $Script:BtnCheckScripts.Enabled     = $false
    $Script:BtnOpenScripts.Enabled      = $false
    $Script:BtnNext.Enabled             = $false
    $Script:BtnBack.Enabled             = $false
    [System.Windows.Forms.Application]::DoEvents()

    $onProgress = {
        param($index, $total, $name)
        $Script:LblScriptsSummary.Text = "Checking $name  ($index of $total)"
        [System.Windows.Forms.Application]::DoEvents()
    }

    # Reading a directory of other people's files is the likeliest thing here
    # to go wrong in a way nobody predicted, and it must not take the window
    # with it: the operator can fix a file and press the button again.
    try {
        $Script:ScriptReport = Get-AdditionalScriptReport -OnProgress $onProgress
    } catch {
        $path = Write-CrashLog -Problem $_ -Context 'reading the additional-scripts folder'
        $Script:LblScriptsSummary.Text = "Could not read that folder: $($_.Exception.Message)  Details in $path"
        $Script:LblScriptsSummary.ForeColor = $Script:UI.Bad
        $Script:ScriptReport = $null
        $Script:ADDITIONAL_SCRIPTS = @()
        Reset-ScriptsPageBusy
        Update-Nav
        return
    }

    Update-ScriptReportView

    $rep = $Script:ScriptReport
    if ($rep.Accepted.Count -eq 0 -and -not $rep.Failed -and -not $rep.OverMax) {
        $Script:LblScriptsSummary.Text = 'No custom scripts added. You can continue.'
        $Script:LblScriptsSummary.ForeColor = $Script:UI.Muted
    } elseif ($rep.Failed) {
        $Script:LblScriptsSummary.Text = "One or more scripts will not run as written. Nothing is flashed until they are fixed or renamed to .disabled."
        $Script:LblScriptsSummary.ForeColor = $Script:UI.Bad
    } elseif ($rep.OverMax) {
        $Script:LblScriptsSummary.Text = "$($rep.TotalBytes) bytes is over the $($rep.MaxBytes)-byte limit. Have a script download the bulk on the node instead; it has internet before these run."
        $Script:LblScriptsSummary.ForeColor = $Script:UI.Bad
    } else {
        $n = $rep.Accepted.Count
        $Script:LblScriptsSummary.Text = "$n script(s) will be embedded and run once as root on each node, after setup finishes."
        if ($rep.OverWarn) { $Script:LblScriptsSummary.Text += "  That is $($rep.TotalBytes) bytes, which is a lot to bake into an image." }
        $Script:LblScriptsSummary.ForeColor = if ($rep.OverWarn) { $Script:UI.Warn } else { $Script:UI.Good }
    }

    # Same variable the console flow sets, and what Add-AdditionalScriptsBlock reads.
    $Script:ADDITIONAL_SCRIPTS = if ($rep.Failed -or $rep.OverMax) { @() } else { $rep.Accepted }
    Reset-ScriptsPageBusy
    Update-Nav
}

function Update-ScriptReportView {
    $Script:LvScripts.Items.Clear()
    foreach ($r in $Script:ScriptReport.Results) {
        if ($r.Verdict -eq 'SKIP' -and -not $Script:ChkIgnoredScripts.Checked) { continue }
        $item = New-Object System.Windows.Forms.ListViewItem($r.Name)
        [void]$item.SubItems.Add($(switch ($r.Verdict) { 'OK' { 'will run' } 'SKIP' { 'ignored' } 'FAIL' { 'BROKEN' } }))
        [void]$item.SubItems.Add($r.Reason)
        $item.ForeColor = switch ($r.Verdict) { 'OK' { $Script:UI.Good } 'SKIP' { $Script:UI.Muted } 'FAIL' { $Script:UI.Bad } }
        [void]$Script:LvScripts.Items.Add($item)
    }

    Expand-ListViewColumns -List $Script:LvScripts -Minimums @(210, 85, 495)

    $Script:LvScripts.Visible = $Script:LvScripts.Items.Count -gt 0
    $Script:LblScriptsEmpty.Visible = -not $Script:LvScripts.Visible
}

function Reset-ScriptsPageBusy {
    $Script:ScriptsChecking          = $false
    $Script:ScriptsProgress.Visible  = $false
    $Script:BtnCheckScripts.Enabled  = $true
    $Script:BtnOpenScripts.Enabled   = $true
}

# Page 5: target card

function Build-TargetPage {
    $p = New-ContentPanel

    $Script:GrpBoot = New-GroupBox 'Compute Module 4' 20 10 798 118
    $Script:GrpBoot.Controls.Add((New-Text '1.  Fit the boot jumper (nRPIBOOT to ground) FIRST, with the board unpowered.' 14 24 760 18))
    $Script:GrpBoot.Controls.Add((New-Text '2.  Then connect a data USB cable from this computer to the carrier slave port.' 14 44 760 18))
    $Script:GrpBoot.Controls.Add((New-Text '3.  Then power the board on, and press the button. rpiboot opens its own window.' 14 64 760 18))
    $Script:BtnBootNow = New-Btn 'Expose the eMMC' 14 86 150 26 { Invoke-RpiBootFromGui }
    $Script:GrpBoot.Controls.Add($Script:BtnBootNow)
    $Script:LblBootState = New-Text '' 172 90 612 20 $Script:UI.FontSmall $Script:UI.Muted
    $Script:GrpBoot.Controls.Add($Script:LblBootState)
    $p.Controls.Add($Script:GrpBoot)

    $Script:ChkFixedDisks = New-Check 'Show fixed / internal drives (advanced)' 20 136 790 $false
    $Script:ChkFixedDisks.Add_CheckedChanged({ Update-TargetPage })
    $p.Controls.Add($Script:ChkFixedDisks)

    $Script:LvDisks               = New-Object System.Windows.Forms.ListView
    $Script:LvDisks.Location      = New-Object System.Drawing.Point((S 20), (S 166))
    $Script:LvDisks.Size          = New-Object System.Drawing.Size((S 798), (S 164))
    $Script:LvDisks.View          = 'Details'
    $Script:LvDisks.FullRowSelect = $true
    $Script:LvDisks.MultiSelect   = $false
    $Script:LvDisks.HideSelection = $false
    $Script:LvDisks.Font          = $Script:UI.Font
    [void]$Script:LvDisks.Columns.Add('Disk', (S 50))
    [void]$Script:LvDisks.Columns.Add('Name', (S 180))
    [void]$Script:LvDisks.Columns.Add('Size', (S 90))
    [void]$Script:LvDisks.Columns.Add('Connected by', (S 105))
    [void]$Script:LvDisks.Columns.Add('Device type', (S 145))
    [void]$Script:LvDisks.Columns.Add('Contains', (S 200))
    $Script:LvDisks.Add_SelectedIndexChanged({ Update-DiskWarning; Update-Nav })
    $p.Controls.Add($Script:LvDisks)

    $Script:LblDiskWarn = New-Text '' 20 336 798 40 $Script:UI.Font $Script:UI.Text
    $p.Controls.Add($Script:LblDiskWarn)

    $p.Controls.Add((New-Btn 'Check again' 20 384 140 28 { Update-TargetPage }))
    $p.Controls.Add((New-Text 'The disk you are booted from is never listed.' 172 390 500 18 $Script:UI.FontSmall $Script:UI.Muted))

    return $p
}

function Get-VisibleCandidateDisks {
    param([object[]]$Disks, [bool]$IncludeFixed = $false)
    foreach ($disk in $Disks) { if ($disk.IsRemovable -or $IncludeFixed) { $disk } }
}

function Update-TargetPage {
    $hw = Get-SelectedHardware
    $Script:GrpBoot.Visible = $hw.IsCm4

    $sel = $null
    if ($Script:LvDisks.SelectedItems.Count -gt 0) { $sel = $Script:LvDisks.SelectedItems[0].Text }

    $Script:LvDisks.Items.Clear()
    $Script:CandidateList = @(Get-CandidateDisks)

    foreach ($d in @(Get-VisibleCandidateDisks $Script:CandidateList $Script:ChkFixedDisks.Checked)) {
        $item = New-Object System.Windows.Forms.ListViewItem([string]$d.Number)
        [void]$item.SubItems.Add($d.FriendlyName)
        [void]$item.SubItems.Add("$($d.SizeGB) GB")
        [void]$item.SubItems.Add($d.BusType)
        [void]$item.SubItems.Add($(if ($d.IsRemovable) { 'USB / SD / MMC' } else { 'Fixed / internal drive' }))
        [void]$item.SubItems.Add($(if ($d.Volumes.Count) { $d.Volumes -join ', ' } else { '' }))
        $item.Tag = $d
        if (-not $d.IsRemovable) { $item.ForeColor = $Script:UI.Bad }
        [void]$Script:LvDisks.Items.Add($item)
        if ($sel -and $item.Text -eq $sel) { $item.Selected = $true }
    }

    Expand-ListViewColumns -List $Script:LvDisks -Minimums @(50, 180, 90, 105, 145, 200)

    if ($Script:LvDisks.Items.Count -eq 0) {
        $Script:LblDiskWarn.Text = 'No card found. Plug in the card reader, or for a CM4 use the button above, then choose Check again. Fixed/internal drives are hidden unless you show them above.'
        $Script:LblDiskWarn.ForeColor = $Script:UI.Warn
    } else {
        Update-DiskWarning
    }
    Update-Nav
}

function Get-SelectedDisk {
    if ($Script:LvDisks.SelectedItems.Count -eq 0) { return $null }
    return $Script:LvDisks.SelectedItems[0].Tag
}

function Update-DiskWarning {
    $d = Get-SelectedDisk
    if (-not $d) {
        $Script:LblDiskWarn.Text = if ($Script:ChkFixedDisks.Checked) {
            'Fixed/internal drives are shown. These may contain personal data. Check the device type, size and label before selecting.'
        } else { 'Pick the card or USB device from the list. Fixed/internal drives are hidden.' }
        $Script:LblDiskWarn.ForeColor = if ($Script:ChkFixedDisks.Checked) { $Script:UI.Bad } else { $Script:UI.Muted }
        return
    }
    if ($d.Status -and $d.Status -ne 'Online') {
        $Script:LblDiskWarn.Text = ("Disk $($d.Number) is $($d.Status.ToLower()). Windows has not brought it up, which is " +
                                    "normal for a blank card or a CM4 straight out of rpiboot.`r`n" +
                                    "It can still be written. Everything on it will be destroyed.")
        $Script:LblDiskWarn.ForeColor = $Script:UI.Warn
    } elseif ($d.IsRemovable) {
        $Script:LblDiskWarn.Text = "Disk $($d.Number), $($d.SizeGB) GB. Everything on it will be destroyed."
        $Script:LblDiskWarn.ForeColor = $Script:UI.Text
    } else {
        $Script:LblDiskWarn.Text = ("Disk $($d.Number) is connected by $($d.BusType), which is how a hard drive is connected, not a card reader.`r`n" +
                                    "If this is not the card you meant, pick another one. Everything on it will be destroyed.")
        $Script:LblDiskWarn.ForeColor = $Script:UI.Bad
    }
}

# The console flow's Invoke-RpiBoot asks the user to press Enter twice, which a
# window cannot do. Same two steps, driven by the button instead.
# Wait for a disk that was not there before. Polled rather than waited out in
# one go: the eMMC can take a while to enumerate on a slow port, and a fixed
# wait either gives up too early or stands there for longer than it needs to.
function Wait-ForNewDisk {
    param([int[]]$Before, [int]$Seconds = 25)

    for ($t = 1; $t -le $Seconds; $t++) {
        $Script:LblBootState.Text = "Waiting for the eMMC to appear ($t)..."
        [System.Windows.Forms.Application]::DoEvents()
        Start-Sleep -Seconds 1

        # Windows caches what it knows about disks, and a card that has just
        # arrived is exactly the case where that is stale.
        try { Update-HostStorageCache -ErrorAction SilentlyContinue } catch { }

        $new = @(@(Get-Disk | Select-Object -ExpandProperty Number) | Where-Object { $Before -notcontains $_ })
        if ($new.Count -gt 0) { return $new }
    }
    return @()
}

# rpiboot loops forever while it waits for a module, so one left over from an
# earlier attempt is still holding the USB device. A second copy then fights it
# for the same handle and both fail. This is the one way the flasher itself can
# cause "Failed to write correct length".
function Stop-StaleRpiBoot {
    $stale = @(Get-Process -Name 'rpiboot' -ErrorAction SilentlyContinue)
    if ($stale.Count -eq 0) { return 0 }
    foreach ($p in $stale) { try { $p.Kill() } catch { } }
    Start-Sleep -Milliseconds 500
    return $stale.Count
}

function Get-RpiBootPath {
    $item = $Script:PrereqItems | Where-Object { $_.Key -eq 'rpiboot' } | Select-Object -First 1
    if (-not $item -or -not $item.Path) {
        $Script:LblBootState.Text = 'rpiboot is not installed. Go back to the prerequisites page.'
        $Script:LblBootState.ForeColor = $Script:UI.Bad
        return $null
    }
    $Script:RPIBOOT_PATH = $item.Path
    return $item.Path
}

# rpiboot gets its own console window and no redirection. Redirecting it is
# worse than useless: its output is block buffered when stdout is not a
# console, so nothing appears until it exits, and it does not exit while it is
# waiting for a module. Watching it is the whole point.
function Invoke-RpiBootFromGui {
    $path = Get-RpiBootPath
    if (-not $path) { return }

    $killed = Stop-StaleRpiBoot
    if ($killed -gt 0) { Add-Log "Stopped $killed rpiboot process(es) left from an earlier attempt." }

    $before = @(Get-Disk | Select-Object -ExpandProperty Number)
    $Script:LblBootState.Text = 'rpiboot is running in its own window. Watch it there.'
    $Script:LblBootState.ForeColor = $Script:UI.Muted
    [System.Windows.Forms.Application]::DoEvents()

    try {
        # Its own folder, because rpiboot looks for bootcode and the
        # mass-storage-gadget64 files relative to where it runs.
        $proc = Start-Process -FilePath $path -WorkingDirectory (Split-Path -Parent $path) -PassThru
    } catch {
        $Script:LblBootState.Text = "Could not start rpiboot: $($_.Exception.Message)"
        $Script:LblBootState.ForeColor = $Script:UI.Bad
        return
    }

    # It exits by itself once it has pushed the bootcode. Until then this only
    # has to stay responsive; the eMMC usually appears within a few seconds of
    # that. Two minutes is long enough for a slow board and short enough that a
    # forgotten jumper does not leave the button dead.
    $Script:BtnBootNow.Enabled = $false
    try {
        for ($t = 0; $t -lt 120; $t++) {
            if ($proc.HasExited) { break }
            $new = @(@(Get-Disk | Select-Object -ExpandProperty Number) | Where-Object { $before -notcontains $_ })
            if ($new.Count -gt 0) { break }
            $Script:LblBootState.Text = "rpiboot is running in its own window... ($t)"
            [System.Windows.Forms.Application]::DoEvents()
            Start-Sleep -Seconds 1
        }
    } finally {
        $Script:BtnBootNow.Enabled = $true
    }

    $new = Wait-ForNewDisk -Before $before -Seconds 15
    Show-RpiBootResult -New $new -Running (-not $proc.HasExited)
}

function Show-RpiBootResult {
    param([int[]]$New, [bool]$Running)

    if ($New.Count -gt 0) {
        $Script:LblBootState.Text = "The eMMC appeared as disk $($New -join ', '). Pick it below."
        $Script:LblBootState.ForeColor = $Script:UI.Good
        Update-TargetPage
        return
    }

    $Script:LblBootState.Text = 'No new disk appeared. See the rpiboot window for what it said.'
    $Script:LblBootState.ForeColor = $Script:UI.Warn

    # The failure modes rpiboot actually reports, and what each one means. It
    # is a USB transport problem in every case here, not something this flasher
    # can put right, so say what to change rather than what went wrong.
    $advice = @(
        "Look at the rpiboot window:",
        "",
        "  'Waiting for BCM2835/6/7/2711/2712...' and nothing else",
        "     The module is not in boot mode. Fit the nRPIBOOT jumper BEFORE",
        "     connecting power and USB, then power the board on.",
        "",
        "  'Sending bootcode.bin' then 'Failed to write correct length, returned 0'",
        "     The module answered but the USB transfer failed. In order of",
        "     likelihood: the cable is charge-only or damaged, so try a known",
        "     data cable; a hub is in the way, so plug straight into the PC;",
        "     the board is underpowered, so use its own supply rather than",
        "     drawing from USB. Power-cycle the board between attempts, not",
        "     just re-plug the USB.",
        "",
        "If the module is already mounted from an earlier attempt it will be in",
        "the list below and can simply be picked."
    ) -join "`r`n"

    if ($Running) {
        $advice = "rpiboot is still running and still waiting for a module.`r`n`r`n" + $advice
    }

    [void](Write-CrashLog -Problem ([pscustomobject]@{
        Message = "rpiboot exposed no disk (run from $(Split-Path -Parent $Script:RPIBOOT_PATH), still running: $Running)"
        StackTrace = ''
    }) -Context 'running rpiboot')

    [System.Windows.Forms.MessageBox]::Show($Script:Form, $advice, 'rpiboot', 'OK', 'Warning') | Out-Null
    Update-TargetPage
}

# Page 6: confirmation

function Build-ConfirmPage {
    $p = New-ContentPanel

    $Script:TxtSummary            = New-Object System.Windows.Forms.TextBox
    $Script:TxtSummary.Location   = New-Object System.Drawing.Point((S 20), (S 14))
    $Script:TxtSummary.Size       = New-Object System.Drawing.Size((S 798), (S 310))
    $Script:TxtSummary.Multiline  = $true
    $Script:TxtSummary.ReadOnly   = $true
    $Script:TxtSummary.ScrollBars = 'Vertical'
    $Script:TxtSummary.Font       = $Script:UI.FontMono
    $Script:TxtSummary.BackColor  = [System.Drawing.Color]::FromArgb(248, 248, 248)
    $p.Controls.Add($Script:TxtSummary)

    $Script:LblEraseWarn = New-Text '' 20 334 798 26 $Script:UI.FontBold $Script:UI.Bad
    $p.Controls.Add($Script:LblEraseWarn)

    $Script:ChkErase = New-Check '' 20 366 798 $false
    $Script:ChkErase.Font = $Script:UI.FontBold
    $Script:ChkErase.Add_CheckedChanged({ Update-Nav })
    $p.Controls.Add($Script:ChkErase)

    # Kept from card to card. --offline starts it ticked. A run from an
    # offline kit has no other choice, so it stays ticked there.
    $Script:OfflineCheckText = ('Offline setup: put everything the radio needs on the card, ' +
                                'so it sets itself up without internet')
    $Script:ChkOffline = New-Check $Script:OfflineCheckText 20 396 798 $Script:OFFLINE
    $p.Controls.Add($Script:ChkOffline)

    return $p
}

function Update-ConfirmPage {
    $d  = Get-SelectedDisk
    $hw = Get-SelectedHardware

    # Reachable by going Back to the card list and clearing the selection.
    if (-not $d) { Go-Page 'Target'; return }

    $boardName = if ($hw.IsCm4) { 'Compute Module 4' }
                 elseif ($hw.Model -eq 'r3a')  { 'Radxa Rock 3A' }
                 elseif ($hw.Model -eq 'rpi5') { 'Raspberry Pi 5' }
                 else { 'Raspberry Pi 4B' }

    $scriptCount = if ($Script:ADDITIONAL_SCRIPTS) { $Script:ADDITIONAL_SCRIPTS.Count } else { 0 }

    $lines = @(
        "  Board            $boardName"
        "  Writing to       Disk $($d.Number), $($d.FriendlyName), $($d.SizeGB) GB, over $($d.BusType)"
        ""
        "  Mesh name        $($Script:MESH_SSID)"
        "  Mesh password    $($Script:MESH_SAE_KEY)"
        "  Address range    $($Script:LAN_CIDR_BLOCK)"
        "  Country          $($Script:REGULATORY_DOMAIN)   (HaLow region $($Script:HALOW_REGULATORY_DOMAIN))"
        "  Auto channel     $($Script:AUTO_CHANNEL)"
        ""
        "  EUD connection   $($Script:EUD_CONNECTION)"
    )
    if ($Script:EUD_CONNECTION -in @('wireless','auto')) {
        $lines += "  EUD Wi-Fi     $($Script:LAN_AP_SSID)  (the last 4 of the wired MAC is appended)"
        $lines += "  EUD password  $($Script:LAN_AP_KEY)"
        $lines += "  EUDs per radio $($Script:MAX_EUDS_PER_NODE)"
    }
    $lines += @(
        ""
        "  MediaMTX         $($Script:INSTALL_MEDIAMTX)"
        "  Mumble           $($Script:INSTALL_MUMBLE)"
        "  Push-to-talk     $($Script:VOICE_ENABLED)"
        "  Auto update      $($Script:AUTO_UPDATE)"
        ""
        "  SSH username     $($Script:RADIO_USER)"
        "  SSH password     $($Script:RADIO_PW)"
        "  Web UI admin password $($Script:ADMIN_PW)"
        ""
        "  Setup scripts    $scriptCount to run once on the node"
    )

    $Script:TxtSummary.Text = ($lines -join "`r`n")
    $Script:LblEraseWarn.Text = "Everything on disk $($d.Number) will be destroyed. This cannot be undone."
    $Script:ChkErase.Text     = "Yes, erase disk $($d.Number) ($($d.FriendlyName), $($d.SizeGB) GB)"
    $Script:ChkErase.Checked  = $false
    # Offline bundles exist for the CM4's Raspberry Pi OS image only, and need
    # an imager that leaves the card attached.
    $imager = ($Script:PrereqItems | Where-Object { $_.Key -eq 'rpi-imager' } | Select-Object -First 1)
    $Script:ChkOffline.Text = $Script:OfflineCheckText
    if ($env:MANET_KIT_DIR) {
        $Script:ChkOffline.Checked = $true
        $Script:ChkOffline.Enabled = $false
    } elseif ($hw.Model -ne 'rpi4') {
        $Script:ChkOffline.Checked = $false
        $Script:ChkOffline.Enabled = $false
    } elseif ($imager -and $imager.Upgrade) {
        $Script:ChkOffline.Checked = $false
        $Script:ChkOffline.Enabled = $false
        $Script:ChkOffline.Text    = ('Offline setup needs Raspberry Pi Imager 1.9 or later. ' +
                                      'Go back to the prerequisites and click Update it.')
    } else {
        $Script:ChkOffline.Enabled = $true
    }
    Update-Nav
}

# Page 7: flashing

function Build-FlashPage {
    $p = New-ContentPanel

    $Script:FlashProgress          = New-Object System.Windows.Forms.ProgressBar
    $Script:FlashProgress.Location = New-Object System.Drawing.Point((S 20), (S 16))
    $Script:FlashProgress.Size     = New-Object System.Drawing.Size((S 798), (S 22))
    $p.Controls.Add($Script:FlashProgress)

    $Script:LblFlashStatus = New-Text 'Getting ready...' 20 44 798 20 $Script:UI.Font $Script:UI.Text
    $p.Controls.Add($Script:LblFlashStatus)

    $Script:LogBox            = New-Object System.Windows.Forms.TextBox
    $Script:LogBox.Location   = New-Object System.Drawing.Point((S 20), (S 70))
    $Script:LogBox.Size       = New-Object System.Drawing.Size((S 798), (S 338))
    $Script:LogBox.Multiline  = $true
    $Script:LogBox.ReadOnly   = $true
    $Script:LogBox.ScrollBars = 'Vertical'
    $Script:LogBox.Font       = $Script:UI.FontMono
    $Script:LogBox.BackColor  = [System.Drawing.Color]::FromArgb(24, 24, 24)
    $Script:LogBox.ForeColor  = [System.Drawing.Color]::FromArgb(220, 220, 220)
    $Script:LogBox.WordWrap   = $false
    $p.Controls.Add($Script:LogBox)

    # Anything already logged before the box existed, so nothing is lost.
    foreach ($l in $Script:LogBuf) { $Script:LogBox.AppendText($l + "`r`n") }

    return $p
}

function Start-Flash {
    $d  = Get-SelectedDisk
    $hw = Get-SelectedHardware
    $Script:HARDWARE_MODEL = $hw.Model
    $Script:TARGET_DEVICE  = $d.Number

    Add-Log "=============================================="
    Add-Log " Flasher build $($Script:BuildId)"
    Add-Log " Writing disk $($d.Number): $($d.FriendlyName)"
    Add-Log "=============================================="

    if ($hw.Model -eq 'r3a') { Start-Rock3aFlash } else { Start-RpiFlash }
}

# Only consulted when the exit code could not be read. Answers 'written',
# 'gone' or 'empty'.
#
# 'gone' is not a failure. The imager ejects the device when it has finished,
# and a CM4 eMMC leaves the USB bus entirely when it does, so a disk that has
# disappeared is what a successful write looks like from here.
#
# A drive letter is deliberately not required. Windows does not always mount
# the boot partition, and the earlier version of this insisted on one, so a
# card that had just been written and verified was declared empty.
function Test-CardWasWritten {
    param([int]$DiskNumber, [int]$Seconds = 15)

    for ($t = 0; $t -lt $Seconds; $t++) {
        try { Update-HostStorageCache -ErrorAction SilentlyContinue } catch { }

        $disk = Get-Disk -Number $DiskNumber -ErrorAction SilentlyContinue
        if (-not $disk) { return 'gone' }
        if ($disk.PartitionStyle -and $disk.PartitionStyle -ne 'RAW') { return 'written' }
        if (@(Get-Partition -DiskNumber $DiskNumber -ErrorAction SilentlyContinue).Count -gt 0) { return 'written' }

        [System.Windows.Forms.Application]::DoEvents()
        Start-Sleep -Seconds 1
    }
    return 'empty'
}

# For offline setup, put the offline files on the card the imager has just
# written. A card without them cannot set itself up offline, so that is a
# failed flash.
function Complete-RpiFlashOffline {
    if (-not $Script:OFFLINE) { Complete-Flash $true ''; return }
    $Script:LblFlashStatus.Text = 'Copying the offline setup files to the card...'
    [System.Windows.Forms.Application]::DoEvents()
    $problem = Copy-OfflineToCard -DiskNumber $Script:TARGET_DEVICE
    if ($problem) {
        Complete-Flash $false ("The card was written but is NOT ready for offline setup: $problem. " +
                               "Without internet it cannot set itself up. Flash it again.")
        return
    }
    Add-Log 'Offline setup files copied to the card.'
    Complete-Flash $true ''
}

# Gather the offline files, once per release, before the first card.
function Get-OfflineFilesForGui {
    $Script:LblFlashStatus.Text = 'Fetching the offline setup files...'
    [System.Windows.Forms.Application]::DoEvents()
    foreach ($file in (Get-OfflineFiles)) { Add-Log "Offline setup file: $($file.Path)" }
}

function Clear-TemporaryFirstRun {
    if ($Script:TemporaryFirstRun) {
        Remove-Item -LiteralPath $Script:TemporaryFirstRun -Force -ErrorAction SilentlyContinue
        $Script:TemporaryFirstRun = $null
    }
}

function Start-RpiFlash {
    $Script:OFFLINE = $Script:ChkOffline.Checked
    $imager = ($Script:PrereqItems | Where-Object { $_.Key -eq 'rpi-imager' } | Select-Object -First 1).Path
    $Script:RPI_IMAGER_PATH = $imager
    try {
        if ($Script:OFFLINE) {
            Assert-ImagerKeepsCard
            Get-OfflineFilesForGui
            if ($Script:OTS_HOST) { Assert-OtsCardSize -DiskNumber $Script:TARGET_DEVICE }
        }
        $content    = Build-ProvisioningScript -TemplatePath $TEMPLATE_FILE
        $Script:TemporaryFirstRun = [IO.Path]::GetTempFileName()
        $tempScript = $Script:TemporaryFirstRun
        [System.IO.File]::WriteAllText($tempScript, $content.Replace("`r`n", "`n"))
        Add-Log "First-boot script written to $tempScript"
    } catch {
        Complete-Flash $false $_.Exception.Message
        return
    }

    $target = "\\.\PhysicalDrive$($Script:TARGET_DEVICE)"

    # Its own window, for the same reason rpiboot has one: with --cli the imager
    # prints download and write progress, and redirecting it captured nothing at
    # all while leaving five minutes of blank marquee here. Watching it work is
    # the point.
    $imagerArgs = @('--cli')
    if ($Script:OFFLINE) { $imagerArgs += @(Get-RpiImagerExtraArgs $imager) }
    $imagerArgs += @($OS_IMAGE_URL, $target, '--first-run-script', $tempScript)
    $argLine = (@($imagerArgs | ForEach-Object { Format-ProcessArgument $_ }) -join ' ')
    $exe = $imager
    if ([System.IO.Path]::GetExtension($imager) -in @('.cmd', '.bat')) {
        $exe = $env:ComSpec
        # The outer pair is what stops cmd stripping ours. See Start-ProcessJob.
        $argLine = '/c "' + (Format-ProcessArgument $imager) + ' ' + $argLine + '"'
    }

    Add-Log "Running $exe $argLine"
    $Script:LblFlashStatus.Text = 'Raspberry Pi Imager is running in its own window. Watch the progress there.'
    $Script:FlashProgress.Style = 'Marquee'
    $Script:FlashRunning = $true
    [System.Windows.Forms.Application]::DoEvents()

    try {
        $proc = Start-Process -FilePath $exe -ArgumentList $argLine -PassThru
    } catch {
        $Script:FlashRunning = $false
        Complete-Flash $false "Could not start Raspberry Pi Imager: $($_.Exception.Message)"
        return
    }

    $started = Get-Date
    while (-not $proc.HasExited) {
        $mins = [int]((Get-Date) - $started).TotalMinutes
        $secs = [int]((Get-Date) - $started).TotalSeconds % 60
        $Script:LblFlashStatus.Text = ("Raspberry Pi Imager is running in its own window. " +
                                       "Watch the progress there.  ({0}m {1:00}s)" -f $mins, $secs)
        [System.Windows.Forms.Application]::DoEvents()
        Start-Sleep -Milliseconds 500
    }

    # WaitForExit on an already-exited process returns at once and is what makes
    # the exit code readable; without it this came back null and a five minute
    # flash that had very likely worked was reported as a failure.
    $code = $null
    try { $proc.WaitForExit(); $code = $proc.ExitCode } catch { }

    $Script:FlashRunning        = $false
    $Script:FlashProgress.Style = 'Blocks'
    Add-Log "Raspberry Pi Imager finished. Exit code: $(if ($null -ne $code) { $code } else { 'could not be read' })"

    Clear-TemporaryFirstRun

    # The exit code is the answer when there is one. The imager writes, then
    # verifies, then ejects, and zero after all of that means it worked.
    # Second-guessing it by looking at the card was wrong: the device has
    # usually left the USB bus by then, so a good flash looked like an empty
    # one.
    if ($null -ne $code) {
        if ($code -eq 0) { Complete-RpiFlashOffline; return }

        # A remembered path that does not flash must not be replayed on every
        # future run, here or on the console.
        Remove-CachedToolPath -Key 'rpi-imager' -Reason "it did not flash the card"
        Complete-Flash $false ("Raspberry Pi Imager exited with code $code. " +
                               "Look at the imager window for what it said.")
        return
    }

    # Only here, with no exit code at all, is the card worth asking.
    $Script:LblFlashStatus.Text = 'Checking the card...'
    [System.Windows.Forms.Application]::DoEvents()
    $state = Test-CardWasWritten -DiskNumber $Script:TARGET_DEVICE
    Add-Log "Exit code unreadable; the card says: $state"

    if ($state -eq 'written' -or $state -eq 'gone') { Complete-RpiFlashOffline; return }

    Remove-CachedToolPath -Key 'rpi-imager' -Reason "it did not flash the card"
    Complete-Flash $false ("Raspberry Pi Imager finished but its exit code could not be read, and the card " +
                           "still has nothing on it. Look at the imager window for what it said.")
}

function Start-Rock3aFlash {
    # Rock 3A has no offline bundle, and a kit has no Armbian image or network.
    if ($env:MANET_KIT_DIR) {
        Complete-Flash $false 'An offline kit flashes the Compute Module 4 and Raspberry Pi 4B only.'
        return
    }
    $Script:OFFLINE = $false
    if (-not (Test-Ext4Driver)) {
        Complete-Flash $false 'The Ext2Fsd service is not running. Go back to the prerequisites page.'
        return
    }
    try {
        if (-not $Script:ARMBIAN_IMAGE -or -not (Test-Path $Script:ARMBIAN_IMAGE)) {
            $Script:LblFlashStatus.Text = 'Fetching the Armbian image...'
            [System.Windows.Forms.Application]::DoEvents()
            if (-not (Get-ArmbianImageForGui)) {
                Complete-Flash $false 'Could not obtain the Armbian image.'
                return
            }
        }
        if ($Script:R3aTempImage) { Remove-Item -LiteralPath $Script:R3aTempImage -Force; $Script:R3aTempImage = $null }
        $Script:LblFlashStatus.Text = 'Preparing the image (this mounts it and writes the config into it)...'
        [System.Windows.Forms.Application]::DoEvents()
        $Script:R3aTempImage = New-Rock3aCustomImage
    } catch {
        Complete-Flash $false $_.Exception.Message
        return
    }

    Add-Log "Wiping disk $($Script:TARGET_DEVICE)..."
    Clear-Disk -Number $Script:TARGET_DEVICE -RemoveData -Confirm:$false -ErrorAction SilentlyContinue

    [void](Start-RawWriteJob -ImagePath $Script:R3aTempImage -DiskNumber $Script:TARGET_DEVICE `
        -Bar $Script:FlashProgress -StatusLabel $Script:LblFlashStatus `
        -OnDone {
            param($job, $ok, $err)
            Remove-Item -LiteralPath $Script:R3aTempImage -Force -ErrorAction SilentlyContinue
            $Script:R3aTempImage = $null
            if ($ok) { Complete-Flash $true '' } else { Complete-Flash $false $err }
        })
}

# The console flow asks which of two ways to get the image. Here the download
# is the answer unless a copy is already sitting next to the script, because
# the alternative is a file-path question this audience should not be asked.
function Get-ArmbianImageForGui {
    $localImage      = Join-Path $WorkDir $ARMBIAN_IMAGE_FILENAME
    $localCompressed = Join-Path $WorkDir "${ARMBIAN_IMAGE_FILENAME}.xz"

    if (Test-Path $localImage) { $Script:ARMBIAN_IMAGE = $localImage; return $true }

    if (-not (Test-Path $localCompressed)) {
        Add-Log "Downloading the Armbian image. This is a large file."
        try {
            [System.Net.ServicePointManager]::SecurityProtocol = [System.Net.SecurityProtocolType]::Tls12
            Invoke-WebRequest -Uri $ARMBIAN_IMAGE_URL -OutFile $localCompressed -UseBasicParsing
        } catch {
            Add-Log "Download failed: $($_.Exception.Message)"
            return $false
        }
    }
    if (-not (Expand-XzFile -CompressedPath $localCompressed -OutputPath $localImage)) { return $false }
    $Script:ARMBIAN_IMAGE = $localImage
    return $true
}

function Complete-Flash {
    param([bool]$Ok, [string]$Reason)

    Clear-TemporaryFirstRun
    $Script:FlashProgress.Style = 'Blocks'
    if ($Ok) {
        $Script:FlashCount++
        $Script:FlashProgress.Value = 100
        $Script:LblFlashStatus.Text = 'Done. The card is written.'
        $Script:LblFlashStatus.ForeColor = $Script:UI.Good
        Add-Log ""
        Add-Log "Flash complete."
        Go-Page 'Done'
    } else {
        $Script:LblFlashStatus.Text = "It did not work: $Reason"
        $Script:LblFlashStatus.ForeColor = $Script:UI.Bad
        Add-Log ""
        Add-Log "FAILED: $Reason"
        $Script:FlashFailed = $true
        Update-Nav
    }
}

# Page 8: what to write down

function Build-DonePage {
    $p = New-ContentPanel

    $p.Controls.Add((New-Text 'The card is ready. Put it in the board and connect Ethernet with internet access.' 20 12 798 20 $Script:UI.FontBold $Script:UI.Good))
    $p.Controls.Add((New-Text ('The node sets itself up on first boot and reboots several times. It takes about ten minutes. ' +
                               'Leave it alone until it settles; SSH is not up for all of that.') 20 34 798 34 $Script:UI.Font $Script:UI.Text))

    $Script:TxtReceipt            = New-Object System.Windows.Forms.TextBox
    $Script:TxtReceipt.Location   = New-Object System.Drawing.Point((S 20), (S 76))
    $Script:TxtReceipt.Size       = New-Object System.Drawing.Size((S 798), (S 262))
    $Script:TxtReceipt.Multiline  = $true
    $Script:TxtReceipt.ReadOnly   = $true
    $Script:TxtReceipt.ScrollBars = 'Vertical'
    $Script:TxtReceipt.Font       = $Script:UI.FontMono
    $Script:TxtReceipt.BackColor  = [System.Drawing.Color]::FromArgb(248, 248, 248)
    $p.Controls.Add($Script:TxtReceipt)

    $p.Controls.Add((New-Btn 'Save to a file...' 20 350 150 30 { Save-Receipt }))
    $p.Controls.Add((New-Btn 'Copy' 178 350 100 30 {
        try { [System.Windows.Forms.Clipboard]::SetText($Script:TxtReceipt.Text) } catch { }
    }))
    $Script:LblReceiptNote = New-Text '' 288 356 530 20 $Script:UI.FontSmall $Script:UI.Muted
    $p.Controls.Add($Script:LblReceiptNote)

    $p.Controls.Add((New-Text 'Keep this somewhere safe. The passwords are not recoverable from the card by anyone who does not already have it.' 20 388 798 20 $Script:UI.FontSmall $Script:UI.Muted))

    return $p
}

function Get-ReceiptText {
    $lines = @(
        "MANET node settings"
        "Written $(Get-Date -Format 'yyyy-MM-dd HH:mm')"
        ""
        "Mesh name (SSID)      $($Script:MESH_SSID)"
        "Mesh password         $($Script:MESH_SAE_KEY)"
        "Network CIDR          $($Script:LAN_CIDR_BLOCK)"
        "Country               $($Script:REGULATORY_DOMAIN)"
        "HaLow region          $($Script:HALOW_REGULATORY_DOMAIN)"
        ""
    )
    if ($Script:EUD_CONNECTION -in @('wireless','auto')) {
        $lines += @(
            "EUD Wi-Fi name     $($Script:LAN_AP_SSID)-xxxx   (xxxx is the last 4 of the wired MAC)"
            "EUD Wi-Fi password $($Script:LAN_AP_KEY)"
            "EUDs per radio      $($Script:MAX_EUDS_PER_NODE)"
            ""
        )
    }
    $lines += @(
        "SSH username          $($Script:RADIO_USER)"
        "SSH password          $($Script:RADIO_PW)"
        "Web UI admin password $($Script:ADMIN_PW)"
        ""
        "Every node on this mesh must be flashed with the same mesh name and"
        "mesh password, or they will not see each other. Load the saved"
        "settings of the same name for each card."
        ""
        "The node reboots several times over about ten minutes while it sets"
        "itself up, and SSH is not up for all of that. If it still answers a"
        "ping but not SSH once it has settled, put the card back in this"
        "computer and read firstrun.log in the root of the bootfs drive: the"
        "whole of the first-boot run is in there, and the reason will be too."
    )
    if ($Script:OFFLINE) {
        $lines += @(
            ""
            "Offline setup: the card carries everything the radio needs, so it"
            "sets itself up without internet. Ethernet is not needed for it."
        )
    }
    if ($Script:HARDWARE_MODEL -eq 'r3a') {
        $lines += @(
            ""
            "Rock 3A: the root password is the Armbian default, 1234. Change it."
        )
        if ($Script:R3A_RADIO_HASH -eq '!') {
            $lines += "The SSH account shipped locked: log in as root and run 'passwd $($Script:RADIO_USER)'."
        }
    }
    return ($lines -join "`r`n")
}

function Update-DonePage {
    $Script:TxtReceipt.Text = Get-ReceiptText
    $Script:LblReceiptNote.Text = "$($Script:FlashCount) card(s) written this session."
    Update-Nav
}

function Save-Receipt {
    # The mesh name is passed in rather than read from $Script:. On a host that
    # is not already STA this scriptblock runs in a separate runspace, which
    # carries none of this script's variables with it.
    $dialog = {
        param($MeshName)
        Add-Type -AssemblyName System.Windows.Forms
        $sfd          = New-Object System.Windows.Forms.SaveFileDialog
        $sfd.Title    = 'Save the node settings'
        $sfd.Filter   = 'Text files (*.txt)|*.txt|All files (*.*)|*.*'
        $sfd.FileName = "manet-$MeshName-settings.txt"
        $owner        = New-Object System.Windows.Forms.Form
        $owner.TopMost= $true
        if ($sfd.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) { $sfd.FileName } else { '' }
    }
    try {
        $path = Invoke-OnStaThread -Action $dialog -Arguments @($Script:MESH_SSID)
        if ($path) {
            [System.IO.File]::WriteAllText($path, $Script:TxtReceipt.Text)
            $Script:LblReceiptNote.Text = "Saved to $path"
            $Script:LblReceiptNote.ForeColor = $Script:UI.Good
        }
    } catch {
        $Script:LblReceiptNote.Text = "Could not save: $($_.Exception.Message)"
        $Script:LblReceiptNote.ForeColor = $Script:UI.Bad
    }
}

# Navigation

function Go-Page {
    param([string]$Name)

    foreach ($k in $Script:Pages.Keys) { $Script:Pages[$k].Visible = $false }
    $Script:PageIndex = [array]::IndexOf($Script:PageOrder, $Name)
    $Script:Pages[$Name].Visible = $true

    $Script:LblTitle.Text = $Script:PageTitles[$Name]
    $Script:LblBlurb.Text = $Script:PageBlurbs[$Name]
    $stages = @('Mesh', 'Hardware', 'Tools', 'Scripts', 'Target', 'Review', 'Write', 'Done')
    $parts = for ($i = 0; $i -lt $stages.Count; $i++) {
        if ($i -eq $Script:PageIndex) { "[$($stages[$i])]" } else { $stages[$i] }
    }
    $Script:LblSteps.Text = "Step $($Script:PageIndex + 1) of 8   " + ($parts -join '  >  ')
    Update-WindowLayout

    switch ($Name) {
        'Prereqs' { Update-PrereqPage }
        'Config'  { Update-SavedConfigList; Update-ConfigEnablement; Update-DomainNote; Update-CapacityLabel }
        'Scripts' { Update-ScriptsPage }
        'Target'  { Update-TargetPage }
        'Confirm' { Update-ConfirmPage }
        'Flash'   { $Script:FlashFailed = $false; Start-Flash }
        'Done'    { Update-DonePage }
    }
    Update-Nav
}

function Update-Nav {
    if (-not $Script:BtnNext) { return }
    $name = $Script:PageOrder[$Script:PageIndex]
    $busy = ($Script:Jobs.Count -gt 0)

    $Script:BtnBack.Visible = $name -notin @('Config', 'Flash', 'Done')
    $Script:BtnBack.Enabled = -not $busy

    switch ($name) {
        'Hardware' { $Script:BtnNext.Text = 'Next';  $Script:BtnNext.Enabled = $true }
        'Prereqs'  { $Script:BtnNext.Text = 'Next';  $Script:BtnNext.Enabled = ((Test-PrereqsSatisfied) -and -not $busy) }
        'Config'   { $Script:BtnNext.Text = 'Next';  $Script:BtnNext.Enabled = $true }
        'Scripts'  {
            $rep = $Script:ScriptReport
            $Script:BtnNext.Text = 'Next'
            $Script:BtnNext.Enabled = (-not $rep) -or (-not $rep.Failed -and -not $rep.OverMax)
        }
        'Target'   { $Script:BtnNext.Text = 'Next';  $Script:BtnNext.Enabled = ((Get-SelectedDisk) -ne $null -and -not $busy) }
        'Confirm'  {
            $d = Get-SelectedDisk
            $Script:BtnNext.Text = if ($d) { "Erase disk $($d.Number) and write the card" } else { 'Write the card' }
            $Script:BtnNext.Enabled = $Script:ChkErase.Checked
        }
        'Flash'    {
            $Script:BtnNext.Text = if ($Script:FlashFailed) { 'Back to the card list' } else { 'Working...' }
            $Script:BtnNext.Enabled = [bool]$Script:FlashFailed
        }
        'Done'     { $Script:BtnNext.Text = 'Flash another card'; $Script:BtnNext.Enabled = $true }
    }

    $Script:BtnCancel.Text = if ($name -eq 'Done') { 'Close' } else { 'Quit' }

    # The confirm button spells out which disk it is about to erase, so it is
    # wider than the others and Back has to move out of its way.
    $Script:BtnNext.Width = if ($name -eq 'Confirm') { S 300 } else { S 150 }
    $Script:BtnNext.Left  = $Script:Form.ClientSize.Width - $Script:BtnNext.Width - (S 20)
    $Script:BtnBack.Left  = $Script:BtnNext.Left - $Script:BtnBack.Width - (S 10)
}

function Invoke-Next {
    $name = $Script:PageOrder[$Script:PageIndex]

    switch ($name) {
        'Hardware' {
            # The list depends on the board, so it is rebuilt rather than reused.
            $Script:PrereqItems = $null
            Go-Page 'Prereqs'
        }
        'Prereqs' { Go-Page 'Scripts' }
        'Config'  {
            $problems = @(Copy-PageToEngine)
            if ($problems.Count -gt 0) { Show-ConfigProblems $problems; return }
            if (-not $Script:MESH_PROFILE -or $Script:TxtSaveName.Text.Trim() -ne $Script:LoadedConfig) {
                if (-not (Save-ConfigFromPage)) { return }
            } elseif (Test-ConfigUnsaved) {
                $saved = ConvertFrom-Json -InputObject $Script:SavedConfigSnapshot
                if ($saved.ChkOts -ne $Script:ChkOts.Checked -or
                    ($Script:ChkOts.Checked -and ([string]$saved.TxtOtsDigest).Trim() -cne $Script:OTS_BUNDLE_HASH)) {
                    $saveOts = [System.Windows.Forms.MessageBox]::Show($Script:Form,
                        'Save the OpenTAKServer changes to this mesh profile before continuing?',
                        'OpenTAKServer mesh settings', 'YesNo', 'Question')
                    if ($saveOts -ne 'Yes' -or -not (Save-ConfigFromPage)) { return }
                }
            }
            if (Test-ConfigUnsaved) {
                $save = [System.Windows.Forms.MessageBox]::Show($Script:Form,
                    "Save these settings to the selected mesh profile?`r`n`r`nYes: save and continue. No: use them for this flash only. Cancel: keep editing.",
                    'Unsaved settings', 'YesNoCancel', 'Question')
                if ($save -eq 'Cancel' -or ($save -eq 'Yes' -and -not (Save-ConfigFromPage))) { return }
            }
            if (-not $Script:MESH_CA_PASSWORD) {
                $Script:MESH_CA_PASSWORD = Read-MeshCaPasswordForGui
                if (-not $Script:MESH_CA_PASSWORD) { return }
                try {
                    $unlocked = Open-MeshRoot -Directory $Script:MESH_PROFILE -Password $Script:MESH_CA_PASSWORD
                    $unlocked.Root.Dispose()
                } catch {
                    $Script:MESH_CA_PASSWORD.Dispose()
                    $Script:MESH_CA_PASSWORD = $null
                    [void][System.Windows.Forms.MessageBox]::Show($Script:Form,
                        "Unable to unlock mesh CA: $($_.Exception.Message)", 'Mesh CA password', 'OK', 'Error')
                    return
                }
            }
            Go-Page 'Hardware'
        }
        'Scripts' { Go-Page 'Target' }
        'Target'  { Go-Page 'Confirm' }
        'Confirm' { Go-Page 'Flash' }
        'Flash'   { if ($Script:FlashFailed) { Go-Page 'Target' } }
        'Done'    {
            [System.Windows.Forms.MessageBox]::Show($Script:Form,
                "Take the card out and put the next one in, then choose it from the list.",
                'Next card', 'OK', 'Information') | Out-Null
            Go-Page 'Target'
        }
    }
}

function Invoke-Back {
    $name = $Script:PageOrder[$Script:PageIndex]
    switch ($name) {
        'Hardware' { Go-Page 'Config' }
        'Prereqs' { Go-Page 'Hardware' }
        'Scripts' { Go-Page 'Prereqs' }
        'Target'  { Go-Page 'Scripts' }
        'Confirm' { Go-Page 'Target' }
    }
}

# The window

function Update-WindowLayout {
    if (-not $Script:Footer -or -not $Script:Form) { return }
    $config = $Script:PageOrder[$Script:PageIndex] -eq 'Config'
    $height = if ($config) { S 152 } else { S 108 }
    $width = $Script:Form.ClientSize.Width
    $Script:Header.Width = $width
    $Script:Footer.SetBounds(0, $Script:Form.ClientSize.Height - $height, $width, $height)
    $Script:ContentHost.SetBounds(0, (S 104), $width, [math]::Max(0, $Script:Footer.Top - (S 104)))
    $Script:ConfigSaveBar.Visible = $config
    $Script:ConfigSaveBar.Width = $width
    $y = if ($config) { S 70 } else { S 30 }
    foreach ($button in @($Script:BtnCancel, $Script:BtnBack, $Script:BtnNext)) { if ($button) { $button.Top = $y } }
    if ($Script:LnkFolder) { $Script:LnkFolder.Top = $y + (S 42); $Script:LnkFolder.Width = $width - (S 40) }
}

function Build-Window {
    $form                 = New-Object System.Windows.Forms.Form
    $form.Text            = "MANET radio flasher      build $($Script:BuildId)"
    $area = [System.Windows.Forms.Screen]::PrimaryScreen.WorkingArea
    $form.ClientSize = New-Object System.Drawing.Size(([math]::Min((S 838), $area.Width - 40)), ([math]::Min((S 740), $area.Height - 80)))
    $form.MinimumSize = New-Object System.Drawing.Size(([math]::Min((S 838) + 16, $area.Width - 20)), ([math]::Min((S 620) + 40, $area.Height - 40)))
    $form.StartPosition   = 'CenterScreen'
    $form.FormBorderStyle = 'Sizable'
    $form.MaximizeBox     = $true
    $form.AutoScaleMode   = 'None'
    $form.BackColor       = $Script:UI.Bg
    $form.Font            = $Script:UI.Font
    $Script:Form          = $form

    # --- header ---
    $header           = New-Object System.Windows.Forms.Panel
    $header.Location  = New-Object System.Drawing.Point((S 0), (S 0))
    $header.Size      = New-Object System.Drawing.Size((S 838), (S 104))
    $header.Anchor    = 'Top, Left, Right'
    $header.BackColor = $Script:UI.Header
    $form.Controls.Add($header)

    $Script:LblTitle = New-Text '' 20 12 798 32 $Script:UI.FontTitle $Script:UI.HeaderTxt
    $header.Controls.Add($Script:LblTitle)
    $Script:LblBlurb = New-Text '' 22 50 798 22 $Script:UI.FontSmall ([System.Drawing.Color]::FromArgb(190, 205, 220))
    $header.Controls.Add($Script:LblBlurb)
    $Script:LblSteps = New-Text '' 22 78 798 20 $Script:UI.FontSmall $Script:UI.HeaderTxt
    $header.Controls.Add($Script:LblSteps)
    $Script:Header = $header

    # --- content host ---
    $contentHost           = New-Object System.Windows.Forms.Panel
    $contentHost.Location  = New-Object System.Drawing.Point((S 0), (S 84))
    $contentHost.Size      = New-Object System.Drawing.Size((S $Script:CONTENT_W), (S $Script:CONTENT_H))
    $contentHost.BackColor = $Script:UI.Panel
    $form.Controls.Add($contentHost)
    $Script:ContentHost = $contentHost

    $Script:Pages = @{
        Hardware = Build-HardwarePage
        Prereqs  = Build-PrereqPage
        Config   = Build-ConfigPage
        Scripts  = Build-ScriptsPage
        Target   = Build-TargetPage
        Confirm  = Build-ConfirmPage
        Flash    = Build-FlashPage
        Done     = Build-DonePage
    }
    foreach ($k in $Script:Pages.Keys) { $contentHost.Controls.Add($Script:Pages[$k]) }

    # --- footer ---
    $footer           = New-Object System.Windows.Forms.Panel
    $footer.Location  = New-Object System.Drawing.Point((S 0), (S 512))
    $footer.Size      = New-Object System.Drawing.Size((S 838), (S 108))
    $footer.BackColor = $Script:UI.Bg
    $form.Controls.Add($footer)
    $Script:Footer = $footer
    $footer.Controls.Add($Script:ConfigSaveBar)

    $rule             = New-Object System.Windows.Forms.Label
    $rule.Location    = New-Object System.Drawing.Point((S 0), (S 0))
    $rule.Size        = New-Object System.Drawing.Size((S 838), (S 1))
    $rule.Anchor      = 'Top, Left, Right'
    $rule.BorderStyle = 'Fixed3D'
    $footer.Controls.Add($rule)

    $Script:BtnCancel = New-Btn 'Quit' 20 30 110 34 {
        # Nothing is asked here. Closing the form raises FormClosing, which is
        # the one place that asks, and which also covers the X in the corner.
        # Asking in both put two dialogs in front of anyone who pressed Quit.
        $Script:Form.Close()
    }
    $footer.Controls.Add($Script:BtnCancel)

    $Script:BtnBack = New-Btn 'Back' 528 30 130 34 { Invoke-Back }
    $footer.Controls.Add($Script:BtnBack)

    $Script:BtnNext = New-Btn 'Next' 668 30 150 34 { Invoke-Next }
    $Script:BtnNext.Font = $Script:UI.FontBold
    $footer.Controls.Add($Script:BtnNext)

    # The launcher may well have moved itself into a folder the user has not
    # seen, and that folder is where their saved settings and their own setup
    # scripts live. Naming it, and opening it on a click, is the answer to
    # "where did my file go".
    $Script:LnkFolder             = New-Object System.Windows.Forms.LinkLabel
    $Script:LnkFolder.Location    = New-Object System.Drawing.Point((S 20), (S 72))
    $Script:LnkFolder.Size        = New-Object System.Drawing.Size((S 798), (S 18))
    $Script:LnkFolder.Font        = $Script:UI.FontSmall
    $Script:LnkFolder.LinkColor   = $Script:UI.Header
    $Script:LnkFolder.AutoEllipsis = $true
    $Script:LnkFolder.Text        = 'Open settings and setup scripts folder'
    $Script:LnkFolder.LinkArea    = New-Object System.Windows.Forms.LinkArea(0, $Script:LnkFolder.Text.Length)
    $Script:FolderTip = New-Object System.Windows.Forms.ToolTip
    $Script:FolderTip.SetToolTip($Script:LnkFolder, $WorkDir)
    $Script:LnkFolder.Add_LinkClicked({
        try { Start-Process explorer.exe $WorkDir } catch { }
    })
    $footer.Controls.Add($Script:LnkFolder)
    $form.Add_Resize({ Update-WindowLayout; Update-Nav })
    $form.Add_Shown({ Update-WindowLayout })

    # The heartbeat for every long job. 90 ms is short enough that a progress
    # bar looks continuous and long enough that the stepping itself is not the
    # bottleneck.
    [System.Windows.Forms.Application]::add_ThreadException({
        param($sender, $e)
        Show-CrashDialog -Problem $e.Exception -Context "on the $($Script:PageOrder[$Script:PageIndex]) page"
    })

    $Script:Timer          = New-Object System.Windows.Forms.Timer
    $Script:Timer.Interval = 90
    $Script:Timer.Add_Tick({ Invoke-WorkerTick })
    $Script:Timer.Start()

    # The single confirmation, for the Quit button and the window's own X alike.
    # Takes the event args explicitly: $_ is not reliably the CancelEventArgs in
    # a PowerShell event handler, and cancelling has to actually cancel.
    $form.Add_FormClosing({
        param($closingSender, $e)

        if ($Script:Jobs.Count -gt 0 -or $Script:FlashRunning) {
            $r = [System.Windows.Forms.MessageBox]::Show($Script:Form,
                "Something is still running. Closing now can leave the card half written.`r`n`r`nClose anyway?",
                'Still working', 'YesNo', 'Warning')
            if ($r -ne [System.Windows.Forms.DialogResult]::Yes) { $e.Cancel = $true; return }
            Stop-AllJobs
        }
        $Script:Timer.Stop()
        if ($Script:R3aTempImage -and (Test-Path $Script:R3aTempImage)) {
            Remove-Item $Script:R3aTempImage -Force -ErrorAction SilentlyContinue
        }
        Clear-TemporaryFirstRun
        if ($Script:MESH_CA_PASSWORD) { $Script:MESH_CA_PASSWORD.Dispose(); $Script:MESH_CA_PASSWORD = $null }
    })

    return $form
}

# Start

function Show-StartupProblem {
    param([string]$Text)
    [System.Windows.Forms.MessageBox]::Show($Text, 'Cannot start', 'OK', 'Error') | Out-Null
}

if (-not $Preview) {
    $principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
    if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        Show-StartupProblem ("This has to run as Administrator, because writing to a card means writing to a disk.`r`n`r`n" +
                             "Close this and double-click 'Flash a Radio.cmd' instead. It asks Windows for permission first.")
        exit 1
    }
    if (-not (Test-Path $TEMPLATE_FILE)) {
        Show-StartupProblem ("firstrun.sh.template is missing from:`r`n$ScriptDir`r`n`r`n" +
                             "Copy the entire provisioning folder, including its supporting files.")
        exit 1
    }
}

Set-ConsoleWindowVisible $false

$Script:FlashFailed     = $false

# Past this point the console is hidden, so an unhandled error would look like
# the program vanishing. Anything that gets here says so in a window and puts
# the console back, where the stack trace still is.
try {
    $form = Build-Window
    Go-Page 'Config'
    [void]$form.ShowDialog()
    $form.Dispose()
} catch {
    Set-ConsoleWindowVisible $true
    Show-StartupProblem ("The flasher stopped with an error:`r`n`r`n$($_.Exception.Message)`r`n`r`n" +
                         "Nothing further has been written to any card. The console window behind this has the details.")
    Write-Output $_.ScriptStackTrace
    exit 1
}

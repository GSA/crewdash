# crewdash teardown: remove everything a crew-dash install put on this machine,
# for Windows (PowerShell 5.1 and 7; also PowerShell 7 on macOS and Linux).
# scripts/teardown.sh is its POSIX sh twin: the same options, steps, order,
# and -DryRun plan (contracts/cli.yaml, teardown). ASCII only, so Windows
# PowerShell reads it without a byte-order mark.
#
#   powershell -ExecutionPolicy Bypass -File scripts\teardown.ps1 [options]
#
# "crewdash.cmd uninstall -Purge" (scripts/setup.ps1) backs up the store and
# then removes the services, the named volumes, and the data home. It leaves
# the images and the Claude Code plugin behind, and it needs an intact data
# home. This script runs that purge and finishes the job, in this order, after
# one typed "yes":
#   1. the store: when the project's volumes exist, the purge above, which
#      takes the backup (-NoBackup skips the purge and its backup);
#   2. a sweep of every container, network, and volume still labelled with the
#      Compose project, so an install whose data home is broken or gone is
#      removed too;
#   3. the data home, refused when it holds entries a data home never has;
#      backups\ moves aside to <data home>.backups-<stamp> first and carries
#      the audit public key (keys\), so the kept audit copies stay verifiable
#      with the admin task "audit-verify --public-key";
#   4. the images: <project>:local, <project>:rollback, an app image pulled
#      with -Image, and, when no other crew-dash install is left, the pinned
#      stack images in docker\images.lock; an image a container still uses is
#      kept, and the summary names it;
#   5. for the default project only, the crewdash-hooks plugin and the
#      crew-dash marketplace, through the claude command.
# A final probe checks that each removed item is gone. The script edits no
# file it did not create, so it lists the rest for you: a telemetry block in
# ~\.claude\settings.json, PATH entries (profiles and the user Path variable),
# a running "crewdash notify", the test images, and other crew-dash installs.
#
# Options: -DataHome <dir>, -Project <name>, -NoBackup, -KeepImages,
#   -KeepPlugin, -Yes, -DryRun, -Help.
#
# The data home is -DataHome, else CREWDASH_HOME, else ~\.crewdash. The
# project is -Project, else the data home's rendered CREWDASH_PROJECT, else
# the CREWDASH_PROJECT variable, else crewdash (the order setup.ps1 uses).
#
# -DryRun prints the plan on stdout: the read-only probes, which still run,
# then one command per line, with host paths as placeholders (<DATA_HOME>,
# <SETUP>, <STAMP>). Nothing is removed. The purge shows as one shell-neutral
# "exec: <SETUP> uninstall --purge --yes ..." line in the contract's spelling,
# the way setup.ps1's plan prints "curl" for curl.exe; it runs as
# "<SETUP> uninstall -Purge -Yes ..." in a child PowerShell. Docker format
# strings quote label names with backticks (Go raw strings): Windows
# PowerShell 5.1 mangles double quotes inside a native command's arguments.
#
# Exit codes (the meanings follow contracts/cli.yaml): 0 removed, or nothing
# to remove; 1 a step failed (the summary lists what remains); 2 usage error;
# 3 refused (store volumes that cannot be backed up, or a data home with
# entries a data home never has); 4 Docker unreachable; 9 aborted.
#
# Test hook: CREWDASH_SETUP_PLATFORM forces the platform
# (windows | macos | linux | wsl), as in setup.ps1; here it only decides where
# the closing report looks for PATH entries and a running notifier.

[CmdletBinding(PositionalBinding = $false)]
param(
    [string] $DataHome = '',
    [string] $Project = '',
    [switch] $NoBackup,
    [switch] $KeepImages,
    [switch] $KeepPlugin,
    [switch] $Yes,
    [switch] $DryRun,
    [switch] $Help,
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]] $Rest = @()
)

Set-StrictMode -Version 2.0
$ErrorActionPreference = 'Stop'

$DefaultProject = 'crewdash'
$PluginId = 'crewdash-hooks@crew-dash'
$Marketplace = 'crew-dash'
$PublicKey = @('keys', 'audit_ed25519.pub.pem')
# The top-level entries of a data home (src/crewdash/admin/render.py DATA_DIRS
# and the files beside them), plus the folder files macOS and Windows Explorer
# write; any other entry stops the removal.
$DataHomeEntries = @('crewdash.yaml', 'claude.env', 'bin', 'compose', 'plugin', 'spool',
    'watermarks', 'audit', 'keys', 'backups', 'logs', '.DS_Store', 'desktop.ini')
# Development images: listed, never removed.
$DevImages = @('crewdash-test:local', 'crewdash-fresh-harness:local')
# Shell startup files, relative to HOME, searched for a PATH line off Windows.
$PosixProfiles = @('.profile', '.bashrc', '.bash_profile', '.zshrc', '.zprofile', '.zshenv',
    '.config/fish/config.fish', '.config/powershell/profile.ps1',
    '.config/powershell/Microsoft.PowerShell_profile.ps1')

$E_FAIL = 1
$E_USAGE = 2
$E_REFUSED = 3
$E_DOCKER = 4
$E_ABORTED = 9

$script:DryRunOn = [bool] $DryRun
# Captured at script scope: the path of this file, and which options were given.
$script:ScriptPath = $PSCommandPath
$script:DataHomeGiven = $PSBoundParameters.ContainsKey('DataHome')
$script:ProjectGiven = $PSBoundParameters.ContainsKey('Project')
$script:Placeholders = @()
$script:ProbeOut = ''
$script:Failures = @()
$script:Left = @()
$script:KeptBackups = ''
$script:RemovedImages = @()
$script:ImagesInUse = @()
$script:PluginRemoved = $false
$script:MarketRemoved = $false
$script:Purge = $false

# --------------------------------------------------------------- messages

function Say([string] $Text) {
    [Console]::Error.WriteLine($Text)
}

function Stop-Teardown([int] $Code, [string] $Text) {
    Say "crewdash teardown: $Text"
    exit $Code
}

function Step([string] $Text) {
    if (-not $script:DryRunOn) { Say "==> $Text" }
}

function Show-Usage {
    $lines = @(
        'usage: powershell -ExecutionPolicy Bypass -File scripts\teardown.ps1 [options]',
        '',
        'Remove everything a crew-dash install put on this machine: the Compose',
        "project's containers, networks, and volumes (after a store backup), the data",
        'home (its backups are kept beside it), the app and stack images, and the',
        'Claude Code plugin and marketplace. It asks for a typed yes first.',
        '',
        'options:',
        '  -DataHome <dir>    data home (default: $env:CREWDASH_HOME, else ~\.crewdash)',
        "  -Project <name>    Compose project (default: the data home's, else crewdash)",
        '  -NoBackup          skip the store backup (a store that cannot start, or',
        '                     volumes whose data home is gone)',
        '  -KeepImages        leave every image in place',
        '  -KeepPlugin        leave the Claude Code plugin and marketplace in place',
        '  -Yes               skip the typed yes',
        '  -DryRun            print the plan; change nothing',
        '  -Help              print this help'
    )
    foreach ($line in $lines) { [Console]::Out.WriteLine($line) }
}

function Stop-Usage([string] $Text) {
    Say "crewdash teardown: $Text"
    Say "run 'powershell -File scripts\teardown.ps1 -Help' for usage"
    exit $E_USAGE
}

function Add-Failure([string] $Text) {
    $script:Failures += "  - $Text"
}

function Add-Left([string] $Text) {
    $script:Left += "  - $Text"
}

# ------------------------------------------------------------ plan output

function Add-Placeholder([string] $Path, [string] $Name) {
    if (-not [string]::IsNullOrEmpty($Path)) {
        $script:Placeholders += New-Object PSObject -Property @{ Path = $Path; Name = $Name }
        $script:Placeholders = @($script:Placeholders | Sort-Object -Property `
            @{ Expression = { $_.Path.Length }; Descending = $true }, `
            @{ Expression = { $_.Name }; Ascending = $true })
    }
}

function Convert-Placeholders([string] $Text) {
    $out = $Text
    foreach ($entry in $script:Placeholders) {
        $out = $out.Replace($entry.Path, $entry.Name)
    }
    if ($out.Contains('<') -and $out.Contains('\')) { $out = $out.Replace('\', '/') }
    return $out
}

function Write-Plan([string] $Text) {
    [Console]::Out.WriteLine($Text)
}

function Write-PlanCommand([string[]] $Parts) {
    $shown = New-Object System.Collections.Generic.List[string]
    foreach ($part in $Parts) {
        $text = Convert-Placeholders $part
        if ($text -eq '' -or $text.Contains(' ')) { $text = "'" + $text + "'" }
        $shown.Add($text)
    }
    Write-Plan ($shown -join ' ')
}

function Write-PlanText([string] $Text) {
    if ($script:DryRunOn) { Write-Plan (Convert-Placeholders $Text) }
}

# Every call gets an empty stdin (an empty pipeline closes it), so none of
# them can consume the typed confirmation.

# Invoke-Probe: a read-only call, also run in a dry run; stdout lands in
# $script:ProbeOut; returns the exit code.
function Invoke-Probe([string] $Exe, [string[]] $CommandArgs) {
    if ($script:DryRunOn) { Write-PlanCommand (@($Exe) + $CommandArgs) }
    $script:ProbeOut = ''
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $output = @() | & $Exe @CommandArgs 2>$null
        $code = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $previous
    }
    if ($null -ne $output) {
        $script:ProbeOut = ((@($output) | ForEach-Object { [string] $_ }) -join "`n").TrimEnd()
    }
    return [int] $code
}

# Invoke-Act: a call that changes something; printed only in a dry run. Its
# output passes through to stdout; returns the exit code.
function Invoke-Act([string] $Exe, [string[]] $CommandArgs) {
    if ($script:DryRunOn) {
        Write-PlanCommand (@($Exe) + $CommandArgs)
        return 0
    }
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        @() | & $Exe @CommandArgs | ForEach-Object { [Console]::Out.WriteLine([string] $_) }
        $code = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $previous
    }
    return [int] $code
}

# ------------------------------------------------------------- helpers

function Get-Lines([string] $Text) {
    return @($Text -split "`r?`n" | Where-Object { $_ -ne '' })
}

function Join-Parts([string] $Base, [string[]] $Parts) {
    $out = $Base
    foreach ($part in $Parts) { $out = Join-Path $out $part }
    return $out
}

function Get-AbsolutePath([string] $Path) {
    if (-not [System.IO.Path]::IsPathRooted($Path)) {
        $Path = [System.IO.Path]::Combine((Get-Location).ProviderPath, $Path)
    }
    $full = [System.IO.Path]::GetFullPath($Path)
    $root = [System.IO.Path]::GetPathRoot($full)
    if ($full.Length -gt $root.Length) { $full = $full.TrimEnd([char[]] @('\', '/')) }
    return $full
}

# Get-DigestRef: name:tag@digest -> name@digest, the form Docker Desktop's
# image store finds (see Get-DigestRef in scripts/setup.ps1).
function Get-DigestRef([string] $Ref) {
    $at = $Ref.IndexOf('@')
    if ($at -lt 0) { return $Ref }
    $name = $Ref.Substring(0, $at)
    $digest = $Ref.Substring($at + 1)
    $slash = $name.LastIndexOf('/')
    $colon = $name.LastIndexOf(':')
    if ($colon -gt $slash) { $name = $name.Substring(0, $colon) }
    return "$name@$digest"
}

function Get-EnvValue([string] $Name, [string] $Default) {
    $file = Join-Parts $script:DH @('compose', '.env')
    $value = ''
    if (Test-Path -LiteralPath $file) {
        foreach ($line in Get-Content -LiteralPath $file) {
            if ($line.StartsWith("$Name=")) { $value = $line.Substring($Name.Length + 1) }
        }
    }
    if ($value -eq '') { return $Default }
    return $value
}

# ------------------------------------------------------------ settings

function Resolve-Arguments {
    $rest = @($Rest | Where-Object { $null -ne $_ -and $_ -ne '' })
    if ($Help -or ($rest.Count -gt 0 -and @('help', '-h', '--help', '-?') -contains $rest[0])) {
        Show-Usage
        exit 0
    }
    if ($rest.Count -gt 0) { Stop-Usage "unknown option: $($rest[0])" }
    if ($script:DataHomeGiven -and $DataHome -eq '') { Stop-Usage '-DataHome needs a value' }
    if ($script:ProjectGiven -and $Project -eq '') { Stop-Usage '-Project needs a value' }
}

function Get-Platform {
    $forced = $env:CREWDASH_SETUP_PLATFORM
    if (-not [string]::IsNullOrEmpty($forced)) {
        if (@('windows', 'macos', 'linux', 'wsl') -notcontains $forced) {
            Stop-Usage 'CREWDASH_SETUP_PLATFORM must be windows, macos, linux, or wsl'
        }
        return $forced
    }
    if ($PSVersionTable.PSEdition -eq 'Desktop') { return 'windows' }
    if ($IsWindows) { return 'windows' }
    if ($IsMacOS) { return 'macos' }
    if ((Test-Path '/proc/version') -and ((Get-Content -Raw '/proc/version') -match 'microsoft')) {
        return 'wsl'
    }
    return 'linux'
}

function Resolve-Paths {
    $scriptDir = Split-Path -Parent $script:ScriptPath
    if ($DataHome -ne '') {
        $dh = $DataHome
    } elseif (-not [string]::IsNullOrEmpty($env:CREWDASH_HOME)) {
        $dh = $env:CREWDASH_HOME
    } else {
        $dh = Join-Path $HOME '.crewdash'
    }
    if ($dh.Contains("`n") -or $dh.Contains("`t") -or $dh.Contains(',')) {
        Stop-Usage '-DataHome: paths with a newline, tab, or comma are not supported'
    }
    $script:DH = Get-AbsolutePath $dh
    $homeFull = Get-AbsolutePath $HOME
    if ($script:DH -eq [System.IO.Path]::GetPathRoot($script:DH) -or $script:DH -eq $homeFull) {
        Stop-Teardown $E_USAGE "refusing data home $($script:DH)"
    }
    # The purge runs the checkout's setup script, else the data home's
    # installed copy of it.
    $script:Setup = ''
    if (Test-Path -LiteralPath (Join-Path $scriptDir 'setup.ps1')) {
        $script:Setup = Join-Path $scriptDir 'setup.ps1'
    } elseif (Test-Path -LiteralPath (Join-Parts $script:DH @('bin', 'crewdash.ps1'))) {
        $script:Setup = Join-Parts $script:DH @('bin', 'crewdash.ps1')
    }
    $script:RepoLock = ''
    $lock = [System.IO.Path]::Combine($scriptDir, '..', 'docker', 'images.lock')
    if (Test-Path -LiteralPath $lock) { $script:RepoLock = Get-AbsolutePath $lock }
}

function Set-Project {
    $name = $Project
    if ($name -eq '') {
        $fallback = [string] $env:CREWDASH_PROJECT
        if ($fallback -eq '') { $fallback = $DefaultProject }
        $name = Get-EnvValue 'CREWDASH_PROJECT' $fallback
    }
    if ($name -cnotmatch '^[a-z0-9]') { Stop-Usage '--project: start with a lowercase letter or a digit' }
    if ($name -cmatch '[^a-z0-9_-]') { Stop-Usage '--project: use lowercase letters, digits, - and _' }
    if ($name.Length -gt 63) { Stop-Usage '--project: at most 63 characters' }
    $script:ComposeProject = $name
    # The named volumes docker/compose.yaml declares for the project.
    $script:NamedVolumes = @("${name}_clickhouse", "${name}_clickhouse_logs", "${name}_otelcol")
    $script:PortOtlpGrpc = Get-EnvValue 'CREWDASH_PORT_OTLP_GRPC' '4317'
    $script:AppImage = Get-EnvValue 'CREWDASH_IMAGE' ''
}

# ------------------------------------------------------------- inventory

function Assert-Docker {
    if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
        Stop-Teardown $E_DOCKER 'the docker command was not found; Docker is needed to find and remove the stack'
    }
    if ((Invoke-Probe 'docker' @('info', '--format', '{{.ServerVersion}}')) -ne 0) {
        Stop-Teardown $E_DOCKER 'Docker is not reachable; start Docker (Desktop) and try again'
    }
}

function Find-Containers {
    $code = Invoke-Probe 'docker' @('ps', '--all', '--filter',
        "label=com.docker.compose.project=$($script:ComposeProject)", '--format', '{{.Names}}')
    if ($code -ne 0) { Stop-Teardown $E_FAIL 'docker ps failed' }
    $script:Containers = @(Get-Lines $script:ProbeOut)
}

function Find-Networks {
    $code = Invoke-Probe 'docker' @('network', 'ls', '--filter',
        "label=com.docker.compose.project=$($script:ComposeProject)", '--format', '{{.Name}}')
    if ($code -ne 0) { Stop-Teardown $E_FAIL 'docker network ls failed' }
    $script:Networks = @(Get-Lines $script:ProbeOut)
}

# Find-Volumes: the project's named volumes, and any volume labelled with it.
function Find-Volumes {
    $code = Invoke-Probe 'docker' @('volume', 'ls', '--format',
        '{{.Name}}|{{.Label `com.docker.compose.project`}}')
    if ($code -ne 0) { Stop-Teardown $E_FAIL 'docker volume ls failed' }
    $script:VolumeRows = @(Get-Lines $script:ProbeOut)
    $found = @()
    foreach ($row in $script:VolumeRows) {
        $fields = $row.Split([char[]] @('|'), 2)
        $volume = $fields[0]
        $owner = ''
        if ($fields.Count -gt 1) { $owner = $fields[1] }
        if ($script:NamedVolumes -ccontains $volume -or $owner -ceq $script:ComposeProject) {
            $found += $volume
        }
    }
    $script:Volumes = $found
}

function Add-Install([string] $Name, [string] $Dir) {
    foreach ($item in $script:OtherInstalls) {
        if ($item.Project -ceq $Name) { return }
    }
    $script:OtherInstalls += New-Object PSObject -Property @{ Project = $Name; Dir = $Dir }
}

# Find-Installs: the other crew-dash projects on this machine: a project with
# a sealer container (a service only crew-dash has; its working folder is
# <data home>/compose), or a stopped one with a <project>_otelcol volume (its
# data home is unknown then).
function Find-Installs {
    $code = Invoke-Probe 'docker' @('ps', '--all', '--filter', 'label=com.docker.compose.service=sealer',
        '--format', '{{.Label `com.docker.compose.project`}}|{{.Label `com.docker.compose.project.working_dir`}}')
    if ($code -ne 0) { Stop-Teardown $E_FAIL 'docker ps failed' }
    $script:OtherInstalls = @()
    foreach ($row in (Get-Lines $script:ProbeOut)) {
        $fields = $row.Split([char[]] @('|'), 2)
        $name = $fields[0]
        $dir = ''
        if ($fields.Count -gt 1) { $dir = $fields[1] }
        if ($dir.EndsWith('/compose') -or $dir.EndsWith('\compose')) {
            $dir = $dir.Substring(0, $dir.Length - '/compose'.Length)
        }
        if ($name -ne '' -and $name -cne $script:ComposeProject) { Add-Install $name $dir }
    }
    foreach ($row in $script:VolumeRows) {
        $fields = $row.Split([char[]] @('|'), 2)
        if ($fields.Count -lt 2) { continue }
        $owner = $fields[1]
        if ($owner -ne '' -and $owner -cne $script:ComposeProject -and $fields[0] -ceq "${owner}_otelcol") {
            Add-Install $owner ''
        }
    }
}

# Get-LockRefs: name@digest of every stack image in an images.lock.
function Get-LockRefs([string] $File) {
    $refs = New-Object System.Collections.Generic.List[string]
    if ($File -eq '' -or -not (Test-Path -LiteralPath $File)) { return $refs.ToArray() }
    $section = ''
    $imageName = ''
    $digest = ''
    foreach ($line in (Get-Content -LiteralPath $File)) {
        $flush = $false
        if ($line -match '^[^ #]') {
            $flush = ($section -eq 'stack:')
            $section = ($line.Trim() -split '\s+')[0]
        } elseif ($section -eq 'stack:' -and $line -match '^  [^ ]') {
            $flush = $true
        } elseif ($section -eq 'stack:') {
            $fields = @($line.Trim() -split '\s+')
            if ($fields.Count -ge 2 -and $fields[0] -eq 'image:') { $imageName = $fields[1] }
            if ($fields.Count -ge 2 -and $fields[0] -eq 'digest:') { $digest = $fields[1] }
        }
        if ($flush) {
            if ($imageName -ne '' -and $digest -ne '') { $refs.Add("$imageName@$digest") }
            $imageName = ''
            $digest = ''
        }
    }
    if ($section -eq 'stack:' -and $imageName -ne '' -and $digest -ne '') {
        $refs.Add("$imageName@$digest")
    }
    return $refs.ToArray()
}

function Add-Candidate([string] $Ref) {
    if ($Ref -ne '' -and $script:Candidates -cnotcontains $Ref) { $script:Candidates += $Ref }
}

# Find-Images: the images of this install that are present. The pinned stack
# images belong to every crew-dash install, so they go only with the last one
# (the python base has no container to keep it). The data home's images.lock
# pins what is installed; the checkout's may be newer.
function Find-Images {
    $script:Images = @()
    if ($KeepImages) { return }
    $script:Candidates = @()
    Add-Candidate "$($script:ComposeProject):local"
    Add-Candidate "$($script:ComposeProject):rollback"
    if ($script:AppImage -ne '') { Add-Candidate (Get-DigestRef $script:AppImage) }
    if ($script:OtherInstalls.Count -eq 0) {
        foreach ($lock in @((Join-Parts $script:DH @('compose', 'images.lock')), $script:RepoLock)) {
            foreach ($ref in @(Get-LockRefs $lock)) { Add-Candidate $ref }
        }
    }
    foreach ($ref in $script:Candidates) {
        if ((Invoke-Probe 'docker' @('image', 'inspect', '--format', '{{.Id}}', $ref)) -eq 0) {
            $script:Images += $ref
        }
    }
}

function Find-DevImages {
    $script:DevFound = @()
    foreach ($ref in $DevImages) {
        if ((Invoke-Probe 'docker' @('image', 'inspect', '--format', '{{.Id}}', $ref)) -eq 0) {
            $script:DevFound += $ref
        }
    }
}

# Get-ClaudeLists: PluginListed and MarketListed from the claude command.
function Get-ClaudeLists {
    $script:PluginListed = $false
    $script:MarketListed = $false
    if ((Invoke-Probe 'claude' @('plugin', 'list', '--json')) -ne 0) {
        Stop-Teardown $E_FAIL 'claude plugin list failed; pass -KeepPlugin to leave the plugin alone'
    }
    $script:PluginListed = $script:ProbeOut.Contains('"' + $PluginId + '"')
    if ((Invoke-Probe 'claude' @('plugin', 'marketplace', 'list', '--json')) -ne 0) {
        Stop-Teardown $E_FAIL 'claude plugin marketplace list failed; pass -KeepPlugin to leave the marketplace alone'
    }
    $script:MarketListed = ($script:ProbeOut -match ('"name"\s*:\s*"' + [regex]::Escape($Marketplace) + '"'))
}

# Find-Plugin: the plugin and marketplace, for the default project only (a
# drill's intake is not the one the plugin posts to).
function Find-Plugin {
    $script:PluginFound = $false
    $script:MarketFound = $false
    $script:ClaudeMissing = $false
    if ($script:ComposeProject -cne $DefaultProject -or $KeepPlugin) { return }
    if (-not (Get-Command claude -ErrorAction SilentlyContinue)) {
        $script:ClaudeMissing = $true
        return
    }
    Get-ClaudeLists
    $script:PluginFound = $script:PluginListed
    $script:MarketFound = $script:MarketListed
}

# Test-DataHome: DhState is absent, installed (Compose files and .env), or
# partial. Refuses a folder that holds anything a data home never has, or none
# of the files every install step from the first one writes.
function Test-DataHome {
    $script:DhState = 'absent'
    if (-not (Test-Path -LiteralPath $script:DH)) { return }
    $item = Get-Item -LiteralPath $script:DH -Force
    if (-not $item.PSIsContainer -or ($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint)) {
        Stop-Teardown $E_REFUSED "refusing $($script:DH): it is not a folder"
    }
    $entries = @(Get-ChildItem -LiteralPath $script:DH -Force)
    $foreign = @($entries | Where-Object { $DataHomeEntries -cnotcontains $_.Name } |
        ForEach-Object { $_.Name } | Sort-Object)
    if ($foreign.Count -gt 0) {
        Stop-Teardown $E_REFUSED "refusing to remove $($script:DH): it holds $($foreign -join ', '), which a crew-dash data home never has; move them out, or pass the right -DataHome"
    }
    $markers = @(@('compose', 'images.lock'), @('compose', 'compose.yaml'), @('crewdash.yaml'), @('claude.env'))
    $marked = $false
    foreach ($marker in $markers) {
        if (Test-Path -LiteralPath (Join-Parts $script:DH $marker) -PathType Leaf) { $marked = $true }
    }
    if ($entries.Count -gt 0 -and -not $marked) {
        Stop-Teardown $E_REFUSED "refusing to remove $($script:DH): it has none of crewdash.yaml, claude.env, compose/compose.yaml, or compose/images.lock"
    }
    if ((Test-Path -LiteralPath (Join-Parts $script:DH @('compose', 'compose.yaml'))) -and
        (Test-Path -LiteralPath (Join-Parts $script:DH @('compose', '.env')))) {
        $script:DhState = 'installed'
    } else {
        $script:DhState = 'partial'
    }
}

function Invoke-Inventory {
    Find-Containers
    Find-Networks
    Find-Volumes
    Find-Installs
    Test-DataHome
    Find-Images
    Find-DevImages
    Find-Plugin
}

# Invoke-Decide: Purge is set when the store volumes exist and get a backup
# through "crewdash uninstall -Purge"; without a way to take it, refuse.
function Invoke-Decide {
    $script:Purge = $false
    if ($script:Volumes.Count -eq 0 -or $NoBackup) { return }
    if ($script:DhState -ne 'installed') {
        Stop-Teardown $E_REFUSED "the store volumes ($($script:Volumes -join ' ')) exist, but $($script:DH) has no Compose files to back them up with; pass -NoBackup to delete them without a backup"
    }
    if ($script:Setup -eq '') {
        Stop-Teardown $E_REFUSED "no setup script to take the store backup (scripts\setup.ps1 beside this script, or $(Join-Parts $script:DH @('bin', 'crewdash.ps1'))); pass -NoBackup to delete the store without a backup"
    }
    $script:Purge = $true
}

function Test-NothingFound {
    return ($script:Containers.Count -eq 0 -and $script:Networks.Count -eq 0 -and
        $script:Volumes.Count -eq 0 -and $script:DhState -eq 'absent' -and
        $script:Images.Count -eq 0 -and -not $script:PluginFound -and -not $script:MarketFound)
}

function Show-Row([string] $Name, [string] $Text) {
    if ($Text -ne '') { Say ('  ' + $Name.PadRight(12) + ' ' + $Text) }
}

function Show-Inventory {
    Say "crewdash teardown: project $($script:ComposeProject), data home $($script:DH)"
    Say 'This removes:'
    Show-Row 'containers' ($script:Containers -join ' ')
    Show-Row 'networks' ($script:Networks -join ' ')
    if ($script:Purge) {
        Show-Row 'volumes' "$($script:Volumes -join ' ') (crewdash uninstall -Purge backs up the store first)"
    } elseif ($script:Volumes.Count -gt 0) {
        Show-Row 'volumes' "$($script:Volumes -join ' ') (no backup: -NoBackup)"
    }
    if ($script:DhState -ne 'absent') {
        if (Test-Path -LiteralPath (Join-Path $script:DH 'backups') -PathType Container) {
            Show-Row 'data home' "$($script:DH) (its backups move to $($script:DH).backups-$($script:Stamp))"
        } else {
            Show-Row 'data home' $script:DH
        }
    }
    Show-Row 'images' ($script:Images -join ' ')
    if ($script:PluginFound) { Show-Row 'plugin' "$PluginId (Claude Code)" }
    if ($script:MarketFound) { Show-Row 'marketplace' "$Marketplace (Claude Code)" }
}

function Confirm-Teardown {
    if ($Yes) {
        Write-PlanText 'confirm: skipped by the yes option'
        return
    }
    if ($script:DryRunOn) {
        Write-PlanText 'confirm: type yes to remove everything listed'
        return
    }
    [Console]::Error.Write('Type yes to remove everything listed above: ')
    $answer = [Console]::In.ReadLine()
    if ($null -eq $answer -or $answer.Trim() -ne 'yes') {
        Stop-Teardown $E_ABORTED 'aborted; nothing was removed'
    }
}

# --------------------------------------------------------------- removal

# Save-PublicKey: copy the audit public key into backups\keys\, which restore
# and backup retention ignore (they take only <stamp> folders), so the purge or
# the move below carries it out with the backups. The private key stays behind.
function Save-PublicKey {
    $source = Join-Parts $script:DH $PublicKey
    $backups = Join-Path $script:DH 'backups'
    if (-not (Test-Path -LiteralPath $source -PathType Leaf) -or
        -not (Test-Path -LiteralPath $backups -PathType Container)) { return }
    $target = Join-Parts $backups $PublicKey
    Write-PlanText "file: copy $source $target"
    if (-not $script:DryRunOn) {
        $null = New-Item -ItemType Directory -Force -Path (Join-Path $backups 'keys')
        Copy-Item -Force -LiteralPath $source -Destination $target
    }
}

function Get-BackupDirs {
    $parent = Split-Path -Parent $script:DH
    $leaf = Split-Path -Leaf $script:DH
    if (-not (Test-Path -LiteralPath $parent)) { return @() }
    return @(Get-ChildItem -LiteralPath $parent -Directory -Force |
        Where-Object { $_.Name.StartsWith("$leaf.backups-") } | ForEach-Object { $_.FullName })
}

function Get-ShellPath {
    $exe = ''
    try { $exe = [string] (Get-Process -Id $PID).Path } catch { $exe = '' }
    if ($exe -ne '') { return $exe }
    if ($PSVersionTable.PSEdition -eq 'Desktop') { return 'powershell.exe' }
    return 'pwsh'
}

function Invoke-PurgeStep {
    if (-not $script:Purge) { return }
    Step 'back up the store, then purge (crewdash uninstall -Purge)'
    Save-PublicKey
    if ($script:DryRunOn) {
        Write-PlanText "exec: $($script:Setup) uninstall --purge --yes --data-home $($script:DH) --project $($script:ComposeProject)"
        $script:KeptBackups = "$($script:DH).backups-$($script:Stamp)"
        return
    }
    $before = @(Get-BackupDirs)
    $code = Invoke-Act (Get-ShellPath) @('-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass',
        '-File', $script:Setup, 'uninstall', '-Purge', '-Yes', '-DataHome', $script:DH,
        '-Project', $script:ComposeProject)
    if ($code -ne 0) {
        Stop-Teardown $E_FAIL 'the purge failed (see above), so nothing else was removed; fix the cause and rerun, or pass -NoBackup to remove the store without a backup'
    }
    foreach ($dir in @(Get-BackupDirs)) {
        if ($before -notcontains $dir) { $script:KeptBackups = $dir }
    }
}

# Invoke-SweepStep: what the purge left, or with no purge, everything the
# inventory found. A failure stops here: the data home still holds what a
# rerun needs.
function Invoke-SweepStep {
    if ($script:Purge) {
        if ($script:DryRunOn) {
            Write-PlanText "note: then remove any container, network, or volume the purge left with the label com.docker.compose.project=$($script:ComposeProject)"
            return
        }
        Find-Containers
        Find-Networks
        Find-Volumes
    }
    if ($script:Containers.Count + $script:Networks.Count + $script:Volumes.Count -eq 0) { return }
    Step "remove the project's containers, networks, and volumes"
    # Each call's own status is not the verdict: the probes below decide what
    # remains, and Docker has printed the reason of any failure.
    if ($script:Containers.Count -gt 0) {
        $null = Invoke-Act 'docker' (@('rm', '--force', '--volumes') + $script:Containers)
    }
    if ($script:Networks.Count -gt 0) {
        $null = Invoke-Act 'docker' (@('network', 'rm') + $script:Networks)
    }
    if ($script:Volumes.Count -gt 0) {
        $null = Invoke-Act 'docker' (@('volume', 'rm') + $script:Volumes)
    }
    if ($script:DryRunOn) { return }
    Find-Containers
    Find-Networks
    Find-Volumes
    if ($script:Containers.Count + $script:Networks.Count + $script:Volumes.Count -gt 0) {
        $msg = 'could not remove:'
        if ($script:Containers.Count -gt 0) { $msg += " containers $($script:Containers -join ' ');" }
        if ($script:Networks.Count -gt 0) { $msg += " networks $($script:Networks -join ' ');" }
        if ($script:Volumes.Count -gt 0) { $msg += " volumes $($script:Volumes -join ' ');" }
        if ($script:KeptBackups -ne '') {
            $msg += " the store backup is in $($script:KeptBackups), so rerun with -NoBackup"
        } else {
            $msg += ' nothing else was removed; fix the cause and rerun'
        }
        Stop-Teardown $E_FAIL $msg
    }
}

function Remove-DataHomeStep {
    if ($script:Purge -and $script:DryRunOn) { return }
    if ($script:DhState -eq 'absent') { return }
    if (-not $script:DryRunOn -and -not (Test-Path -LiteralPath $script:DH)) { return }
    Step 'remove the data home'
    $backups = Join-Path $script:DH 'backups'
    if (Test-Path -LiteralPath $backups -PathType Container) {
        Save-PublicKey
        $target = "$($script:DH).backups-$($script:Stamp)"
        Write-PlanText "file: move $backups $target"
        if (-not $script:DryRunOn) {
            if (Test-Path -LiteralPath $target) {
                Stop-Teardown $E_FAIL "$target already exists; rerun in a second"
            }
            Move-Item -LiteralPath $backups -Destination $target
        }
        $script:KeptBackups = $target
    }
    Write-PlanText "file: remove $($script:DH)"
    if (-not $script:DryRunOn) {
        try {
            Remove-Item -LiteralPath $script:DH -Recurse -Force
        } catch {
            Say "crewdash teardown: $($_.Exception.Message)"
            Add-Failure "the data home $($script:DH) could not be removed (see above)"
        }
    }
}

function Remove-ImagesStep {
    if ($script:Images.Count -eq 0) { return }
    Step 'remove the images'
    foreach ($ref in $script:Images) {
        if (-not $script:DryRunOn) {
            if ((Invoke-Probe 'docker' @('ps', '--all', '--filter', "ancestor=$ref", '--format', '{{.Names}}')) -ne 0) {
                Add-Failure "image ${ref}: docker ps failed, so it was not removed"
                continue
            }
            if ($script:ProbeOut -ne '') {
                $script:ImagesInUse += "$ref (used by $((Get-Lines $script:ProbeOut) -join ' '))"
                continue
            }
        }
        if ((Invoke-Act 'docker' @('image', 'rm', $ref)) -eq 0) {
            $script:RemovedImages += $ref
        } else {
            Add-Failure "image ${ref}: docker image rm failed (see above)"
        }
    }
}

function Remove-PluginStep {
    if (-not $script:PluginFound -and -not $script:MarketFound) { return }
    Step 'remove the Claude Code plugin and marketplace'
    if ($script:PluginFound) {
        if ((Invoke-Act 'claude' @('plugin', 'uninstall', $PluginId)) -eq 0) {
            $script:PluginRemoved = $true
        } else {
            Add-Failure "claude plugin uninstall $PluginId failed (see above)"
        }
    }
    if ($script:MarketFound) {
        if ((Invoke-Act 'claude' @('plugin', 'marketplace', 'remove', $Marketplace)) -eq 0) {
            $script:MarketRemoved = $true
        } else {
            Add-Failure "claude plugin marketplace remove $Marketplace failed (see above)"
        }
    }
}

# Test-Removed: each item a step reported removed is gone.
function Test-Removed {
    if ($script:DryRunOn) { return }
    if (Test-Path -LiteralPath $script:DH) {
        if (-not (($script:Failures -join "`n").Contains("$($script:DH) could not be removed"))) {
            Add-Failure "the data home $($script:DH) is still there"
        }
    }
    foreach ($ref in $script:RemovedImages) {
        if ((Invoke-Probe 'docker' @('image', 'inspect', '--format', '{{.Id}}', $ref)) -eq 0) {
            Add-Failure "image $ref is still there"
        }
    }
    if ($script:PluginRemoved -or $script:MarketRemoved) {
        Get-ClaudeLists
        if ($script:PluginRemoved -and $script:PluginListed) {
            Add-Failure "the plugin $PluginId is still installed, probably in a project scope: run claude plugin uninstall $PluginId --scope project (or local) in that project"
        }
        if ($script:MarketRemoved -and $script:MarketListed) {
            Add-Failure "the marketplace $Marketplace is still configured"
        }
    }
}

# ------------------------------------------------------------- the rest

# Get-ProfileFiles: the startup files that may put the data home's bin on PATH.
function Get-ProfileFiles {
    $files = @()
    if ($script:Platform -eq 'windows') {
        $docs = [Environment]::GetFolderPath('MyDocuments')
        foreach ($folder in @('WindowsPowerShell', 'PowerShell')) {
            foreach ($name in @('profile.ps1', 'Microsoft.PowerShell_profile.ps1')) {
                $files += Join-Parts $docs @($folder, $name)
            }
        }
    } else {
        foreach ($relative in $PosixProfiles) { $files += Join-Parts $HOME ($relative.Split('/')) }
    }
    return $files
}

# Write-ProfileNotes: profile lines, and on Windows the user Path variable,
# that put the data home's bin on PATH.
function Write-ProfileNotes {
    $bin = Join-Path $script:DH 'bin'
    $patterns = @($bin, $bin.Replace('\', '/'))
    $homeFull = Get-AbsolutePath $HOME
    $prefix = $homeFull + [System.IO.Path]::DirectorySeparatorChar
    if ($script:DH.StartsWith($prefix)) {
        $relative = $script:DH.Substring($prefix.Length)
        foreach ($root in @('$HOME', '~', '$env:USERPROFILE')) {
            $patterns += "$root\$relative\bin"
            $patterns += "$root/$($relative.Replace('\', '/'))/bin"
        }
    }
    foreach ($file in (Get-ProfileFiles)) {
        if (-not (Test-Path -LiteralPath $file -PathType Leaf)) { continue }
        $hits = @(Select-String -LiteralPath $file -SimpleMatch -Pattern $patterns |
            ForEach-Object { $_.LineNumber } | Sort-Object -Unique)
        if ($hits.Count -gt 0) {
            Add-Left "$file (line $($hits -join ' ')) puts $bin on PATH; delete that line"
        }
    }
    if ($script:Platform -eq 'windows') {
        $userPath = [string] [Environment]::GetEnvironmentVariable('Path', 'User')
        foreach ($entry in $userPath.Split(';')) {
            if ($entry.TrimEnd('\') -eq $bin) {
                Add-Left "your user Path variable holds $bin; remove that entry"
            }
        }
    }
}

function Write-SettingsNote {
    $file = Join-Parts $HOME @('.claude', 'settings.json')
    if (-not (Test-Path -LiteralPath $file -PathType Leaf)) { return }
    $pattern = '(127\.0\.0\.1|localhost):' + [regex]::Escape($script:PortOtlpGrpc) + '([^0-9]|$)'
    if (Select-String -LiteralPath $file -Pattern $pattern -Quiet) {
        Add-Left "$file still sends Claude Code telemetry to port $($script:PortOtlpGrpc): delete CLAUDE_CODE_ENABLE_TELEMETRY and the OTEL_* variables from its env block (docs/INSTALL.md, Collection modes)"
    }
}

# Write-NotifyNote: a "crewdash notify" still running from this data home or a
# checkout.
function Write-NotifyNote {
    $rows = @()
    if ($script:Platform -eq 'windows') {
        try {
            $rows = @(Get-CimInstance Win32_Process -ErrorAction Stop |
                ForEach-Object { "$($_.ProcessId) $($_.CommandLine)" })
        } catch {
            Add-Left 'could not list processes to look for a running crewdash notify'
            return
        }
    } elseif (Get-Command ps -CommandType Application -ErrorAction SilentlyContinue) {
        $previous = $ErrorActionPreference
        $ErrorActionPreference = 'Continue'
        try {
            $rows = @(& ps -A -o 'pid=' -o 'args=' 2>$null | ForEach-Object { ([string] $_).Trim() })
        } finally {
            $ErrorActionPreference = $previous
        }
    } else {
        Add-Left 'could not list processes to look for a running crewdash notify'
        return
    }
    $bin = [regex]::Escape((Join-Path $script:DH 'bin'))
    $pattern = '(' + $bin + '[\\/]crewdash(\.ps1)?|setup\.(sh|ps1))"?\s+notify\b'
    $pids = @($rows | Where-Object { $_ -match $pattern } | ForEach-Object { ($_ -split '\s+')[0] })
    if ($pids.Count -gt 0) {
        $list = $pids -join ' '
        Add-Left "crewdash notify is still running (PID $list); stop it with: Stop-Process -Id $($pids -join ',')"
    }
}

function Write-InstallNotes {
    foreach ($item in $script:OtherInstalls) {
        if ($item.Dir -ne '') {
            Add-Left "another crew-dash install: project $($item.Project), data home $($item.Dir); remove it with: scripts\teardown.ps1 -Project $($item.Project) -DataHome $($item.Dir)"
        } else {
            Add-Left "another crew-dash install: project $($item.Project) (stopped); remove it with: scripts\teardown.ps1 -Project $($item.Project) -DataHome <its data home>"
        }
    }
    if ($script:OtherInstalls.Count -gt 0 -and -not $KeepImages) {
        Add-Left 'the pinned stack images (docker/images.lock) are kept for the other crew-dash installs; the last teardown removes them'
    }
}

function Write-Left {
    if ($script:KeptBackups -ne '') {
        Add-Left "backups kept in $($script:KeptBackups) (audit public key in its keys folder); delete it when you no longer need it"
    }
    foreach ($dir in @(Get-BackupDirs)) {
        if ($dir -ne $script:KeptBackups) { Add-Left "older backups kept in $dir" }
    }
    foreach ($line in $script:ImagesInUse) { Add-Left "image $line kept: a container still uses it" }
    foreach ($ref in $script:DevFound) { Add-Left "test image $ref; remove it with: docker image rm $ref" }
    if ($KeepImages) { Add-Left 'images kept (-KeepImages)' }
    if ($script:ComposeProject -ceq $DefaultProject -and $KeepPlugin) {
        Add-Left 'Claude Code plugin and marketplace kept (-KeepPlugin)'
    }
    if ($script:ClaudeMissing) {
        Add-Left "claude is not on PATH, so the plugin was not checked; if you installed it: claude plugin uninstall $PluginId, then claude plugin marketplace remove $Marketplace"
    }
    Write-SettingsNote
    Write-ProfileNotes
    Write-NotifyNote
    Write-InstallNotes
    if ($script:Left.Count -gt 0) {
        Say 'Left in place (this script does not remove these):'
        foreach ($line in $script:Left) { Say $line }
    }
}

# ------------------------------------------------------------------ main

Resolve-Arguments
$script:Platform = Get-Platform
Resolve-Paths
Set-Project
$script:Stamp = (Get-Date).ToUniversalTime().ToString("yyyyMMdd'T'HHmmss'Z'")
Add-Placeholder $script:DH '<DATA_HOME>'
Add-Placeholder $script:Setup '<SETUP>'
Add-Placeholder $script:Stamp '<STAMP>'
if ($script:DryRunOn) { Write-Plan 'plan: teardown' }
Assert-Docker
Invoke-Inventory
if (Test-NothingFound) {
    Say "crewdash teardown: nothing to remove for project $($script:ComposeProject) (data home $($script:DH))"
    Write-Left
    Write-PlanText 'plan: end'
    exit 0
}
Invoke-Decide
Show-Inventory
Confirm-Teardown
Invoke-PurgeStep
Invoke-SweepStep
Remove-DataHomeStep
Remove-ImagesStep
Remove-PluginStep
Test-Removed
Write-Left
Write-PlanText 'plan: end'
if ($script:Failures.Count -gt 0) {
    Say 'crewdash teardown: incomplete; still to fix:'
    foreach ($line in $script:Failures) { Say $line }
    exit $E_FAIL
}
if (-not $script:DryRunOn) { Say 'crew-dash is removed.' }
exit 0

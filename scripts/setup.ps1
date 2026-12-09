# crewdash: the crew-dash setup script for Windows (PowerShell 5.1 and 7; also
# PowerShell 7 on macOS and Linux). scripts/setup.sh is its POSIX sh twin: the
# same commands, options, steps, order, and -DryRun plan. ASCII only, so
# Windows PowerShell reads it without a byte-order mark.
#
# The only prerequisite is Docker Desktop with the WSL 2 based engine running
# Linux containers (WSL 2.1.5 or later). This script runs docker commands and
# simple file operations only; every step that needs logic runs in the
# one-shot admin container (crewdash-svc admin <task>). install copies this
# script to $CREWDASH_HOME\bin\crewdash.ps1 with a crewdash.cmd shim, so the
# checkout is not needed afterwards; it never edits PATH or profiles.
#
#   powershell -ExecutionPolicy Bypass -File scripts\setup.ps1 [command] [options]
#
# Commands: install (default), upgrade, uninstall [-Purge [-Yes]], up, down,
#   status [-Json], logs [service], doctor [-Json], backfill, backup,
#   restore [backup], audit verify, claude [-Run <id>] [-Workflow <slug>]
#   [-- <claude args>], notify, run open <slug> [<id>] [-Status running],
#   run close <slug> <id> [-Status <status>], runlog event -RunDir <dir>
#   -Step <step> -Event <event> -Message <text> [-Level <level>]
#   [-Detail '<json object>'].
# Options: -DataHome <dir>, -Workspace <dir>[,<dir>...], -Transcripts <dir>,
#   -Ports ui=<n>,api=<n>,otlp_grpc=<n>,otlp_http=<n>, -Image <ref>, -Offline,
#   -DryRun, -Project <name>.
#
# claude gives the session a tag (CREW_SESSION_TAG, 16 lowercase hex
# characters from the system's random number generator; also
# crew.session.tag in the OTel resource); with -Workflow it also opens that
# workflow's run in the current folder, or joins its open run (-Run names
# one), as run open does. run open and run close are host-only commands (no
# docker): run from a project folder, they append run_start and run_end to
# runs\<slug>\<id>\events.jsonl, and, inside a crewdash claude session, write
# the claim <data home>\spool\claims\<tag>.json that attributes the session
# to the run. runlog event appends any one ledger line; its -Detail is
# appended as given and not validated as JSON. A project folder under no
# workspace root of <data home>\crewdash.yaml gets its ledgers mirrored to
# <data home>\spool\runs\<folder name>\runs\..., which ingest reads with the
# other spools.
#
# The data home is -DataHome, else an installed copy's own (bin\..), else
# CREWDASH_HOME, else ~\.crewdash. -Project (else the data home's rendered
# value, else CREWDASH_PROJECT, else crewdash) names the Compose project, its
# image tags
# (<project>:local, <project>:rollback), and its volumes, so a drill can run
# next to the live stack with its own -DataHome and -Ports. Only a project
# other than crewdash may move the intake port (-Ports intake=<n>), and
# Claude Code's hooks, which post to 8503, will not reach it.
# CREWDASH_MIN_MEMORY_BYTES overrides the memory floor (default 4 GiB).
#
# -DryRun prints the plan on stdout, one docker command per line, with host
# paths as placeholders (<DATA_HOME>, <REPO>, <WORKSPACE_n>, <TRANSCRIPTS>,
# <PROJECT_DIR>, <RUN_DIR>, <MIRROR_DIR>), the services' IDs as <UID>:<GID>,
# and host facts as <HOST_CURL>, <STAMP>, <session-tag>, and <ts>. Read-only
# preflight probes still run; nothing is created, pulled, built, or started.
#
# Exit codes (contracts/cli.yaml): 0 success; 1 unexpected failure; 2 usage
# error; 3 preflight failed, or a run command refused (folder outside the
# workspace roots, run already open or closed); 4 Docker unreachable or
# Compose v2 missing; 5 services not healthy; 6 migration failed (an upgrade
# has rolled back); 7 rollback failed; 8 not installed; 9 aborted; 10 audit
# verification failed; 11 doctor found problems.
#
# Test hook: CREWDASH_SETUP_PLATFORM forces the
# platform (windows | macos | linux | wsl).

[CmdletBinding(PositionalBinding = $false)]
param(
    [Parameter(Position = 0)]
    [string] $Command = 'install',
    [Parameter(Position = 1, ValueFromRemainingArguments = $true)]
    [string[]] $Rest = @(),
    [string] $DataHome = '',
    [string[]] $Workspace = @(),
    [string] $Transcripts = '',
    [string] $Ports = '',
    [string] $Image = '',
    [switch] $Offline,
    [switch] $DryRun,
    [switch] $Purge,
    [switch] $Yes,
    [switch] $Json,
    [string] $Run = '',
    [string] $Workflow = '',
    [string] $Project = '',
    [string] $Status = '',
    [string] $RunDir = '',
    [string] $Step = '',
    [string] $Event = '',
    [string] $Message = '',
    [string] $Level = '',
    [string] $Detail = ''
)

Set-StrictMode -Version 2.0
$ErrorActionPreference = 'Stop'

$DefaultProject = 'crewdash'
# The intake port the hook plugin's URL names; fixed for the default project.
$IntakePort = '8503'
$LongRunning = @('collector', 'intake', 'clickhouse', 'ingest', 'sealer', 'detect', 'api', 'ui')
# Design defaults (unverified):
# the memory floor Docker must report (CREWDASH_MIN_MEMORY_BYTES overrides
# it), and the oldest Compose v2 trusted to support "up --wait", long-syntax
# binds with create_host_path, and profiles.
$DefaultMinMemoryBytes = '4294967296'
$ComposeMinVersion = '2.24.0'
# Set by Set-Project: ComposeProject, LocalImage, RollbackImage, Volumes,
# MinMemoryBytes.
$script:ComposeProject = $DefaultProject
# The fixed non-root ID the services run as on Windows (docker/Dockerfile).
$WindowsId = '10001'

$E_FAIL = 1
$E_USAGE = 2
$E_PREFLIGHT = 3
$E_DOCKER = 4
$E_HEALTH = 5
$E_MIGRATE = 6
$E_ROLLBACK = 7
$E_NOT_INSTALLED = 8
$E_ABORTED = 9
# run and runlog refusals share the preflight code (contracts/cli.yaml).
$E_REFUSED = 3

# The ledger events contracts/event.schema.json accepts, the levels, and the
# run statuses; a runlog event outside them is a usage error.
$LedgerEvents = @('run_start', 'run_end', 'step_start', 'step_end', 'batch_start', 'batch_complete',
    'gate_requested', 'gate_resolved', 'artifact_written', 'item_complete', 'check_result', 'retry',
    'error', 'budget', 'handoff', 'note')
$LedgerLevels = @('debug', 'info', 'warn', 'error')
$RunStatuses = @('complete', 'failed', 'blocked', 'abandoned')

$script:DryRunOn = [bool] $DryRun
# Captured at script scope: the path of this file, wherever it was started.
$script:ScriptPath = $PSCommandPath
$script:Placeholders = @()
$script:ProbeOut = ''
$script:SvcUid = ''
$script:SvcGid = ''
# run <sub> <slug> [<id>] and the declared-run state; runlog's level.
$script:RunSub = ''
$script:RunSlug = ''
$script:RunId = ''
$script:Tag = ''
$script:ProjectDir = ''
$script:RunProject = ''
$script:MirrorDir = ''
$script:RunlogLevel = ''

# --------------------------------------------------------------- messages

function Say([string] $Text) {
    [Console]::Error.WriteLine($Text)
}

function Stop-Crewdash([int] $Code, [string] $Text) {
    Say "crewdash: $Text"
    exit $Code
}

function Step([string] $Text) {
    if (-not $script:DryRunOn) { Say "==> $Text" }
}

function Show-Usage {
    $lines = @(
        'usage: crewdash.ps1 [command] [options]',
        '',
        'commands:',
        '  install            take a clean data home to a healthy stack (default)',
        '  upgrade            back up, rebuild or pull, migrate, restart; roll back on failure',
        '  uninstall [-Purge [-Yes]]',
        '                     stop and remove the services; -Purge also deletes data',
        '                     after a backup and a typed "yes" (-Yes skips the prompt)',
        '  up | down          start or stop the services',
        '  status [-Json]     service health',
        '  logs [service]     service logs',
        '  doctor [-Json]     diagnose the installation',
        '  backfill           re-ingest every configured source',
        '  backup             write a store backup into the data home',
        '  restore [backup]   restore a backup (the newest by default)',
        '  audit verify       verify the audit archive offline',
        '  claude [-Run <id>] [-Workflow <slug>] [-- <claude args>]',
        '                     start Claude Code with telemetry, the hook plugin, and a',
        '                     session tag (CREW_SESSION_TAG); with -Workflow, open the',
        "                     workflow's run in the current folder or join its open run",
        '  notify             desktop notifications for pushed alerts',
        '  run open <slug> [<id>] [-Status running]',
        '                     declare a run from the project folder: create',
        '                     runs\<slug>\<id>\ and append run_start to its ledger',
        '                     (mirrored to the data home when the folder is under no',
        '                     workspace root)',
        '  run close <slug> <id> [-Status complete|failed|blocked|abandoned]',
        '                     append run_end to a declared run''s ledger',
        '  runlog event -RunDir <dir> -Step <step> -Event <event> -Message <text>',
        '               [-Level debug|info|warn|error] [-Detail ''<json object>'']',
        '                     append one line to <dir>\events.jsonl (the detail is',
        '                     appended as given, not validated as JSON)',
        '',
        'options:',
        '  -DataHome <dir>      data home (default: ~\.crewdash)',
        '  -Workspace <dir>,... workspace roots to mount read-only',
        '  -Transcripts <dir>   Claude Code transcripts (default: ~\.claude\projects)',
        '  -Ports ui=<n>,api=<n>,otlp_grpc=<n>,otlp_http=<n>',
        '                       host ports (the intake port stays 8503)',
        '  -Image <ref>         pull this app image instead of building one',
        '  -Offline             build from .wheels\ and skip pulls',
        '  -DryRun              print the plan; change nothing',
        '  -Project <name>      Compose project (default crewdash; a drill uses its own,',
        '                       which may also move the intake with -Ports intake=<n>)'
    )
    foreach ($line in $lines) { [Console]::Out.WriteLine($line) }
}

function Stop-Usage([string] $Text) {
    Say "crewdash: $Text"
    Say "run 'crewdash.ps1 help' for usage"
    exit $E_USAGE
}

# Show-RunUsage / Show-RunlogUsage: the sub-command's usage on stderr; always
# a usage error (exit 2), also for help, because the sub-command did not run.
function Show-RunUsage {
    Say 'usage: crewdash run open <slug> [<id>] [-Status running]'
    Say '       crewdash run close <slug> <id> [-Status complete|failed|blocked|abandoned]'
    Say 'Run from the project folder (the one holding runs\); under a workspace root'
    Say 'of <data home>\crewdash.yaml ingest reads the ledger in place, elsewhere a'
    Say 'copy is kept in <data home>\spool\runs. <slug> and <id> hold letters, digits, and'
    Say '. _ : / - only; <id> defaults to <UTC date>-N.'
    exit $E_USAGE
}

function Show-RunlogUsage {
    Say 'usage: crewdash runlog event -RunDir <dir> -Step <step> -Event <event>'
    Say '           -Message <text> [-Level debug|info|warn|error] [-Detail ''<json object>'']'
    Say "<step> is run or step-NN; <event> is one of: $($LedgerEvents -join ' ')."
    Say '-Detail is appended as given (it must start with { and end with }); it is'
    Say 'not validated as JSON.'
    exit $E_USAGE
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
    $prev = ''
    $ids = "$($script:SvcUid):$($script:SvcGid)"
    foreach ($part in $Parts) {
        if ($part -ceq $ids) { $text = '<UID>:<GID>' }
        elseif ($prev -ceq '--uid') { $text = '<UID>' }
        elseif ($prev -ceq '--gid') { $text = '<GID>' }
        elseif ($prev -ceq '--host-curl') { $text = '<HOST_CURL>' }
        else {
            $text = Convert-Placeholders $part
            if ($text -eq '' -or $text.Contains(' ')) { $text = "'" + $text + "'" }
        }
        $shown.Add($text)
        $prev = $part
    }
    Write-Plan ($shown -join ' ')
}

function Write-PlanText([string] $Text) {
    if ($script:DryRunOn) { Write-Plan (Convert-Placeholders $Text) }
}

# Invoke-DockerProbe: a read-only docker call, also run in a dry run; stdout
# lands in $script:ProbeOut; returns the exit code.
function Invoke-DockerProbe([string[]] $DockerArgs) {
    if ($script:DryRunOn) { Write-PlanCommand (@('docker') + $DockerArgs) }
    $script:ProbeOut = ''
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        # No stdin for docker (an empty pipeline closes it): "docker compose
        # run" would otherwise consume input meant for this script (the
        # -Purge confirmation).
        $output = @() | & docker @DockerArgs 2>$null
        $code = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $previous
    }
    if ($null -ne $output) {
        $script:ProbeOut = ((@($output) | ForEach-Object { [string] $_ }) -join "`n").TrimEnd()
    }
    return [int] $code
}

# Invoke-DockerDo: a docker call that changes something; printed only in a dry
# run. Its output passes through to stdout; returns the exit code.
function Invoke-DockerDo([string[]] $DockerArgs) {
    if ($script:DryRunOn) {
        Write-PlanCommand (@('docker') + $DockerArgs)
        return 0
    }
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        @() | & docker @DockerArgs | ForEach-Object { [Console]::Out.WriteLine([string] $_) }
        $code = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $previous
    }
    return [int] $code
}

# ------------------------------------------------------------ arguments

function Test-PathText([string] $Option, [string] $Value) {
    if ($Value.Contains("`n") -or $Value.Contains("`t") -or $Value.Contains(',')) {
        Stop-Usage "${Option}: paths with a newline, tab, or comma are not supported"
    }
}

$Known = @('install', 'upgrade', 'uninstall', 'up', 'down', 'status', 'logs', 'doctor',
    'backfill', 'backup', 'restore', 'audit', 'claude', 'notify', 'run', 'runlog', 'help')
$HelpWords = @('help', '-h', '--help')
$Extra = ''
$ClaudeArgs = @()

function Test-Attribute([string] $Option, [string] $Value) {
    if ($Value -notmatch '^[A-Za-z0-9._:/-]+$') {
        Stop-Usage "$Option may hold letters, digits, and . _ : / - only"
    }
}

# Test-Name: a slug or run id: the launcher's attribute characters, and no .
# or .. path part (it names a folder under runs\).
function Test-Name([string] $Option, [string] $Value) {
    Test-Attribute $Option $Value
    foreach ($part in $Value.Split('/')) {
        if ($part -eq '.' -or $part -eq '..') { Stop-Usage "$Option may not hold a . or .. path part" }
    }
}

# Test-Text: one line of text for a ledger field.
function Test-Text([string] $Option, [string] $Value) {
    if ($Value.Contains("`n") -or $Value.Contains("`t") -or $Value.Contains("`r")) {
        Stop-Usage "${Option}: text with a newline, tab, or carriage return is not supported"
    }
}

# Test-RunArguments: run's sub-command, names, and -Status, before any path
# is resolved (a usage error prints no plan).
function Test-RunArguments([string[]] $Words) {
    if ($Words.Count -eq 0 -or $HelpWords -contains $Words[0]) { Show-RunUsage }
    if (@('open', 'close') -notcontains $Words[0]) {
        Stop-Usage "unknown command: run $($Words[0]) (use run open or run close)"
    }
    if ($Words.Count -gt 3) { Stop-Usage "unexpected argument: $($Words[3])" }
    $script:RunSub = $Words[0]
    if ($Words.Count -lt 2) { Stop-Usage "run $($script:RunSub) needs <slug>" }
    $script:RunSlug = $Words[1]
    Test-Name '<slug>' $script:RunSlug
    if ($Words.Count -eq 3) {
        $script:RunId = $Words[2]
        Test-Name '<id>' $script:RunId
    }
    if ($script:RunSub -eq 'open') {
        if ($Status -ne '' -and $Status -ne 'running') { Stop-Usage '-Status: run open takes running only' }
    } else {
        if ($script:RunId -eq '') { Stop-Usage 'run close needs <slug> <id>' }
        if ($Status -ne '' -and $RunStatuses -cnotcontains $Status) {
            Stop-Usage "-Status: run close takes one of: $($RunStatuses -join ' ')"
        }
    }
}

# Test-RunlogArguments: runlog event's options against the ledger contract
# (contracts/event.schema.json), before any path is resolved.
function Test-RunlogArguments([string[]] $Words) {
    if ($Words.Count -eq 0 -or $HelpWords -contains $Words[0]) { Show-RunlogUsage }
    if ($Words[0] -ne 'event') { Stop-Usage "unknown command: runlog $($Words[0]) (use runlog event)" }
    if ($Words.Count -gt 1) { Stop-Usage "unexpected argument: $($Words[1])" }
    if ($RunDir -eq '') { Stop-Usage 'runlog event needs -RunDir' }
    if ($Step -eq '') { Stop-Usage 'runlog event needs -Step' }
    if ($Event -eq '') { Stop-Usage 'runlog event needs -Event' }
    if ($Message -eq '') { Stop-Usage 'runlog event needs -Message' }
    Test-PathText '-RunDir' $RunDir
    if ($Step -cnotmatch '^(run|step-[0-9][0-9]+)$') { Stop-Usage '-Step must be run or step-NN (two or more digits)' }
    if ($LedgerEvents -cnotcontains $Event) { Stop-Usage "-Event must be one of: $($LedgerEvents -join ' ')" }
    $script:RunlogLevel = $Level
    if ($script:RunlogLevel -eq '') { $script:RunlogLevel = 'info' }
    if ($LedgerLevels -cnotcontains $script:RunlogLevel) { Stop-Usage "-Level must be one of: $($LedgerLevels -join ' ')" }
    Test-Text '-Message' $Message
    if ($Detail -ne '') {
        Test-Text '-Detail' $Detail
        if (-not ($Detail.StartsWith('{') -and $Detail.EndsWith('}'))) {
            Stop-Usage '-Detail must be a JSON object: it starts with { and ends with }'
        }
    }
}

function Resolve-Arguments {
    if ($Known -notcontains $Command) { Stop-Usage "unknown command: $Command" }
    if ($Command -eq 'help') {
        Show-Usage
        exit 0
    }
    $rest = @($Rest | Where-Object { $null -ne $_ })
    switch ($Command) {
        'audit' {
            if ($rest.Count -ne 1 -or $rest[0] -ne 'verify') { Stop-Usage 'use: crewdash audit verify' }
            $script:Extra = 'verify'
        }
        { $_ -eq 'logs' -or $_ -eq 'restore' } {
            if ($rest.Count -gt 1) { Stop-Usage "unexpected argument: $($rest[1])" }
            if ($rest.Count -eq 1) { $script:Extra = $rest[0] }
        }
        'claude' { $script:ClaudeArgs = $rest }
        'run' { }
        'runlog' { }
        default {
            if ($rest.Count -gt 0) { Stop-Usage "unexpected argument: $($rest[0])" }
        }
    }
    if ($Purge -and $Command -ne 'uninstall') { Stop-Usage '-Purge is an uninstall option' }
    if ($Yes -and -not $Purge) { Stop-Usage '-Yes confirms uninstall -Purge and goes with it' }
    if ($Json -and $Command -ne 'status' -and $Command -ne 'doctor') {
        Stop-Usage '-Json is a status and doctor option'
    }
    if (($Run -ne '' -or $Workflow -ne '') -and $Command -ne 'claude') {
        Stop-Usage '-Run and -Workflow are claude options'
    }
    if ($Status -ne '' -and $Command -ne 'run') { Stop-Usage '-Status is a run option' }
    if (($RunDir -ne '' -or $Step -ne '' -or $Event -ne '' -or $Message -ne '' -or $Level -ne '' -or $Detail -ne '') -and
        $Command -ne 'runlog') {
        Stop-Usage '-RunDir, -Step, -Event, -Message, -Level, and -Detail are runlog options'
    }
    if ($Command -eq 'run') { Test-RunArguments $rest }
    if ($Command -eq 'runlog') { Test-RunlogArguments $rest }
    foreach ($item in $Workspace) { Test-PathText '-Workspace' $item }
}

# ------------------------------------------------------------ platform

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

function Initialize-Platform {
    $script:Platform = Get-Platform
    if ($script:Platform -eq 'windows') {
        $script:SvcUid = $WindowsId
        $script:SvcGid = $WindowsId
    } else {
        $script:SvcUid = ([string] (& id -u)).Trim()
        $script:SvcGid = ([string] (& id -g)).Trim()
    }
    $script:SELinux = $false
    if ($script:Platform -eq 'linux') {
        if (Get-Command getenforce -ErrorAction SilentlyContinue) {
            $mode = ''
            try { $mode = ([string] (& getenforce 2>$null)).Trim() } catch { $mode = '' }
            if ($mode -eq 'Enforcing') { $script:SELinux = $true }
        } elseif (Test-Path '/sys/fs/selinux/enforce') {
            if ((Get-Content -Raw '/sys/fs/selinux/enforce').Trim() -eq '1') { $script:SELinux = $true }
        }
    }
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

function Join-Parts([string] $Base, [string[]] $Parts) {
    $out = $Base
    foreach ($part in $Parts) { $out = Join-Path $out $part }
    return $out
}

function Resolve-Paths {
    $scriptDir = Split-Path -Parent $script:ScriptPath
    $script:ScriptFile = $script:ScriptPath
    $script:Repo = ''
    if (Test-Path ([System.IO.Path]::Combine($scriptDir, '..', 'docker', 'Dockerfile'))) {
        $script:Repo = Get-AbsolutePath ([System.IO.Path]::Combine($scriptDir, '..'))
    }
    # Data home: -DataHome, then an installed copy's own data home (bin\..
    # holding compose\compose.yaml), then CREWDASH_HOME, then the default. A
    # drill's installed copy must never fall through to the live data home.
    if ($DataHome -ne '') {
        $dh = $DataHome
    } elseif ((Split-Path -Leaf $scriptDir) -eq 'bin' -and
        (Test-Path ([System.IO.Path]::Combine($scriptDir, '..', 'compose', 'compose.yaml')))) {
        $dh = [System.IO.Path]::Combine($scriptDir, '..')
    } elseif (-not [string]::IsNullOrEmpty($env:CREWDASH_HOME)) {
        $dh = $env:CREWDASH_HOME
    } else {
        $dh = Join-Path $HOME '.crewdash'
    }
    Test-PathText '-DataHome' $dh
    $script:DH = Get-AbsolutePath $dh
    $homeFull = Get-AbsolutePath $HOME
    if ($script:DH -eq [System.IO.Path]::GetPathRoot($script:DH) -or $script:DH -eq $homeFull) {
        Stop-Crewdash $E_USAGE "refusing data home $($script:DH)"
    }
    $script:TranscriptsDir = ''
    $defaultTranscripts = Join-Parts $HOME @('.claude', 'projects')
    if ($Transcripts -ne '') {
        Test-PathText '-Transcripts' $Transcripts
        $script:TranscriptsDir = Get-AbsolutePath $Transcripts
    } elseif (-not (Test-Path (Join-Path $script:DH 'crewdash.yaml')) -and
        (Test-Path -PathType Container $defaultTranscripts)) {
        # First install: the Claude Code default, when it exists.
        $script:TranscriptsDir = Get-AbsolutePath $defaultTranscripts
    }
    $script:Workspaces = @()
    $n = 0
    foreach ($item in $Workspace) {
        if ($item -eq '') { continue }
        $n += 1
        $full = Get-AbsolutePath $item
        $script:Workspaces += $full
        Add-Placeholder $full "<WORKSPACE_$n>"
    }
    Add-Placeholder $script:DH '<DATA_HOME>'
    Add-Placeholder $script:Repo '<REPO>'
    Add-Placeholder $script:TranscriptsDir '<TRANSCRIPTS>'
    Add-Placeholder $script:ScriptFile '<SCRIPT>'
}

function Get-EnvValue([string] $Name, [string] $Default) {
    $file = Join-Parts $script:DH @('compose', '.env')
    $value = ''
    if (Test-Path $file) {
        foreach ($line in Get-Content $file) {
            if ($line.StartsWith("$Name=")) { $value = $line.Substring($Name.Length + 1) }
        }
    }
    if ($value -eq '') { return $Default }
    return $value
}

# Set-Project: the Compose project (-Project, then the chosen data home's
# rendered CREWDASH_PROJECT, then the CREWDASH_PROJECT variable, then
# crewdash) and what is named after it; the memory floor.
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
    $script:LocalImage = "${name}:local"
    $script:RollbackImage = "${name}:rollback"
    # The named volumes docker/compose.yaml declares for the project; down
    # --volumes removes them.
    $script:Volumes = "${name}_clickhouse, ${name}_clickhouse_logs, ${name}_otelcol"
    $floor = [string] $env:CREWDASH_MIN_MEMORY_BYTES
    if ($floor -eq '') { $floor = $DefaultMinMemoryBytes }
    if ($floor -notmatch '^[0-9]+$') { Stop-Usage 'CREWDASH_MIN_MEMORY_BYTES must be a number of bytes' }
    $script:MinMemoryBytes = [long] $floor
}

function Set-Ports {
    $script:PortUi = Get-EnvValue 'CREWDASH_PORT_UI' '8501'
    $script:PortApi = Get-EnvValue 'CREWDASH_PORT_API' '8502'
    $script:PortOtlpGrpc = Get-EnvValue 'CREWDASH_PORT_OTLP_GRPC' '4317'
    $script:PortOtlpHttp = Get-EnvValue 'CREWDASH_PORT_OTLP_HTTP' '4318'
    $script:PortIntake = $IntakePort
    if ($script:ComposeProject -ne $DefaultProject) {
        $script:PortIntake = Get-EnvValue 'CREWDASH_PORT_INTAKE' $IntakePort
    }
    if ($Ports -eq '') { return }
    foreach ($item in $Ports.Split(',')) {
        if ($item -eq '') { continue }
        $at = $item.IndexOf('=')
        if ($at -lt 0) { Stop-Usage "--ports: expected name=<port>, got $item" }
        $key = $item.Substring(0, $at)
        $val = $item.Substring($at + 1)
        if ($val -notmatch '^[0-9]+$') { Stop-Usage "--ports: $key needs a number" }
        if ([long] $val -lt 1 -or [long] $val -gt 65535) { Stop-Usage "--ports: $key must be within 1-65535" }
        switch ($key) {
            'ui' { $script:PortUi = $val }
            'api' { $script:PortApi = $val }
            'otlp_grpc' { $script:PortOtlpGrpc = $val }
            'otlp_http' { $script:PortOtlpHttp = $val }
            'intake' {
                if ($val -ne $IntakePort -and $script:ComposeProject -eq $DefaultProject) {
                    Stop-Usage "--ports: the intake port is fixed at $IntakePort for the $DefaultProject project (the hook URL takes no variables); only a -Project drill may move it"
                }
                $script:PortIntake = $val
            }
            default { Stop-Usage "--ports: unknown name $key (ui, api, otlp_grpc, otlp_http)" }
        }
    }
}

function Test-Installed {
    return ((Test-Path (Join-Parts $script:DH @('compose', 'compose.yaml'))) -and
        (Test-Path (Join-Parts $script:DH @('compose', '.env'))))
}

function Assert-Installed {
    if (-not (Test-Installed)) {
        Stop-Crewdash $E_NOT_INSTALLED "crew-dash is not installed in $($script:DH) (run install, or pass -DataHome)"
    }
}

# ---------------------------------------------------------- docker bits

function Get-LockRef([string] $Key) {
    $file = ''
    if ($script:Repo -ne '' -and (Test-Path (Join-Parts $script:Repo @('docker', 'images.lock')))) {
        $file = Join-Parts $script:Repo @('docker', 'images.lock')
    } elseif (Test-Path (Join-Parts $script:DH @('compose', 'images.lock'))) {
        $file = Join-Parts $script:DH @('compose', 'images.lock')
    } else {
        Stop-Crewdash $E_FAIL 'docker/images.lock not found (run from the checkout)'
    }
    $section = ''
    $inside = $false
    $imageName = ''
    $tag = ''
    $digest = ''
    foreach ($line in Get-Content $file) {
        if ($line -match '^[^ #]') {
            $section = ($line.Trim() -split '\s+')[0]
            $inside = $false
            continue
        }
        if ($section -eq 'stack:' -and $line -match ('^  ' + [regex]::Escape($Key) + ':')) {
            $inside = $true
            continue
        }
        if ($section -eq 'stack:' -and $line -match '^  [^ ]') { $inside = $false }
        if ($inside) {
            $fields = @($line.Trim() -split '\s+')
            if ($fields.Count -ge 2) {
                if ($fields[0] -eq 'image:') { $imageName = $fields[1] }
                if ($fields[0] -eq 'tag:') { $tag = $fields[1] }
                if ($fields[0] -eq 'digest:') { $digest = $fields[1] }
            }
        }
    }
    $tag = $tag.Replace('"', '')
    if ($imageName -eq '' -or $tag -eq '' -or $digest -eq '') {
        Stop-Crewdash $E_FAIL "images.lock has no stack entry for $Key"
    }
    return "${imageName}:${tag}@${digest}"
}

# Get-PublishedPorts: the host ports in "docker ps --format {{.Ports}}" output,
# in order. Entries are separated by commas or newlines; only published entries
# (with "->") count; the host side is the part after the last ":" before "->",
# so IPv6 forms such as [::1]:8501->8501/tcp work; Docker writes consecutive
# ports as a range (127.0.0.1:4317-4318->4317-4318/tcp), which is expanded
# port by port.
function Get-PublishedPorts([string] $Text) {
    $ports = New-Object System.Collections.Generic.List[string]
    foreach ($item in ($Text -split '[,\r\n]')) {
        $arrow = $item.IndexOf('->')
        if ($arrow -lt 0) { continue }
        $spec = $item.Substring(0, $arrow)
        $spec = $spec.Substring($spec.LastIndexOf(':') + 1)
        $dash = $spec.IndexOf('-')
        $first = $spec
        $last = $spec
        if ($dash -ge 0) {
            $first = $spec.Substring(0, $dash)
            $last = $spec.Substring($dash + 1)
        }
        if ($first -notmatch '^[0-9]+$' -or $last -notmatch '^[0-9]+$') { continue }
        if ([long] $last -lt [long] $first -or [long] $last -gt 65535) { continue }
        for ($port = [long] $first; $port -le [long] $last; $port++) { $ports.Add([string] $port) }
    }
    return $ports.ToArray()
}

# Get-DigestRef: a ref that carries a digest, with the tag of its last path
# segment dropped (name:tag@sha256:... -> name@sha256:...); a registry
# host:port prefix is kept; a ref without a digest is returned unchanged.
# Docker Desktop's image store misses an image kept under its digest only (a
# pull by digest, a docker load) when asked for name:tag@digest, and finds it
# as name@digest, so every local lookup and docker run uses this form; pulls
# and messages keep the readable tag.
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

function Get-ComposeArgs([string[]] $ComposeArgs) {
    $compose = Join-Path $script:DH 'compose'
    $list = @('compose', '--project-name', $script:ComposeProject, '--project-directory', $compose,
        '--file', (Join-Path $compose 'compose.yaml'),
        '--file', (Join-Path $compose 'compose.workspaces.yaml'))
    if ($script:SELinux) { $list += @('--file', (Join-Path $compose 'compose.selinux.yaml')) }
    $list += @('--env-file', (Join-Path $compose '.env'))
    return @($list + $ComposeArgs)
}

function Invoke-ComposeDo([string[]] $ComposeArgs) {
    return (Invoke-DockerDo (Get-ComposeArgs $ComposeArgs))
}

# Invoke-AdminRun: the admin container before Compose files exist (install,
# upgrade): only the data home mounted, no network.
function Invoke-AdminRun([string] $AppImage, [string[]] $TaskArgs) {
    $list = @('run', '--rm', '--pull', 'never', '--read-only', '--cap-drop', 'ALL',
        '--security-opt', 'no-new-privileges:true', '--tmpfs', '/tmp', '--network', 'none',
        '--user', "$($script:SvcUid):$($script:SvcGid)", '--env', 'CREWDASH_HOME=/data',
        '--mount', "type=bind,source=$($script:DH),target=/data")
    if ($script:SELinux) { $list += @('--security-opt', 'label=disable') }
    $list += @($AppImage)
    $list += $TaskArgs
    return (Invoke-DockerDo $list)
}

function Write-DockerMessage {
    switch ($script:Platform) {
        'linux' {
            Say 'Docker Engine is not reachable by this user. Start it with'
            Say '  sudo systemctl start docker'
            Say 'and start it on boot with'
            Say '  sudo systemctl enable docker.service containerd.service'
            Say 'To use docker without sudo, join the docker group:'
            Say '  sudo groupadd docker; sudo usermod -aG docker $USER; newgrp docker'
            Say 'Note: the docker group grants root-level privileges to the user.'
        }
        'wsl' {
            Say 'Docker is not reachable in this WSL distribution. In Docker Desktop,'
            Say 'use the WSL 2 based engine and turn on Settings > Resources > WSL'
            Say 'integration for this distribution (remove any Docker Engine'
            Say 'installed inside WSL first).'
        }
        'windows' {
            Say 'Docker Desktop is not running. Start it and wait until it reports that'
            Say 'the engine is running. It needs the WSL 2 based engine (Settings >'
            Say 'General > Use the WSL 2 based engine) and WSL 2.1.5 or later'
            Say '(run: wsl --update).'
        }
        default {
            Say 'Docker Desktop is not running. Start it and wait until it reports'
            Say 'that the engine is running, then try again.'
        }
    }
}

function Test-VersionAtLeast([string] $Have, [string] $Want) {
    $h = @($Have.TrimStart('v').Split('.'))
    $w = @($Want.Split('.'))
    for ($i = 0; $i -lt 3; $i++) {
        $hv = 0
        $wv = 0
        if ($i -lt $h.Count -and $h[$i] -match '^([0-9]+)') { $hv = [int] $Matches[1] }
        if ($i -lt $w.Count -and $w[$i] -match '^([0-9]+)') { $wv = [int] $Matches[1] }
        if ($hv -gt $wv) { return $true }
        if ($hv -lt $wv) { return $false }
    }
    return $true
}

function Assert-DockerCommand {
    if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
        if ($script:Platform -eq 'linux') {
            Say 'Install Docker Engine with the Compose plugin for your distribution.'
        } else {
            Say 'Install Docker Desktop and start it.'
        }
        Stop-Crewdash $E_DOCKER 'the docker command was not found'
    }
}

function Assert-Docker {
    Assert-DockerCommand
    $code = Invoke-DockerProbe @('info', '--format', '{{.OSType}}|{{.Architecture}}|{{.MemTotal}}|{{.SecurityOptions}}')
    if ($code -ne 0) {
        Write-DockerMessage
        Stop-Crewdash $E_DOCKER 'Docker is not reachable'
    }
    $script:DockerInfo = $script:ProbeOut
}

function Assert-Compose {
    $code = Invoke-DockerProbe @('compose', 'version', '--short')
    if ($code -ne 0) {
        if ($script:Platform -eq 'linux') {
            Say 'Install the Docker Compose plugin (package docker-compose-plugin).'
        } else {
            Say 'Update Docker Desktop: it ships Compose v2.'
        }
        Stop-Crewdash $E_DOCKER 'Docker Compose v2 is missing'
    }
    if (-not (Test-VersionAtLeast $script:ProbeOut $ComposeMinVersion)) {
        Stop-Crewdash $E_DOCKER "Docker Compose $($script:ProbeOut) is older than $ComposeMinVersion; update Docker (Desktop) or the Compose plugin"
    }
}

# ------------------------------------------------------------- preflight

function Write-MountMessage([string] $Path) {
    switch ($script:Platform) {
        'macos' { Say 'Share the folder with Docker Desktop: Settings > Resources > File sharing.' }
        'wsl' { Say 'Keep the folder inside this WSL distribution or on a drive Docker Desktop shares.' }
        'windows' { Say 'Keep the folder on a local drive Docker Desktop can share (Settings > Resources > File sharing).' }
        default { Say "Make $Path readable by UID $($script:SvcUid) (the services run as you)." }
    }
}

function Invoke-Preflight {
    Step 'preflight'
    if ($script:PortIntake -ne $IntakePort) {
        $note = "note: project $($script:ComposeProject) publishes the intake on $($script:PortIntake); Claude Code hooks post to $IntakePort and will not reach it"
        Write-PlanText $note
        if (-not $script:DryRunOn) { Say $note }
    }
    foreach ($ws in $script:Workspaces) {
        if (-not (Test-Path -PathType Container $ws)) {
            Stop-Crewdash $E_PREFLIGHT "workspace $ws does not exist (Docker would create it as an empty folder); fix the path in -Workspace"
        }
    }
    if ($script:TranscriptsDir -ne '' -and -not (Test-Path -PathType Container $script:TranscriptsDir)) {
        Stop-Crewdash $E_PREFLIGHT "transcripts directory $($script:TranscriptsDir) does not exist; fix -Transcripts"
    }
    Assert-DockerCommand
    $null = Invoke-DockerProbe @('--version')
    if ($script:ProbeOut -match '[Pp]odman') {
        Say 'warning: Podman is untested; Docker Engine or Docker Desktop is supported.'
    }
    Assert-Docker
    $parts = @($script:DockerInfo.Split([char[]] @('|'), 4))
    while ($parts.Count -lt 4) { $parts += '' }
    $os = $parts[0]
    $arch = $parts[1]
    $mem = [long] 0
    if ($parts[2] -match '^[0-9]+$') { $mem = [long] $parts[2] }
    $secopts = $parts[3]
    if ($os -ne 'linux') {
        Stop-Crewdash $E_PREFLIGHT "Docker runs $os containers; switch Docker Desktop to Linux containers (the WSL 2 based engine on Windows)"
    }
    switch ($arch) {
        { $_ -eq 'x86_64' -or $_ -eq 'amd64' } { $script:Arch = 'amd64' }
        { $_ -eq 'aarch64' -or $_ -eq 'arm64' } { $script:Arch = 'arm64' }
        default { Stop-Crewdash $E_PREFLIGHT "unsupported Docker architecture $arch (amd64 or arm64)" }
    }
    if ($mem -lt $script:MinMemoryBytes) {
        if ($script:Platform -eq 'linux') {
            Stop-Crewdash $E_PREFLIGHT "Docker reports $mem bytes of memory; crew-dash needs at least $($script:MinMemoryBytes) bytes free for its containers"
        }
        Stop-Crewdash $E_PREFLIGHT "Docker reports $mem bytes of memory; give Docker Desktop at least $($script:MinMemoryBytes) bytes in Settings > Resources > Memory"
    }
    if ($secopts -match 'rootless') { Say 'warning: rootless Docker is untested.' }
    Assert-Compose
    if ($script:SELinux) {
        Write-PlanText 'note: SELinux enforcing; compose.selinux.yaml is added and host files are never relabeled'
    }
    if ($Offline -and $Image -eq '' -and $script:Repo -ne '' -and
        -not (Test-Path -PathType Container (Join-Parts $script:Repo @('.wheels', $script:Arch)))) {
        Stop-Crewdash $E_PREFLIGHT "--offline needs the pinned wheels in $(Join-Parts $script:Repo @('.wheels', $script:Arch))"
    }
    # ProbeImage (name:tag@digest) is shown and pulled; ProbeRef (name@digest)
    # is what docker looks up locally and runs.
    $script:ProbeImage = Get-LockRef 'python_base'
    $script:ProbeRef = Get-DigestRef $script:ProbeImage
    $probeReady = $true
    if ((Invoke-DockerProbe @('image', 'inspect', '--format', '{{.Id}}', $script:ProbeRef)) -ne 0) {
        if ($Offline) {
            Stop-Crewdash $E_PREFLIGHT "--offline: the base image $($script:ProbeImage) is not present; run install online once or docker load it"
        }
        if ((Invoke-DockerDo @('pull', $script:ProbeImage)) -ne 0) {
            Stop-Crewdash $E_PREFLIGHT "cannot pull $($script:ProbeImage) (check the network or proxy)"
        }
        if ($script:DryRunOn) {
            $probeReady = $false
            Write-PlanText 'note: the probe image is not present; port and mount probes skipped'
        }
    }
    $null = Invoke-DockerProbe @('ps', '--filter', "label=com.docker.compose.project=$($script:ComposeProject)", '--format', '{{.Ports}}')
    # The host ports the running project publishes itself are skipped; every
    # other port is probed, so a changed port that something else holds still
    # stops here with the port message instead of failing at "up".
    $owned = @(Get-PublishedPorts $script:ProbeOut)
    if ($owned.Count -gt 0) {
        Write-PlanText "note: the $($script:ComposeProject) stack is running; the ports it publishes are not probed"
    }
    if ($probeReady) {
        foreach ($port in @($script:PortUi, $script:PortApi, $script:PortOtlpGrpc, $script:PortOtlpHttp, $script:PortIntake)) {
            if ($owned -contains $port) { continue }
            $code = Invoke-DockerProbe @('run', '--rm', '--pull', 'never', '--read-only', '--cap-drop', 'ALL',
                '--security-opt', 'no-new-privileges:true', '-p', "127.0.0.1:${port}:${port}",
                $script:ProbeRef, 'true')
            if ($code -ne 0) {
                Stop-Crewdash $E_PREFLIGHT "port $port on 127.0.0.1 is in use: stop what uses it or pick another with -Ports ui=,api=,otlp_grpc=,otlp_http= (the intake port $IntakePort is fixed for the $DefaultProject project)"
            }
        }
    }
    if ($probeReady) {
        $mounts = @($script:Workspaces)
        if ($script:TranscriptsDir -ne '') { $mounts += $script:TranscriptsDir }
        foreach ($path in $mounts) {
            $list = @('run', '--rm', '--pull', 'never', '--read-only', '--cap-drop', 'ALL',
                '--security-opt', 'no-new-privileges:true')
            if ($script:SELinux) { $list += @('--security-opt', 'label=disable') }
            $list += @('--user', "$($script:SvcUid):$($script:SvcGid)",
                '--mount', "type=bind,source=$path,target=/probe,readonly",
                $script:ProbeRef, 'ls', '/probe')
            if ((Invoke-DockerProbe $list) -ne 0) {
                Write-MountMessage $path
                Stop-Crewdash $E_PREFLIGHT "Docker cannot mount $path read-only for the services"
            }
        }
    }
}

# ---------------------------------------------------------------- steps

function New-DataHome {
    Step 'data home'
    $compose = Join-Path $script:DH 'compose'
    Write-PlanText "file: mkdir $($script:DH) (mode 0700)"
    Write-PlanText "file: mkdir $compose"
    if (-not $script:DryRunOn) {
        $null = New-Item -ItemType Directory -Force -Path $script:DH
        if ($script:Platform -eq 'windows') {
            # An ACL that grants only the installing user (no inherited entries).
            $who = $env:USERNAME
            if (-not [string]::IsNullOrEmpty($env:USERDOMAIN)) { $who = "$($env:USERDOMAIN)\$($env:USERNAME)" }
            & icacls $script:DH /inheritance:r /grant:r "${who}:(OI)(CI)F" | Out-Null
            if ($LASTEXITCODE -ne 0) { Stop-Crewdash $E_FAIL "icacls could not restrict $($script:DH)" }
        } else {
            & chmod 700 $script:DH
        }
        $null = New-Item -ItemType Directory -Force -Path $compose
    }
    if ($script:Repo -ne '') {
        $lock = Join-Parts $script:Repo @('docker', 'images.lock')
        Write-PlanText "file: copy $lock $(Join-Path $compose 'images.lock')"
        if (-not $script:DryRunOn) { Copy-Item -Force $lock (Join-Path $compose 'images.lock') }
    }
}

function Invoke-ImageStep {
    Step 'app image'
    if ($Image -ne '') {
        # Pull by the ref as given; look it up locally (and run it) by digest
        # when it carries one (see Get-DigestRef).
        $imageRef = Get-DigestRef $Image
        if ($Offline) {
            if ((Invoke-DockerProbe @('image', 'inspect', '--format', '{{.Id}}', $imageRef)) -ne 0) {
                Stop-Crewdash $E_PREFLIGHT "--offline: $Image is not present locally"
            }
        } elseif ((Invoke-DockerDo @('pull', $Image)) -ne 0) {
            Stop-Crewdash $E_FAIL "cannot pull $Image"
        }
        $script:AppImage = $imageRef
        if ((Invoke-DockerProbe @('image', 'inspect', '--format', '{{json .RepoDigests}}', $imageRef)) -eq 0) {
            if ($script:ProbeOut -match '^\["([^"]*)"') { $script:AppImage = $Matches[1] }
        }
        return
    }
    $script:AppImage = $LocalImage
    if ($script:Repo -eq '') {
        if ((Invoke-DockerProbe @('image', 'inspect', '--format', '{{.Id}}', $LocalImage)) -eq 0) {
            Write-PlanText "note: no checkout; keeping the existing $LocalImage"
            return
        }
        Stop-Crewdash $E_FAIL "no checkout and no $LocalImage image: run install from the checkout, or pass -Image <ref>"
    }
    $build = @('build', '--file', (Join-Parts $script:Repo @('docker', 'Dockerfile')), '--tag', $LocalImage)
    if ($Offline) { $build += @('--network', 'none') }
    $build += @($script:Repo)
    if ((Invoke-DockerDo $build) -ne 0) {
        Stop-Crewdash $E_FAIL 'the app image build failed (see the build output above)'
    }
}

function Invoke-RenderStep([string] $AppImage) {
    $list = @('admin', 'render', '--host-data-home', $script:DH, '--uid', $script:SvcUid,
        '--gid', $script:SvcGid, '--image', $AppImage)
    foreach ($ws in $script:Workspaces) { $list += @('--workspace', $ws) }
    if ($Transcripts -ne '' -or $script:TranscriptsDir -ne '') {
        $list += @('--transcripts', $script:TranscriptsDir)
    } elseif (-not (Test-Path (Join-Path $script:DH 'crewdash.yaml'))) {
        $list += @('--no-transcripts')
    }
    if ($Ports -ne '') {
        $spec = "ui=$($script:PortUi),api=$($script:PortApi),otlp_grpc=$($script:PortOtlpGrpc),otlp_http=$($script:PortOtlpHttp)"
        if ($script:ComposeProject -ne $DefaultProject) { $spec += ",intake=$($script:PortIntake)" }
        $list += @('--ports', $spec)
    }
    if ($script:ComposeProject -ne $DefaultProject) { $list += @('--project', $script:ComposeProject) }
    return (Invoke-AdminRun $AppImage $list)
}

function Invoke-AdminSteps {
    Step 'admin: checks, render, secrets'
    if ((Invoke-AdminRun $script:AppImage @('admin', 'checks')) -ne 0) {
        Stop-Crewdash $E_PREFLIGHT 'the in-container checks failed (see above)'
    }
    if ((Invoke-RenderStep $script:AppImage) -ne 0) { return $false }
    if ((Invoke-AdminRun $script:AppImage @('admin', 'secrets')) -ne 0) { return $false }
    return $true
}

function Invoke-PullStep {
    if ($Offline) {
        Write-PlanText 'note: --offline; docker compose pull skipped'
        return
    }
    Step 'pull the pinned stack images'
    if ((Invoke-ComposeDo @('pull', 'collector', 'clickhouse')) -ne 0) {
        Stop-Crewdash $E_FAIL 'docker compose pull failed (check the network or proxy)'
    }
}

function Invoke-MigrateStep {
    Step 'migrate'
    if ((Invoke-ComposeDo @('up', '-d', '--wait', 'clickhouse')) -ne 0) { return $false }
    if ((Invoke-ComposeDo @('run', '--rm', 'migrate')) -ne 0) { return $false }
    return $true
}

function Invoke-UpStep {
    Step 'start the stack'
    return ((Invoke-ComposeDo @('up', '-d', '--wait')) -eq 0)
}

function Test-SameFile([string] $Left, [string] $Right) {
    if (-not (Test-Path $Right)) { return $false }
    $a = [System.IO.File]::ReadAllBytes($Left)
    $b = [System.IO.File]::ReadAllBytes($Right)
    if ($a.Length -ne $b.Length) { return $false }
    for ($i = 0; $i -lt $a.Length; $i++) { if ($a[$i] -ne $b[$i]) { return $false } }
    return $true
}

function Install-Command {
    Step 'install the crewdash command'
    $bin = Join-Path $script:DH 'bin'
    Write-PlanText "file: install crewdash command into $bin"
    if ($script:DryRunOn) { return }
    $null = New-Item -ItemType Directory -Force -Path $bin
    $target = Join-Path $bin 'crewdash.ps1'
    if (-not (Test-SameFile $script:ScriptFile $target)) {
        Copy-Item -Force $script:ScriptFile $target
    }
    if ($script:Platform -eq 'windows') {
        $shim = "@echo off`r`npowershell.exe -NoProfile -ExecutionPolicy Bypass -File `"%~dp0crewdash.ps1`" %*`r`nexit /b %ERRORLEVEL%`r`n"
        $shimPath = Join-Path $bin 'crewdash.cmd'
        $current = ''
        if (Test-Path $shimPath) { $current = [System.IO.File]::ReadAllText($shimPath) }
        if ($current -ne $shim) { [System.IO.File]::WriteAllText($shimPath, $shim, (New-Object System.Text.ASCIIEncoding)) }
    }
}

function Write-NextSteps {
    if ($script:DryRunOn) {
        Write-Plan 'plan: end'
        return
    }
    $bin = Join-Path $script:DH 'bin'
    $lines = @(
        'crew-dash is running.',
        "  Dashboard: http://127.0.0.1:$($script:PortUi)/",
        "  API:       http://127.0.0.1:$($script:PortApi)/v1/health",
        '',
        'Put the crewdash command on PATH (this script never edits PATH or profiles):',
        "  `$env:Path = `"$bin;`" + `$env:Path",
        '',
        'Next steps:',
        '  Per-session collection:  crewdash claude -- <claude arguments>',
        '  Every session:           claude plugin marketplace add GSA/crewdash'
    )
    if ($script:Repo -ne '') {
        # The GitHub form works once the repository is published; a clone
        # serves the same marketplace from its own folder.
        $lines += @(
            '                           (or, from this clone before it is published:',
            "                            claude plugin marketplace add $($script:Repo))"
        )
    }
    $lines += @(
        '                           claude plugin install crewdash-hooks@crew-dash',
        "                           and copy the variables in $(Join-Path $script:DH 'claude.env') into",
        '                           the env block of ~\.claude\settings.json',
        '  Health:                  crewdash status; crewdash doctor'
    )
    foreach ($line in $lines) { [Console]::Out.WriteLine($line) }
}

# -------------------------------------------------------------- commands

function Invoke-Install {
    Invoke-Preflight
    New-DataHome
    Invoke-ImageStep
    if (-not (Invoke-AdminSteps)) { Stop-Crewdash $E_FAIL 'the admin step failed (see above)' }
    Invoke-PullStep
    if (-not (Invoke-MigrateStep)) {
        Stop-Crewdash $E_MIGRATE 'the store migration failed; see: crewdash logs migrate'
    }
    if (-not (Invoke-UpStep)) {
        Stop-Crewdash $E_HEALTH 'services were not healthy in time; see: crewdash status, crewdash logs <service>'
    }
    Install-Command
    Write-NextSteps
}

function Invoke-Rollback([string] $Previous) {
    Say "crewdash: rolling back to $Previous"
    if ($Previous -eq $LocalImage) {
        if ((Invoke-DockerDo @('image', 'tag', $RollbackImage, $LocalImage)) -ne 0) { return $false }
    }
    if ((Invoke-RenderStep $Previous) -ne 0) { return $false }
    if ((Invoke-ComposeDo @('run', '--rm', '-T', 'admin', 'restore')) -ne 0) { return $false }
    if ((Invoke-ComposeDo @('up', '-d', '--wait')) -ne 0) { return $false }
    return $true
}

function Invoke-Upgrade {
    Assert-Installed
    Invoke-Preflight
    $previous = Get-EnvValue 'CREWDASH_IMAGE' $LocalImage
    Step 'back up before the upgrade'
    if ((Invoke-ComposeDo @('run', '--rm', '-T', 'admin', 'backup')) -ne 0) {
        Stop-Crewdash $E_FAIL 'the backup failed; nothing was changed'
    }
    if ((Invoke-DockerDo @('image', 'tag', $previous, $RollbackImage)) -ne 0) {
        Stop-Crewdash $E_FAIL "cannot tag the rollback image from $previous"
    }
    New-DataHome
    Invoke-ImageStep
    $failed = ''
    if ((Invoke-RenderStep $script:AppImage) -ne 0) {
        $failed = 'render'
    } elseif ((Invoke-AdminRun $script:AppImage @('admin', 'secrets')) -ne 0) {
        $failed = 'render'
    } elseif (-not (Invoke-MigrateStep)) {
        $failed = 'migrate'
    } elseif (-not (Invoke-UpStep)) {
        $failed = 'up'
    }
    if ($failed -ne '') {
        if (-not (Invoke-Rollback $previous)) {
            Stop-Crewdash $E_ROLLBACK "the rollback failed; restore manually from $(Join-Path $script:DH 'backups')"
        }
        if ($failed -eq 'up') {
            Stop-Crewdash $E_HEALTH "the upgraded stack was not healthy; rolled back to $previous"
        }
        Stop-Crewdash $E_MIGRATE "the upgrade failed at $failed; rolled back to $previous"
    }
    Install-Command
    Write-NextSteps
}

# Stop-PurgeStore: remove the store container the purge started for its
# backup ($true), or leave a store that was already running alone ($false).
function Stop-PurgeStore([bool] $Started) {
    if ($Started) {
        Say 'stopping the store started for the backup'
        $null = Invoke-ComposeDo @('rm', '--stop', '--force', 'clickhouse')
    }
}

function Invoke-Uninstall {
    Assert-Installed
    Assert-Docker
    if (-not $Purge) {
        Step 'stop and remove the services'
        if ((Invoke-ComposeDo @('down', '--remove-orphans')) -ne 0) { Stop-Crewdash $E_FAIL 'docker compose down failed' }
        if (-not $script:DryRunOn) {
            Say "Services removed. Kept: the data home $($script:DH) and the volumes $Volumes."
        }
        Write-PlanText 'plan: end'
        return
    }
    Step 'back up before purging'
    # Whether the store already runs: what the purge starts, an abort stops.
    $null = Invoke-DockerProbe @('ps', '--filter', "label=com.docker.compose.project=$($script:ComposeProject)",
        '--filter', 'label=com.docker.compose.service=clickhouse', '--format', '{{.Names}}')
    $started = ($script:ProbeOut -eq '')
    if ((Invoke-ComposeDo @('up', '-d', '--wait', 'clickhouse')) -ne 0) {
        Stop-PurgeStore $started
        Stop-Crewdash $E_FAIL 'cannot start the store for the backup'
    }
    if ((Invoke-ComposeDo @('run', '--rm', '-T', 'admin', 'backup')) -ne 0) {
        Stop-PurgeStore $started
        Stop-Crewdash $E_FAIL 'the backup failed; nothing was removed'
    }
    if ($Yes) {
        Write-PlanText 'confirm: skipped by the yes option'
        if (-not $script:DryRunOn) { Say "-Yes: deleting $($script:DH) and the volumes $Volumes without asking" }
    } elseif ($script:DryRunOn) {
        Write-PlanText "confirm: type yes to delete $($script:DH) and the volumes $Volumes"
    } else {
        [Console]::Error.Write("Type yes to delete $($script:DH) and the volumes ${Volumes}: ")
        $answer = [Console]::In.ReadLine()
        if ($null -eq $answer -or $answer.Trim() -ne 'yes') {
            Stop-PurgeStore $started
            Stop-Crewdash $E_ABORTED 'aborted; nothing was removed'
        }
    }
    if ((Invoke-ComposeDo @('down', '--volumes', '--remove-orphans')) -ne 0) {
        Stop-Crewdash $E_FAIL 'docker compose down failed'
    }
    $stamp = (Get-Date).ToUniversalTime().ToString("yyyyMMdd'T'HHmmss'Z'")
    Add-Placeholder $stamp '<STAMP>'
    $kept = "$($script:DH).backups-$stamp"
    Write-PlanText "file: move $(Join-Path $script:DH 'backups') $kept"
    Write-PlanText "file: remove $($script:DH)"
    if (-not $script:DryRunOn) {
        if (-not (Test-Path (Join-Parts $script:DH @('compose', 'compose.yaml')))) {
            Stop-Crewdash $E_FAIL "refusing to remove $($script:DH): it does not look like a data home"
        }
        if (Test-Path -PathType Container (Join-Path $script:DH 'backups')) {
            Move-Item (Join-Path $script:DH 'backups') $kept
            Say "Backups kept at $kept"
        }
        Remove-Item -Recurse -Force $script:DH
        Say "Removed $($script:DH) and the named volumes."
    }
    Write-PlanText 'plan: end'
}

function Invoke-ComposeCommand {
    Assert-Installed
    Assert-Docker
    switch ($Command) {
        'up' {
            if ((Invoke-ComposeDo @('up', '-d', '--wait')) -ne 0) {
                Stop-Crewdash $E_HEALTH 'services were not healthy in time; see: crewdash status'
            }
        }
        'down' {
            if ((Invoke-ComposeDo @('down')) -ne 0) { Stop-Crewdash $E_FAIL 'docker compose down failed' }
        }
        'logs' {
            $list = @('logs')
            if ($script:Extra -ne '') { $list += $script:Extra }
            if ((Invoke-ComposeDo $list) -ne 0) { exit $E_FAIL }
        }
    }
}

function ConvertTo-JsonText([string] $Text) {
    return $Text.Replace('\', '\\').Replace('"', '\"')
}

function Invoke-Status {
    Assert-Installed
    Assert-Docker
    if (-not $Json) {
        if ((Invoke-ComposeDo @('ps')) -ne 0) { Stop-Crewdash $E_FAIL 'docker compose ps failed' }
    }
    $psArgs = @('ps', '--all', '--filter', "label=com.docker.compose.project=$($script:ComposeProject)",
        '--format', '{{.Names}}|{{.State}}|{{.Status}}')
    if ($script:DryRunOn) {
        Write-PlanCommand (@('docker') + $psArgs)
        return
    }
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $rows = @(@() | & docker @psArgs 2>$null)
        $code = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $previous
    }
    if ($code -ne 0) { Stop-Crewdash $E_DOCKER 'docker ps failed' }
    $healthy = $true
    $items = @()
    foreach ($svc in $LongRunning) {
        $state = 'missing'
        $status = ''
        foreach ($row in $rows) {
            if (([string] $row) -match ('^' + [regex]::Escape($script:ComposeProject) + '-' + $svc + '-[0-9]*\|([^|]*)\|(.*)$')) {
                $state = $Matches[1]
                $status = $Matches[2]
                break
            }
        }
        if ($state -ne 'running' -or $status -match 'unhealthy' -or $status -match 'starting') { $healthy = $false }
        $items += '{"service":"' + $svc + '","state":"' + $state + '","status":"' + (ConvertTo-JsonText $status) + '"}'
    }
    $flag = 'false'
    if ($healthy) { $flag = 'true' }
    if ($Json) {
        [Console]::Out.WriteLine('{"project":"' + $script:ComposeProject + '","healthy":' + $flag + ',"services":[' + ($items -join ',') + ']}')
    } elseif ($healthy) {
        Say 'all services healthy'
    } else {
        Say 'some services are not healthy; see: crewdash logs <service>'
    }
    if (-not $healthy) { exit $E_HEALTH }
}

function Test-HostCurl {
    if ($script:Platform -eq 'windows') {
        return [bool] (Get-Command curl.exe -CommandType Application -ErrorAction SilentlyContinue)
    }
    return [bool] (Get-Command curl -CommandType Application -ErrorAction SilentlyContinue)
}

# Save-Det06Table: one container's TCP table into the DET-06 evidence folder
# (printed only in a dry run).
function Save-Det06Table([string] $Name, [string[]] $DockerArgs) {
    if ($script:DryRunOn) {
        Write-PlanCommand (@('docker') + $DockerArgs)
        return
    }
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $lines = @(@() | & docker @DockerArgs 2>$null | ForEach-Object { [string] $_ })
    } finally {
        $ErrorActionPreference = $previous
    }
    Set-Content -Path (Join-Parts $script:DH @('logs', 'det06', "$Name.tcp")) -Value $lines -Encoding ASCII
}

# Save-HostListing: a host command's listener listing into the evidence folder.
function Save-HostListing([string] $File, [scriptblock] $Listing) {
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $lines = @(& $Listing 2>$null | ForEach-Object { [string] $_ })
    } finally {
        $ErrorActionPreference = $previous
    }
    Set-Content -Path $File -Value $lines -Encoding ASCII
}

# Invoke-Det06Collect: the evidence admin doctor's DET-06 check reads from
# <data home>/logs/det06/ (crewdash.admin.det06): the host's listening TCP
# sockets, and /proc/net/tcp and tcp6 of each edge container. The collector
# image has no shell, so its table is read from a throwaway app-image
# container that joins its network namespace.
function Invoke-Det06Collect {
    $dir = Join-Parts $script:DH @('logs', 'det06')
    if (-not $script:DryRunOn) {
        $null = New-Item -ItemType Directory -Force -Path $dir
        foreach ($old in @('host-listeners.lsof', 'host-listeners.ss', 'host-listeners.txt',
                'api.tcp', 'ui.tcp', 'intake.tcp', 'collector.tcp')) {
            $path = Join-Path $dir $old
            if (Test-Path $path) { Remove-Item -Force $path }
        }
    }
    switch ($script:Platform) {
        'macos' {
            $file = Join-Path $dir 'host-listeners.lsof'
            Write-PlanText "host: lsof -nP -iTCP -sTCP:LISTEN > $file"
            if (-not $script:DryRunOn -and (Get-Command lsof -ErrorAction SilentlyContinue)) {
                Save-HostListing $file { & lsof '-nP' '-iTCP' '-sTCP:LISTEN' }
            }
        }
        'windows' {
            $file = Join-Path $dir 'host-listeners.txt'
            Write-PlanText "host: Get-NetTCPConnection -State Listen > $file"
            if (-not $script:DryRunOn -and (Get-Command Get-NetTCPConnection -ErrorAction SilentlyContinue)) {
                Save-HostListing $file {
                    Get-NetTCPConnection -State Listen -ErrorAction SilentlyContinue |
                        ForEach-Object { "$($_.LocalAddress) $($_.LocalPort)" }
                }
            }
        }
        default {
            $file = Join-Path $dir 'host-listeners.ss'
            Write-PlanText "host: ss -ltnH > $file"
            if (-not $script:DryRunOn -and (Get-Command ss -ErrorAction SilentlyContinue)) {
                Save-HostListing $file { & ss '-ltnH' }
            }
        }
    }
    foreach ($service in @('api', 'ui', 'intake')) {
        Save-Det06Table $service @('exec', "$($script:ComposeProject)-$service-1",
            'cat', '/proc/net/tcp', '/proc/net/tcp6')
    }
    $appImage = Get-EnvValue 'CREWDASH_IMAGE' $LocalImage
    Save-Det06Table 'collector' @('run', '--rm', '--pull', 'never', '--read-only', '--cap-drop', 'ALL',
        '--security-opt', 'no-new-privileges:true',
        '--network', "container:$($script:ComposeProject)-collector-1", '--entrypoint', 'sh', $appImage,
        '-c', 'cat /proc/net/tcp /proc/net/tcp6')
}

function Invoke-AdminCommand {
    Assert-Installed
    Assert-Docker
    $allowed = @(0)
    switch ($Command) {
        'doctor' {
            $curl = 'no'
            if (Test-HostCurl) { $curl = 'yes' }
            Invoke-Det06Collect
            $published = "$($script:PortUi),$($script:PortApi),$($script:PortOtlpGrpc),$($script:PortOtlpHttp),$($script:PortIntake)"
            $task = @('doctor', '--host-curl', $curl, '--det06-dir', '/data/logs/det06',
                '--published-ports', $published)
            if ($Json) { $task += '--json' }
            $allowed = @(0, 11)
        }
        'backfill' { $task = @('backfill') }
        'backup' { $task = @('backup') }
        'restore' {
            $task = @('restore')
            if ($script:Extra -ne '') { $task += $script:Extra }
        }
        'audit' {
            $task = @('audit-verify')
            $allowed = @(0, 10)
        }
    }
    if ($Command -eq 'backfill') {
        # Backfill re-reads the transcripts, which reach the ingest container
        # alone (Data handling): run the task as a one-shot of the ingest
        # service, with its workspace, transcripts, spool, watermark, and
        # secret mounts, instead of the admin service.
        $code = Invoke-ComposeDo @('run', '--rm', '--no-deps', '-T', '--entrypoint', 'crewdash-svc',
            'ingest', 'admin', 'backfill')
    } else {
        $code = Invoke-ComposeDo (@('run', '--rm', '-T', 'admin') + $task)
    }
    if ($allowed -contains $code) { exit $code }
    Stop-Crewdash $E_FAIL "admin $($task[0]) failed (exit $code)"
}

function Invoke-Claude {
    $envFile = Join-Path $script:DH 'claude.env'
    if (-not (Test-Path $envFile)) {
        Stop-Crewdash $E_NOT_INSTALLED "crew-dash is not installed in $($script:DH) (no claude.env)"
    }
    foreach ($line in Get-Content $envFile) {
        if ($line -eq '' -or $line.StartsWith('#')) { continue }
        if ($line.StartsWith('unset ')) {
            $name = $line.Substring(6)
            if ($name -notmatch '^[A-Z0-9_]+$') { Stop-Crewdash $E_FAIL "claude.env: bad line: $line" }
            Remove-Item -ErrorAction SilentlyContinue "Env:$name"
            continue
        }
        $at = $line.IndexOf('=')
        if ($at -lt 1) { Stop-Crewdash $E_FAIL "claude.env: bad line: $line" }
        $name = $line.Substring(0, $at)
        if ($name -notmatch '^[A-Z0-9_]+$') { Stop-Crewdash $E_FAIL "claude.env: bad line: $line" }
        Set-Item "Env:$name" $line.Substring($at + 1)
    }
    if ($Workflow -ne '') {
        # -Workflow names a folder under runs\, and so may -Run with it.
        Test-Name '-Workflow' $Workflow
        if ($Run -ne '') { Test-Name '-Run' $Run }
    } elseif ($Run -ne '') {
        Test-Attribute '-Run' $Run
    }
    # The session tag: CREW_SESSION_TAG for the session's processes (crewdash
    # run open inherits it and writes the claim) and crew.session.tag in the
    # OTel resource, so ingest can match the session's records to the claim.
    $tag = New-SessionTag
    $env:CREW_SESSION_TAG = $tag
    Add-Placeholder $tag '<session-tag>'
    Write-PlanText "env: CREW_SESSION_TAG=$tag"
    # -Workflow opens the run in the current folder, or joins its open run,
    # and claims it for this session, so the dashboard shows the workflow
    # from the session's first event (Invoke-ClaudeRun).
    $runForAttrs = $Run
    if ($Workflow -ne '') {
        $script:Tag = $tag
        $script:RunSlug = $Workflow
        $script:RunId = $Run
        Find-Project
        Invoke-ClaudeRun
        $runForAttrs = $script:RunId
        # The declared run, for the agent: log with runlog event -RunDir
        # $env:CREW_RUN_DIR and close with run close, instead of opening another.
        $env:CREW_WORKFLOW = $script:RunSlug
        $env:CREW_RUN_ID = $script:RunId
        $env:CREW_RUN_DIR = Join-Parts $script:ProjectDir @('runs', $script:RunSlug, $script:RunId)
        Write-PlanText "env: CREW_WORKFLOW=$($env:CREW_WORKFLOW)"
        Write-PlanText "env: CREW_RUN_ID=$($env:CREW_RUN_ID)"
        Write-PlanText "env: CREW_RUN_DIR=$($env:CREW_RUN_DIR)"
    } else {
        # Not inherited from an outer session: they would name its run.
        foreach ($name in @('CREW_WORKFLOW', 'CREW_RUN_ID', 'CREW_RUN_DIR')) {
            Remove-Item -ErrorAction SilentlyContinue "Env:$name"
        }
    }
    $attrs = ''
    if ($runForAttrs -ne '') { $attrs = "crew.run.id=$runForAttrs" }
    if ($Workflow -ne '') {
        if ($attrs -ne '') { $attrs += ',' }
        $attrs += "crew.workflow=$Workflow"
    }
    if ($attrs -ne '') { $attrs += ',' }
    $attrs += "crew.session.tag=$tag"
    $existing = $env:OTEL_RESOURCE_ATTRIBUTES
    if ([string]::IsNullOrEmpty($existing)) { $env:OTEL_RESOURCE_ATTRIBUTES = $attrs }
    else { $env:OTEL_RESOURCE_ATTRIBUTES = "$existing,$attrs" }
    Write-PlanText "env: OTEL_RESOURCE_ATTRIBUTES=$attrs"
    # The plugin-directory flag is unverified.
    $pluginDir = Join-Parts $script:DH @('plugin', 'crewdash-hooks')
    $list = @('--plugin-dir', $pluginDir) + @($script:ClaudeArgs)
    if ($script:DryRunOn) {
        $shown = @('claude') + $list | ForEach-Object { Convert-Placeholders ([string] $_) }
        Write-Plan ('exec: ' + ($shown -join ' '))
        return
    }
    if (-not (Get-Command claude -ErrorAction SilentlyContinue)) {
        Stop-Crewdash $E_FAIL 'claude is not on PATH (install Claude Code first)'
    }
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    & claude @list
    $code = $LASTEXITCODE
    $ErrorActionPreference = $previous
    exit $code
}

# ------------------------------------------------- declared runs (host only)

# New-SessionTag: 16 lowercase hex characters from the system's random number
# generator. No weaker fallback: a tag must not be guessable.
function New-SessionTag {
    $bytes = New-Object byte[] 8
    $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    try { $rng.GetBytes($bytes) } finally { $rng.Dispose() }
    return (@($bytes | ForEach-Object { $_.ToString('x2') }) -join '')
}

# Get-SessionTag: CREW_SESSION_TAG when it is a well-formed tag, else '' (a
# malformed one is reported and ignored).
function Get-SessionTag {
    $tag = [string] $env:CREW_SESSION_TAG
    if ($tag -eq '') { return '' }
    if ($tag -cnotmatch '^[0-9a-f]{16}$') {
        Say 'warning: CREW_SESSION_TAG is not 16 lowercase hex characters; ignored (no session is attributed)'
        return ''
    }
    return $tag
}

# Get-UtcStamp: the ledger time stamp (a <ts> placeholder in a dry run).
function Get-UtcStamp {
    if ($script:DryRunOn) { return '<ts>' }
    return (Get-Date).ToUniversalTime().ToString("yyyy-MM-dd'T'HH:mm:ss'Z'", [System.Globalization.CultureInfo]::InvariantCulture)
}

# Test-LedgerEvent: whether a line of the ledger carries the event.
function Test-LedgerEvent([string] $File, [string] $Name) {
    if (-not (Test-Path -PathType Leaf $File)) { return $false }
    $pattern = '"event"\s*:\s*"' + [regex]::Escape($Name) + '"'
    foreach ($line in [System.IO.File]::ReadAllLines($File)) {
        if ($line -match $pattern) { return $true }
    }
    return $false
}

# Add-LedgerLine: append one JSON line (after a newline when the last line
# lacks one), UTF-8 without a byte-order mark and LF line endings, the same
# bytes the sh twin writes; printed only in a dry run.
function Add-LedgerLine([string] $File, [string] $Line) {
    Write-PlanText "file: append $File $Line"
    if ($script:DryRunOn) { return }
    $text = $Line + "`n"
    if (Test-Path -PathType Leaf $File) {
        $bytes = [System.IO.File]::ReadAllBytes($File)
        if ($bytes.Length -gt 0 -and $bytes[$bytes.Length - 1] -ne 10) { $text = "`n" + $text }
    }
    [System.IO.File]::AppendAllText($File, $text, (New-Object System.Text.UTF8Encoding $false))
}

# Convert-YamlScalar: a plain, single-quoted, or double-quoted YAML scalar.
function Convert-YamlScalar([string] $Text) {
    $s = $Text.Trim()
    if ($s.Length -ge 2 -and $s.StartsWith('"') -and $s.EndsWith('"')) {
        $s = $s.Substring(1, $s.Length - 2).Replace('\"', '"')
    } elseif ($s.Length -ge 2 -and $s.StartsWith("'") -and $s.EndsWith("'")) {
        $s = $s.Substring(1, $s.Length - 2).Replace("''", "'")
    }
    return $s
}

# Get-WorkspaceRoots: the workspace_roots list of <data home>\crewdash.yaml
# (a block list or an inline [..] list, quoted or not, a leading ~ expanded).
# Paths with a newline, tab, or comma are refused by the options, so a comma
# splits an inline list.
function Get-WorkspaceRoots {
    $file = Join-Path $script:DH 'crewdash.yaml'
    $roots = New-Object System.Collections.Generic.List[string]
    $inside = $false
    foreach ($line in [System.IO.File]::ReadAllLines($file)) {
        if ($line.StartsWith('workspace_roots:')) {
            $inside = $true
            $rest = $line.Substring(16).Trim()
            if ($rest.StartsWith('[')) {
                $rest = ($rest.Substring(1) -replace '\][ \t]*(#.*)?$', '')
                foreach ($item in $rest.Split(',')) {
                    $value = Convert-YamlScalar $item
                    if ($value -ne '') { $roots.Add($value) }
                }
                $inside = $false
            }
            continue
        }
        if (-not $inside) { continue }
        if ($line -match '^[ \t]*-[ \t]') {
            $value = Convert-YamlScalar ($line -replace '^[ \t]*-[ \t]+', '')
            if ($value -ne '') { $roots.Add($value) }
            continue
        }
        if ($line -match '^[ \t]*(#.*)?$') { continue }
        $inside = $false
    }
    $out = @()
    foreach ($root in $roots) {
        if ($root -eq '~') { $root = $HOME }
        elseif ($root.StartsWith('~/')) { $root = Join-Path $HOME $root.Substring(2) }
        $out += $root
    }
    return @($out)
}

# Find-Project: the project folder (the current one by default): ProjectDir
# and RunProject, as crewdash.ingest.discovery names crew.project: the folder
# relative to the workspace root that holds it, with / separators (the root's
# own name when the folder is the root). A folder under no root is named after
# itself (characters other than letters, digits, and . _ - become _, a leading
# . too), and MirrorDir names its mirror <data home>\spool\runs\<name>, the
# copy of its ledgers ingest reads.
function Find-Project([string] $Folder = '') {
    if ($Folder -eq '') { $Folder = (Get-Location).ProviderPath }
    $dir = Get-AbsolutePath $Folder
    $script:ProjectDir = $dir
    $script:RunProject = ''
    $script:MirrorDir = ''
    $comparison = [System.StringComparison]::Ordinal
    if ($script:Platform -eq 'windows') { $comparison = [System.StringComparison]::OrdinalIgnoreCase }
    $roots = @()
    if (Test-Path -PathType Leaf (Join-Path $script:DH 'crewdash.yaml')) { $roots = Get-WorkspaceRoots }
    foreach ($raw in $roots) {
        if ($script:RunProject -ne '') { continue }
        $root = Get-AbsolutePath $raw
        if ($dir.Equals($root, $comparison)) {
            $script:RunProject = Split-Path -Leaf $root
        } elseif ($dir.StartsWith($root + [System.IO.Path]::DirectorySeparatorChar, $comparison)) {
            $script:RunProject = $dir.Substring($root.Length + 1).Replace('\', '/')
        }
    }
    if ($script:RunProject -eq '') {
        $name = [regex]::Replace((Split-Path -Leaf $dir), '[^A-Za-z0-9._-]', '_')
        if ($name -eq '') { $name = '_' }
        if ($name.StartsWith('.')) { $name = '_' + $name.Substring(1) }
        $script:RunProject = $name
        $script:MirrorDir = Join-Parts $script:DH @('spool', 'runs', $name)
        Add-Placeholder $script:MirrorDir '<MIRROR_DIR>'
    }
    Add-Placeholder $dir '<PROJECT_DIR>'
}

# Sync-Mirror: when the project is outside every workspace root (MirrorDir
# set), bring the mirror of its ledger Rel (runs/<slug>/<id>/events.jsonl) up
# to date: append the bytes the project's ledger holds beyond the mirror's
# length, so lines a workflow wrote itself are carried too. A mirror longer
# than the ledger (an edited ledger) is left alone.
function Sync-Mirror([string] $Rel) {
    if ($script:MirrorDir -eq '') { return }
    $parts = $Rel.Split('/')
    $src = Join-Parts $script:ProjectDir $parts
    $dst = Join-Parts $script:MirrorDir $parts
    Write-PlanText "file: mirror $src to $dst"
    if ($script:DryRunOn -or -not (Test-Path -PathType Leaf $src)) { return }
    $top = Join-Parts $script:DH @('spool', 'runs')
    $null = New-Item -ItemType Directory -Force -Path $top
    # On Windows the folder inherits the data home's ACL (New-DataHome).
    if ($script:Platform -ne 'windows') { & chmod 700 $top }
    $null = New-Item -ItemType Directory -Force -Path (Split-Path -Parent $dst)
    $have = 0
    if (Test-Path -PathType Leaf $dst) { $have = (Get-Item $dst).Length }
    $bytes = [System.IO.File]::ReadAllBytes($src)
    if ($bytes.Length -gt $have) {
        $stream = [System.IO.File]::Open($dst, [System.IO.FileMode]::Append)
        try { $stream.Write($bytes, [int] $have, [int] ($bytes.Length - $have)) } finally { $stream.Dispose() }
    } elseif ($bytes.Length -lt $have) {
        Say "warning: $dst is longer than $src (was the ledger edited?); the mirror is left as it is"
    }
}

# Write-Claim: the claim file spool\claims\<tag>.json (written whole, then
# renamed into place) that names the run the session declared.
function Write-Claim([string] $ClaimTag, [string] $OpenedAt, [string] $ClosedAtJson, [string] $RunStatus) {
    $dir = Join-Parts $script:DH @('spool', 'claims')
    $file = Join-Path $dir "$ClaimTag.json"
    $doc = '{"schema_version":1,"session_tag":"' + $ClaimTag + '","project":"' + (ConvertTo-JsonText $script:RunProject) +
        '","project_dir":"' + (ConvertTo-JsonText $script:ProjectDir) + '","workflow":"' + $script:RunSlug +
        '","run_id":"' + $script:RunId + '","opened_at":"' + $OpenedAt + '","closed_at":' + $ClosedAtJson +
        ',"status":"' + $RunStatus + '"}'
    Write-PlanText "file: write $file"
    if ($script:DryRunOn) { return }
    $null = New-Item -ItemType Directory -Force -Path $dir
    # On Windows the folder inherits the data home's ACL (New-DataHome).
    if ($script:Platform -ne 'windows') { & chmod 700 $dir }
    [System.IO.File]::WriteAllText("$file.tmp", $doc + "`n", (New-Object System.Text.UTF8Encoding $false))
    Move-Item -Force "$file.tmp" $file
}

# Open-RunLedger: create runs\<slug>\<id>\ (the id <UTC date>-N when none was
# given), append run_start, mirror the ledger, and, with a session tag, write
# the claim; refused when the run already holds a run_start line.
function Open-RunLedger {
    $runs = Join-Parts $script:ProjectDir @('runs', $script:RunSlug)
    if ($script:RunId -eq '') {
        # <UTC date>-N, N one more than the day's folders in runs\<slug>\.
        $date = (Get-Date).ToUniversalTime().ToString('yyyy-MM-dd', [System.Globalization.CultureInfo]::InvariantCulture)
        $n = 1
        if (Test-Path -PathType Container $runs) {
            foreach ($entry in @(Get-ChildItem -Directory -Path $runs)) {
                if ($entry.Name.StartsWith("$date-")) { $n += 1 }
            }
        }
        $script:RunId = "$date-$n"
    }
    $runDir = Join-Path $runs $script:RunId
    $ledger = Join-Path $runDir 'events.jsonl'
    if (Test-LedgerEvent $ledger 'run_start') {
        Stop-Crewdash $E_REFUSED "run already open: $ledger holds a run_start line (close it with: crewdash run close $($script:RunSlug) $($script:RunId), or pick another id)"
    }
    $ts = Get-UtcStamp
    $line = '{"ts":"' + $ts + '","level":"info","step":"run","event":"run_start","message":"' + $script:RunSlug +
        ' run ' + $script:RunId + ' opened","detail":{"declared_by":"crewdash run open","session_tag":"' + $script:Tag + '"}}'
    $data = Join-Path $runDir 'data'
    Write-PlanText "file: mkdir $data"
    if (-not $script:DryRunOn) { $null = New-Item -ItemType Directory -Force -Path $data }
    Add-LedgerLine $ledger $line
    Sync-Mirror "runs/$($script:RunSlug)/$($script:RunId)/events.jsonl"
    if ($script:Tag -ne '') { Write-Claim $script:Tag $ts 'null' 'running' }
}

function Invoke-RunOpen {
    # Inside a crewdash claude -Workflow session, run open <slug> from the
    # same folder names the run the launcher declared: nothing more to open.
    $declared = [string] $env:CREW_RUN_ID
    if ($script:RunId -eq '' -and $declared -ne '' -and [string] $env:CREW_WORKFLOW -eq $script:RunSlug -and
        [string] $env:CREW_RUN_DIR -eq (Join-Parts $script:ProjectDir @('runs', $script:RunSlug, $declared))) {
        Write-PlanText "run: already open $($script:RunSlug)/$declared in $($script:ProjectDir)"
        if ($script:DryRunOn) {
            Write-PlanText 'plan: end'
            return
        }
        [Console]::Out.WriteLine("run $($script:RunSlug)/$declared is already open for this session (crewdash claude --workflow); log to $($env:CREW_RUN_DIR)")
        return
    }
    Open-RunLedger
    if ($script:DryRunOn) {
        Write-PlanText 'plan: end'
        return
    }
    $msg = "run $($script:RunSlug)/$($script:RunId) opened in $($script:ProjectDir) (ledger runs/$($script:RunSlug)/$($script:RunId)/events.jsonl)"
    if ($script:MirrorDir -ne '') { $msg += "; the folder is under no workspace root, so the ledger is mirrored to $($script:MirrorDir)" }
    if ($script:Tag -eq '') { $msg += '; not inside a crewdash claude session, so no session is attributed' }
    [Console]::Out.WriteLine($msg)
}

# Get-NewestOpenRun: the id of RunSlug's open run in the project (a run_start
# line and no run_end line) whose run_start is the latest; '' when none.
function Get-NewestOpenRun {
    $runs = Join-Parts $script:ProjectDir @('runs', $script:RunSlug)
    if (-not (Test-Path -PathType Container $runs)) { return '' }
    $found = @()
    foreach ($entry in @(Get-ChildItem -Directory -Path $runs)) {
        $ledger = Join-Path $entry.FullName 'events.jsonl'
        if (-not (Test-Path -PathType Leaf $ledger)) { continue }
        if ((Test-LedgerEvent $ledger 'run_end') -or -not (Test-LedgerEvent $ledger 'run_start')) { continue }
        $ts = ''
        foreach ($line in [System.IO.File]::ReadAllLines($ledger)) {
            if ($line -match '"event"\s*:\s*"run_start"') {
                if ($line -match '"ts"\s*:\s*"([^"]*)"') { $ts = $Matches[1] }
                break
            }
        }
        $found += "$ts`t$($entry.Name)"
    }
    if ($found.Count -eq 0) { return '' }
    $sorted = [string[]] $found
    [System.Array]::Sort($sorted, [System.StringComparer]::Ordinal)
    return $sorted[$sorted.Length - 1].Split("`t")[1]
}

# Invoke-ClaudeRun: the run claude -Workflow attributes the session to, in
# the project folder: with -Run, that run (opened when its ledger has no
# run_start line, refused when it has a run_end line); without, the newest
# open run of the workflow, else a new one. A joined run gets the session's
# claim and an up-to-date mirror; nothing is appended to its ledger.
function Invoke-ClaudeRun {
    $how = 'joined'
    if ($script:RunId -ne '') {
        $ledger = Join-Parts $script:ProjectDir @('runs', $script:RunSlug, $script:RunId, 'events.jsonl')
        if (Test-LedgerEvent $ledger 'run_end') {
            Stop-Crewdash $E_REFUSED "run $($script:RunSlug)/$($script:RunId) is closed ($ledger holds a run_end line); omit -Run to join or open another run"
        }
        if (-not (Test-LedgerEvent $ledger 'run_start')) { $how = 'opened' }
    } else {
        $script:RunId = Get-NewestOpenRun
        if ($script:RunId -eq '') { $how = 'opened' }
    }
    if ($how -eq 'opened') {
        Open-RunLedger
    } else {
        Sync-Mirror "runs/$($script:RunSlug)/$($script:RunId)/events.jsonl"
        Write-Claim $script:Tag (Get-UtcStamp) 'null' 'running'
    }
    if ($script:DryRunOn) {
        Write-PlanText "run: $how $($script:RunSlug)/$($script:RunId) in $($script:ProjectDir)"
    } else {
        Say "crewdash: run $($script:RunSlug)/$($script:RunId) $how in $($script:ProjectDir) (close it with: crewdash run close $($script:RunSlug) $($script:RunId))"
    }
}

function Invoke-RunClose {
    $runStatus = $Status
    if ($runStatus -eq '') { $runStatus = 'complete' }
    $ledger = Join-Parts $script:ProjectDir @('runs', $script:RunSlug, $script:RunId, 'events.jsonl')
    if (-not (Test-Path -PathType Leaf $ledger)) {
        Stop-Crewdash $E_REFUSED "no ledger at $ledger (open the run first: crewdash run open $($script:RunSlug) $($script:RunId))"
    }
    if (Test-LedgerEvent $ledger 'run_end') {
        Stop-Crewdash $E_REFUSED "run already closed: $ledger holds a run_end line"
    }
    $ts = Get-UtcStamp
    $line = '{"ts":"' + $ts + '","level":"info","step":"run","event":"run_end","message":"' + $script:RunSlug +
        ' run ' + $script:RunId + ' closed: ' + $runStatus + '","detail":{"status":"' + $runStatus +
        '","declared_by":"crewdash run close"}}'
    Add-LedgerLine $ledger $line
    Sync-Mirror "runs/$($script:RunSlug)/$($script:RunId)/events.jsonl"
    $claim = Join-Parts $script:DH @('spool', 'claims', "$($script:Tag).json")
    if ($script:Tag -ne '' -and (Test-Path -PathType Leaf $claim)) {
        $text = [System.IO.File]::ReadAllText($claim)
        if ($text.Contains('"workflow":"' + $script:RunSlug + '","run_id":"' + $script:RunId + '"')) {
            $opened = $ts
            if ($text -match '"opened_at":"([^"]*)"') { $opened = $Matches[1] }
            Write-Claim $script:Tag $opened ('"' + $ts + '"') $runStatus
        } else {
            Say "note: the session's claim $claim names another run; left as it is"
        }
    }
    if ($script:DryRunOn) {
        Write-PlanText 'plan: end'
        return
    }
    [Console]::Out.WriteLine("run $($script:RunSlug)/$($script:RunId) closed ($runStatus)")
}

function Invoke-Run {
    if (-not (Test-Path (Join-Path $script:DH 'crewdash.yaml'))) {
        Stop-Crewdash $E_NOT_INSTALLED "crew-dash is not installed in $($script:DH) (no crewdash.yaml)"
    }
    $script:Tag = Get-SessionTag
    if ($script:Tag -ne '') { Add-Placeholder $script:Tag '<session-tag>' }
    Find-Project
    if ($script:RunSub -eq 'open') { Invoke-RunOpen } else { Invoke-RunClose }
}

function Invoke-Runlog {
    $dir = Get-AbsolutePath $RunDir
    if (-not (Test-Path -PathType Container $dir)) {
        Stop-Crewdash $E_REFUSED "run folder $RunDir does not exist (open the run first: crewdash run open <slug> [<id>])"
    }
    Add-Placeholder $dir '<RUN_DIR>'
    $ts = Get-UtcStamp
    $line = '{"ts":"' + $ts + '","level":"' + $script:RunlogLevel + '","step":"' + $Step + '","event":"' + $Event +
        '","message":"' + (ConvertTo-JsonText $Message) + '"'
    if ($Detail -ne '') { $line += ',"detail":' + $Detail }
    $line += '}'
    Add-LedgerLine (Join-Path $dir 'events.jsonl') $line
    # A run folder runs\<slug>\<id> of an installed data home: mirror its
    # ledger when the project is outside every workspace root.
    $runsDir = Split-Path -Parent (Split-Path -Parent $dir)
    if ((Split-Path -Leaf $runsDir) -eq 'runs' -and (Test-Path -PathType Leaf (Join-Path $script:DH 'crewdash.yaml'))) {
        Find-Project (Split-Path -Parent $runsDir)
        $slugDir = Split-Path -Parent $dir
        Sync-Mirror "runs/$(Split-Path -Leaf $slugDir)/$(Split-Path -Leaf $dir)/events.jsonl"
    }
    if ($script:DryRunOn) {
        Write-PlanText 'plan: end'
        return
    }
    [Console]::Out.WriteLine("$Step $Event appended to $(Join-Path $RunDir 'events.jsonl')")
}

function Show-Notification([string] $Title) {
    $clean = ($Title -replace '[^A-Za-z0-9 ._:/()#-]', '')
    try {
        switch ($script:Platform) {
            'windows' {
                $null = [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime]
                $template = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02)
                $texts = $template.GetElementsByTagName('text')
                $null = $texts.Item(0).AppendChild($template.CreateTextNode('crew-dash'))
                $null = $texts.Item(1).AppendChild($template.CreateTextNode($clean))
                $toast = New-Object Windows.UI.Notifications.ToastNotification $template
                [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('crew-dash').Show($toast)
                return
            }
            'macos' {
                & osascript -e "display notification `"$clean`" with title `"crew-dash`"" | Out-Null
                if ($LASTEXITCODE -eq 0) { return }
            }
            'linux' {
                if (Get-Command notify-send -ErrorAction SilentlyContinue) {
                    & notify-send crew-dash $clean | Out-Null
                    if ($LASTEXITCODE -eq 0) { return }
                }
            }
        }
    } catch {
        Say "crewdash notify: desktop notification unavailable ($($_.Exception.Message))"
    }
    [Console]::Out.WriteLine("crew-dash alert: $clean")
}

function Invoke-Notify {
    Assert-Installed
    $curl = 'curl'
    if ($script:Platform -eq 'windows') { $curl = 'curl.exe' }
    if (-not (Get-Command $curl -CommandType Application -ErrorAction SilentlyContinue)) {
        Stop-Crewdash $E_FAIL 'notify needs curl on the host'
    }
    $url = "http://127.0.0.1:$($script:PortApi)/v1/stream?types=detection"
    $state = Join-Parts $script:DH @('logs', 'notify.last')
    if ($script:DryRunOn) {
        Write-PlanText "exec: curl --silent --no-buffer --header 'Accept: text/event-stream' $url"
        return
    }
    Say "crewdash notify: following $url (Ctrl-C to stop)"
    while ($true) {
        $list = @('--silent', '--show-error', '--no-buffer', '--header', 'Accept: text/event-stream')
        if ((Test-Path $state) -and ((Get-Item $state).Length -gt 0)) {
            $last = (Get-Content $state | Select-Object -First 1)
            $list += @('--header', "Last-Event-ID: $last")
        }
        $list += $url
        $previous = $ErrorActionPreference
        $ErrorActionPreference = 'Continue'
        & $curl @list | ForEach-Object {
            $line = [string] $_
            if ($line.StartsWith('id:')) {
                $id = ($line.Substring(3) -replace '[^0-9-]', '')
                Set-Content -Path $state -Value $id -Encoding ASCII
            } elseif ($line.StartsWith('data:') -and $line -match '"push_decision"\s*:\s*"push"') {
                $title = 'new detection'
                if ($line -match '"finding_title"\s*:\s*"([^"]*)"') { $title = $Matches[1] }
                Show-Notification $title
            }
        }
        $ErrorActionPreference = $previous
        Start-Sleep -Seconds 5
    }
}

# ------------------------------------------------------------------ main

Resolve-Arguments
Initialize-Platform
Resolve-Paths
Set-Project
Set-Ports
if ($script:DryRunOn) {
    Write-Plan "plan: $Command"
    Write-Plan "platform: $($script:Platform)"
}
switch ($Command) {
    'install' { Invoke-Install }
    'upgrade' { Invoke-Upgrade }
    'uninstall' { Invoke-Uninstall }
    { $_ -eq 'up' -or $_ -eq 'down' -or $_ -eq 'logs' } { Invoke-ComposeCommand }
    'status' { Invoke-Status }
    { @('doctor', 'backfill', 'backup', 'restore', 'audit') -contains $_ } { Invoke-AdminCommand }
    'claude' { Invoke-Claude }
    'notify' { Invoke-Notify }
    'run' { Invoke-Run }
    'runlog' { Invoke-Runlog }
}
exit 0

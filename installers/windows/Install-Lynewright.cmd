<# : Lynewright for Windows
@echo off
setlocal
set "LYNEWRIGHT_SELF=%~f0"
set "LYNEWRIGHT_WORDS=%*"
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoLogo -NoProfile -ExecutionPolicy Bypass -Command "$file = [ScriptBlock]::Create([IO.File]::ReadAllText($env:LYNEWRIGHT_SELF)); & ([ScriptBlock]::Create('& $file ' + $env:LYNEWRIGHT_WORDS))" && exit /b 0 || if errorlevel 9 (exit 0) else exit /b 1
#>
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Installs, starts, stops, updates and removes Lynewright on Windows. Double-click this file.
#
# It is one file on purpose: the lines at the top start Windows PowerShell, which reads
# everything below as plain text. Nothing is packed or hidden. What each step does is written
# in installers/README.md. To see every step without changing anything:
#
#   Install-Lynewright.cmd -PlanOnly
#
[CmdletBinding()]
param(
    [ValidateSet('Install', 'Open', 'Stop', 'Update', 'Remove')][string]$Do = 'Install',
    [Alias('WhatIf')][switch]$PlanOnly,          # print each step, change nothing
    [switch]$Console,                            # questions and answers in the black window
    [switch]$Yes,                                # answer every question with yes
    [string]$Distribution = 'Lynewright',        # name of the Linux that is made for Lynewright
    [string]$Folder = '',                        # where it is kept; empty: %LOCALAPPDATA%\Lynewright
    [string]$Email = '',                         # sign-in email; empty: ask
    [int]$Port = 8080,                           # first port to try for the dashboard
    [int]$AppPort = 8090,                        # first port to try for opened apps
    [string]$Ref = '',                           # branch, tag or commit of Lynewright; empty: see Select-Ref
    [switch]$NoApps,                             # leave out the part that runs apps
    [switch]$StartWithWindows                    # start Lynewright at sign-in (asked in the window)
)

Set-StrictMode -Version 2
$ErrorActionPreference = 'Stop'
$env:WSL_UTF8 = '1'
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12

# The version that this file belongs to, such as v0.2.0. installers/set-version.sh writes it at a release.
# Empty: this file comes from the branch main and follows it.
$Released = 'v0.2.1'

function Get-Value([string]$Name, [string]$Usual) {
    $value = [Environment]::GetEnvironmentVariable($Name)
    if ($value) { $value } else { $Usual }
}

# Everything that may need a change one day. The LYNEWRIGHT_INSTALL_ variables exist for tests and mirrors.
$Settings = @{
    Wsl            = Get-Value 'LYNEWRIGHT_INSTALL_WSL' (Join-Path $env:SystemRoot 'System32\wsl.exe')
    ImageList      = Get-Value 'LYNEWRIGHT_INSTALL_IMAGE_LIST' 'https://raw.githubusercontent.com/microsoft/WSL/master/distributions/DistributionInfo.json'
    ImageName      = 'Ubuntu-24.04'
    Repository     = Get-Value 'LYNEWRIGHT_INSTALL_REPOSITORY' ''
    Script         = Get-Value 'LYNEWRIGHT_INSTALL_SCRIPT' ''
    Files          = Get-Value 'LYNEWRIGHT_INSTALL_FILES' 'https://raw.githubusercontent.com/mo1st/Lynewright/{0}/installers'
    Newest         = Get-Value 'LYNEWRIGHT_INSTALL_NEWEST' 'https://github.com/mo1st/Lynewright/releases/latest'
    Menu           = Get-Value 'LYNEWRIGHT_INSTALL_MENU' (Join-Path ([Environment]::GetFolderPath('Programs')) 'Lynewright')
    Startup        = Get-Value 'LYNEWRIGHT_INSTALL_STARTUP' ([Environment]::GetFolderPath('Startup'))
    MinimumWsl     = [Version]'2.6.0'
    MinimumBuild   = 19044
    MemoryNeededGB = 4
    MemoryGoodGB   = 8
    DiskNeededGB   = 15
    DiskGoodGB     = 30
    HelpPage       = 'https://github.com/mo1st/Lynewright/blob/main/installers/README.md'
}
$Self = [Environment]::GetEnvironmentVariable('LYNEWRIGHT_SELF')
if (-not $Folder) {
    # The copy behind the Start menu lies in the folder that it belongs to.
    $beside = if ($Self) { Split-Path $Self -Parent } else { '' }
    if ($beside -and (Split-Path $Self -Leaf) -eq 'Lynewright.cmd' -and (Test-Path -LiteralPath (Join-Path $beside 'state.json'))) { $Folder = $beside }
    else { $Folder = Join-Path ([Environment]::GetFolderPath('LocalApplicationData')) 'Lynewright' }
}
$NameGiven = $PSBoundParameters.ContainsKey('Distribution')
$Me = [Security.Principal.WindowsIdentity]::GetCurrent().User
$Steps = '/usr/local/lib/lynewright/steps.sh'
$StartupLink = Join-Path $Settings.Startup 'Lynewright (start with Windows).lnk'
$MenuEntries = @(
    @{ Name = 'Lynewright';        Do = 'Open';   About = 'Starts Lynewright and opens it in the browser' },
    @{ Name = 'Stop Lynewright';   Do = 'Stop';   About = 'Stops Lynewright and frees its memory' },
    @{ Name = 'Update Lynewright'; Do = 'Update'; About = 'Gets the newest version' },
    @{ Name = 'Remove Lynewright'; Do = 'Remove'; About = 'Removes Lynewright from this computer' }
)

# ---------------------------------------------------------------- the part that runs inside Linux
$LinuxSteps = @'
#!/bin/bash
# The part of the Windows installer that runs inside its own Linux.
# "packages" and "system" run as root, everything else as the ordinary user "lynewright".
# A line that begins with "PROBLEM: " is shown to the person.
set -euo pipefail
export LC_ALL=C.UTF-8 DEBIAN_FRONTEND=noninteractive
who=lynewright
here=/usr/local/lib/lynewright/steps.sh
helper=lynewright-app-helper

say() { printf '%s\n' "$*"; }
fail() { say "PROBLEM: $*"; exit 1; }

# Values arrive as name=value: id, email, port, busy, repo, ref, script.
action=${1:-}
[ $# -eq 0 ] || shift
id='' email='' port='' busy='' repo='' ref=main script=''
for pair in "$@"; do
    value=${pair#*=}
    case "$pair" in
        id=*) id=$value ;; email=*) email=$value ;; port=*) port=$value ;; busy=*) busy=$value ;;
        repo=*) repo=$value ;; ref=*) ref=$value ;; script=*) script=$value ;;
        *) fail "Unknown value: ${pair%%=*}" ;;
    esac
done

packages() {
    apt-get -q update || fail 'Ubuntu could not download its list of programs. Check the internet connection, then start this again.'
    # Compose comes from the package docker-compose-v2: podman-compose in Ubuntu 24.04 is too old for the settings
    # of Lynewright. It talks to Podman; Docker itself is not installed.
    apt-get -q -y install --no-install-recommends podman docker-compose-v2 uidmap slirp4netns passt \
        fuse-overlayfs netavark aardvark-dns iptables catatonit dbus-user-session git curl ca-certificates openssl \
        python3 python3-venv iproute2 procps || fail 'Ubuntu could not install the programs that Lynewright needs.'
    apt-get -q clean
}

system() {
    id -u "$who" >/dev/null 2>&1 || useradd --create-home --shell /bin/bash "$who"
    # Numbers for closed containers. Usually useradd has given them already.
    grep -q "^$who:" /etc/subuid || usermod --add-subuids 100000-165535 "$who"
    grep -q "^$who:" /etc/subgid || usermod --add-subgids 100000-165535 "$who"
    # The user's services run without a window and from the start of this Linux.
    mkdir -p /var/lib/systemd/linger
    touch "/var/lib/systemd/linger/$who"
    # Names such as "nginx" mean Docker Hub, as they do with Docker.
    mkdir -p /etc/containers/registries.conf.d
    printf 'unqualified-search-registries = ["docker.io"]\n' > /etc/containers/registries.conf.d/50-lynewright.conf
    # This Linux cannot see the Windows drives or start Windows programs.
    printf '%s\n' '[boot]' 'systemd=true' '' '[user]' "default=$who" '' '[automount]' 'enabled=false' 'cgroups=v2' '' \
        '[interop]' 'enabled=false' 'appendWindowsPath=false' > /etc/wsl.conf
    [ -z "$id" ] || printf '%s\n' "$id" > /etc/lynewright-installer
}

as_user() {
    [ "$(id -un)" = "$who" ] || fail "This step must run as the user $who."
    export HOME=/home/$who
    XDG_RUNTIME_DIR=/run/user/$(id -u)
    export XDG_RUNTIME_DIR DBUS_SESSION_BUS_ADDRESS="unix:path=$XDG_RUNTIME_DIR/bus"
    folder=$HOME/lynewright
    cd "$HOME"
}

wait_ready() {
    [ "$(ps -p 1 -o comm=)" = systemd ] || fail 'The services of this Linux did not start. Update WSL (wsl --update), then start this again.'
    for _ in $(seq 90); do
        if [ -S "$XDG_RUNTIME_DIR/bus" ] && systemctl --user show-environment >/dev/null 2>&1; then return 0; fi
        sleep 1
    done
    fail 'The services of this Linux did not become ready in 90 seconds.'
}

# The first free port from $port on. "busy" holds the ports that Windows uses.
free_port() {
    local try=$port taken
    taken=" $(ss -Hltn | awk '{ n = split($4, part, ":"); printf "%s ", part[n] }') ${busy//,/ } "
    while [ "$try" -lt $((port + 100)) ]; do
        case "$taken" in *" $try "*) try=$((try + 1)) ;; *) say "PORT=$try"; return 0 ;; esac
    done
    fail "No free port was found from $port on."
}

# One value from .env, without the quotes that install.sh writes.
setting() {
    python3 - "$folder/.env" "$1" <<'PY'
import sys
for line in open(sys.argv[1], encoding="utf-8"):
    name, _, value = line.rstrip("\n").partition("=")
    if name == sys.argv[2]:
        print(value[1:-1].replace("\\'", "'") if value[:1] == value[-1:] == "'" and len(value) > 1 else value)
PY
}

# Compose prints the settings of each container, so secret values are taken out before anybody sees them.
hide_secrets() {
    sed -u -E -e 's/^(Generated admin password: ).*/\1(hidden)/' \
        -e 's/([A-Za-z_]*(PASSWORD|SECRET|TOKEN|KEY)[A-Za-z_]*=)[^ ]*/\1(hidden)/g'
}

install_lynewright() {
    local work code=0
    work=$(mktemp -d)
    : "${script:=https://raw.githubusercontent.com/mo1st/Lynewright/$ref/install.sh}"
    curl -fsSL --proto '=https,file' --retry 3 "$script" -o "$work/install.sh" ||
        fail 'Lynewright could not be downloaded. Check the internet connection, then start this again.'
    systemctl --user enable --now podman.socket
    # Podman 4.9 cuts a health check at each blank, so here are the same two checks without blanks.
    mkdir -p "$HOME/.config/lynewright"
    printf '%s\n' 'services:' \
        '  api: {healthcheck: {test: ["CMD", "python", "-c", "__import__(\"urllib.request\").request.urlopen(\"http://127.0.0.1:8000/health\",timeout=3)"]}}' \
        '  mcp: {healthcheck: {test: ["CMD", "python", "-c", "__import__(\"urllib.request\").request.urlopen(\"http://127.0.0.1:8001/health\",timeout=3)"]}}' \
        > "$HOME/.config/lynewright/podman.yml"
    export LYNEWRIGHT_REF=$ref PODMAN_COMPOSE_WARNING_LOGS=false COMPOSE_FILE="docker-compose.yml:$HOME/.config/lynewright/podman.yml"
    [ -z "$repo" ] || export LYNEWRIGHT_REPO_URL=$repo
    if [ ! -e "$folder/.env" ]; then
        [ -z "$email" ] || export LYNEWRIGHT_ADMIN_EMAIL=$email
        [ -z "$port" ] || export LYNEWRIGHT_PORT=$port
    fi
    sh "$work/install.sh" </dev/null 2>&1 | hide_secrets || code=$?
    rm -rf "$work"
    [ "$code" -eq 0 ] || fail 'The setup of Lynewright stopped. The lines above say why.'
    mkdir -p "$HOME/.config/systemd/user"
    printf '%s\n' '[Unit]' 'Description=Lynewright' '' '[Service]' 'Type=oneshot' 'RemainAfterExit=yes' \
        "ExecStart=/bin/bash $here start" "ExecStop=/bin/bash $here halt" 'TimeoutStartSec=400' 'KillMode=none' '' \
        '[Install]' 'WantedBy=default.target' > "$HOME/.config/systemd/user/lynewright.service"
    systemctl --user daemon-reload
    systemctl --user enable --now lynewright.service
}

containers() { podman ps --all --quiet --filter label=com.docker.compose.project=lynewright; }

start() {
    local all
    [ -f "$folder/.env" ] || fail 'Lynewright is not set up yet. Start the installer again.'
    mapfile -t all < <(containers)
    [ "${#all[@]}" -gt 0 ] || fail 'The parts of Lynewright are missing. Use "Update" in the Start menu; your lines and files stay.'
    podman start "${all[@]}" >/dev/null
    # "Stop" also stops the part that runs apps. Where it is not set up, this does nothing.
    systemctl --user start --no-block "$helper.service" 2>/dev/null || true
    port=$(setting LYNEWRIGHT_PORT)
    for _ in $(seq 180); do
        if curl -fsS "http://127.0.0.1:$port/health" >/dev/null 2>&1; then say "PORT=$port"; return 0; fi
        sleep 1
    done
    fail 'Lynewright started but does not answer. Use "Update" in the Start menu.'
}

halt() {
    local all
    mapfile -t all < <(containers)
    [ "${#all[@]}" -eq 0 ] || podman stop --time 20 "${all[@]}" >/dev/null
}

stop_all() {
    systemctl --user stop "$helper.service" 2>/dev/null || true
    systemctl --user stop lynewright.service || true
    podman stop --all --time 10 >/dev/null 2>&1 || true
    say 'Lynewright is stopped.'
}

# Signs in on this computer only (127.0.0.1) with the password that install.sh made.
#   code   asks for a one-time code for the app helper
#   state  waits until the helper has reported and says what is missing
ask_server() {
    LYNEWRIGHT_EMAIL=$(setting LYNEWRIGHT_BOOTSTRAP_EMAIL) LYNEWRIGHT_PASSWORD=$(setting LYNEWRIGHT_BOOTSTRAP_PASSWORD) \
        python3 - "$1" "http://127.0.0.1:$(setting LYNEWRIGHT_PORT)" <<'PY'
import json, os, sys, time
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

what, server = sys.argv[1:]
direct = build_opener(ProxyHandler({}))
headers = {"Content-Type": "application/json"}

def ask(method, path, body=None):
    data = None if body is None else json.dumps(body).encode()
    with direct.open(Request(server + path, data=data, method=method, headers=headers), timeout=30) as answer:
        text = answer.read()
    return json.loads(text) if text else {}

try:
    login = ask("POST", "/api/auth/login", {"email": os.environ["LYNEWRIGHT_EMAIL"], "password": os.environ["LYNEWRIGHT_PASSWORD"]})
    headers["Authorization"] = "Bearer " + login["token"]
    try:
        tenants = ask("GET", "/api/auth/me").get("tenants") or [{}]
        headers["X-Lynewright-Project-ID"] = next((row["default_project_id"] for row in tenants if row.get("default_project_id")), "demo-project")
        if what == "code":
            # The only computer of a new installation, so it runs the apps of every project.
            print(ask("POST", "/api/apps/helpers", {"name": "This computer", "all_projects": True})["code"])
        else:
            text = "It has not reported yet."
            for _ in range(24):
                rows = [row for row in ask("GET", "/api/apps/helpers")["helpers"] if row.get("connected")]
                if any(row.get("ready") for row in rows):
                    text = ""
                    break
                if rows:
                    text = " ".join(map(str, rows[0].get("problems") or [])) or text
                time.sleep(5)
            print("APPS=ready" if not text else "APPS=" + text)
    finally:
        ask("POST", "/api/auth/logout")
except HTTPError as exc:
    if exc.code == 401:
        sys.exit("PROBLEM: The password was changed, so the installer cannot sign in by itself. In Lynewright, open Apps > Computers and add this computer there.")
    sys.exit(f"PROBLEM: Lynewright answered with {exc.code} when the part that runs apps was connected.")
except (URLError, OSError, KeyError, ValueError) as exc:
    sys.exit(f"PROBLEM: The part that runs apps could not be connected: {type(exc).__name__}")
PY
}

connect_apps() {
    local code
    [ -f "$folder/apphelper/setup.sh" ] || { say 'APPS=This version of Lynewright cannot run apps yet.'; return 0; }
    if grep -q '^LYNEWRIGHT_APP_HELPER_TOKEN=.' "$HOME/.config/lynewright/$helper.env" 2>/dev/null; then
        sh "$folder/apphelper/setup.sh" </dev/null 2>&1 | hide_secrets || fail 'The part that runs apps could not be updated. The lines above say why.'
        say 'APPS=ready'
        return 0
    fi
    code=$(ask_server code 2>&1) || { say "$code"; exit 1; }
    sh "$folder/apphelper/setup.sh" --server "http://127.0.0.1:$(setting LYNEWRIGHT_PORT)" --code "$code" \
        --set "OPEN_PORT=${port:-8090}" </dev/null 2>&1 | hide_secrets ||
        fail 'The part that runs apps could not be set up. The lines above say why.'
    ask_server state
}

case "$action" in
    packages) packages ;;
    system) system ;;
    ready|free-port|install|start|halt|stop|apps|login|keep)
        as_user
        case "$action" in
            ready) wait_ready ;;
            free-port) free_port ;;
            install) wait_ready; install_lynewright ;;
            start) wait_ready; start ;;
            halt) halt ;;
            stop) stop_all ;;
            apps) wait_ready; connect_apps ;;
            login)
                say "EMAIL=$(setting LYNEWRIGHT_BOOTSTRAP_EMAIL)"
                say "PASSWORD=$(setting LYNEWRIGHT_BOOTSTRAP_PASSWORD)"
                ;;
            keep)
                # WSL stops a Linux without open programs. This quiet one keeps it running; a second one ends at once.
                wait_ready
                exec 9>"$XDG_RUNTIME_DIR/lynewright-keep"
                flock -n 9 || exit 0
                exec sleep infinity
                ;;
        esac
        ;;
    *) fail "Unknown step: $action" ;;
esac
'@

# ---------------------------------------------------------------- words, log and window

# A problem that is explained to the person. Every other error is a fault of this file.
class LynewrightProblem : Exception { LynewrightProblem([string]$Text) : base($Text) {} }
function Stop-With([string]$Text) { throw [LynewrightProblem]::new($Text) }

$Secrets = New-Object Collections.Generic.List[string]
$Ui = @{ Form = $null; Stopped = $false; Running = $null; Lines = $null; Headline = $null; Labels = @(); Self = $Self; EndCode = 0; Ref = $Ref; Follows = 'main' }

function Write-Log([string]$Text) {
    foreach ($secret in $Secrets) { if ($secret) { $Text = $Text.Replace($secret, '(hidden)') } }
    if (-not $PlanOnly -and (Test-Path -LiteralPath $Folder)) {
        $line = '{0:yyyy-MM-dd HH:mm:ss}  {1}{2}' -f (Get-Date), $Text, "`r`n"
        try { [IO.File]::AppendAllText((Join-Path $Folder 'install.log'), $line, (New-Object Text.UTF8Encoding $false)) } catch [IO.IOException] { }
    }
    $Text
}

function Update-Window {
    if ($Ui.Form) { [Windows.Forms.Application]::DoEvents() }
    if ($Ui.Stopped) { Stop-With 'You stopped it. Nothing is broken: start the file again to go on from here.' }
}

# Small print: what the programs write.
function Write-Detail([string]$Text) {
    $Text = Write-Log $Text
    if ($Ui.Lines) { $Ui.Lines.AppendText($Text + "`r`n") } else { [Console]::WriteLine('    ' + $Text) }
}

function Write-Step([string]$Text) {
    $Text = Write-Log $Text
    if ($Ui.Headline) { $Ui.Headline.Text = $Text; $Ui.Lines.AppendText("`r`n== $Text`r`n") }
    [Console]::WriteLine("`r`n$Text")
    Update-Window
}

# The list of steps on the left: the ones before $Number are done.
function Set-Progress([int]$Number) {
    for ($i = 0; $i -lt $Ui.Labels.Count; $i++) {
        $label = $Ui.Labels[$i]
        if ($i -lt $Number) { $label.Text = 'Done    ' + $label.Tag; $label.ForeColor = [Drawing.Color]::SeaGreen }
        elseif ($i -eq $Number) { $label.Text = 'Now     ' + $label.Tag; $label.ForeColor = [Drawing.Color]::Black }
    }
    Update-Window
}

function Read-YesNo([string]$Text, [switch]$Careful) {
    if ($PlanOnly) { Write-Detail "Would ask: $Text"; return $true }
    if ($Yes) { return $true }
    if ($Ui.Form) {
        $first = if ($Careful) { 'Button2' } else { 'Button1' }
        $icon = if ($Careful) { 'Warning' } else { 'Question' }
        return [Windows.Forms.MessageBox]::Show($Ui.Form, $Text, 'Lynewright', 'YesNo', $icon, $first) -eq 'Yes'
    }
    (Read-Host "$Text`r`nWrite yes or no") -match '^\s*y(es)?\s*$'
}

function Show-Text([string]$Text, [string]$Icon = 'Information') {
    if ($Ui.Form -and -not $PlanOnly -and -not $Yes) { [void][Windows.Forms.MessageBox]::Show($Ui.Form, $Text, 'Lynewright', 'OK', $Icon) }
    else { [Console]::WriteLine("`r`n$Text") }
}

function New-Label($Parent, [string]$Text, [int]$X, [int]$Y, [int]$Width, [int]$Height = 22, [single]$Size = 9.5) {
    $label = New-Object Windows.Forms.Label -Property @{
        Text = $Text; Left = $X; Top = $Y; Width = $Width; Height = $Height; Font = (New-Object Drawing.Font 'Segoe UI', $Size)
    }
    $Parent.Controls.Add($label)
    $label
}

function New-Button($Parent, [string]$Text, [int]$X, [int]$Y, [int]$Width, [scriptblock]$Click) {
    $button = New-Object Windows.Forms.Button -Property @{ Text = $Text; Left = $X; Top = $Y; Width = $Width; Height = 30; Font = (New-Object Drawing.Font 'Segoe UI', 9.5) }
    if ($Click) { $button.Add_Click($Click) }
    $Parent.Controls.Add($button)
    $button
}

function New-Form([string]$Title, [int]$Width, [int]$Height) {
    New-Object Windows.Forms.Form -Property @{
        Text = $Title; ClientSize = (New-Object Drawing.Size $Width, $Height); StartPosition = 'CenterScreen'
        FormBorderStyle = 'FixedDialog'; MaximizeBox = $false; BackColor = [Drawing.Color]::White
    }
}

function Open-Window([string]$Title, [string[]]$Names) {
    if ($Console -or $PlanOnly) { return }
    try {
        Add-Type -AssemblyName System.Windows.Forms, System.Drawing
        [Windows.Forms.Application]::EnableVisualStyles()
        $form = New-Form $Title 720 470
        $Ui.Headline = New-Label $form $Title 20 16 680 32 14
        $top = 62
        $Ui.Labels = @(foreach ($name in $Names) { $label = New-Label $form "Next    $name" 22 $top 670; $label.Tag = $name; $label.ForeColor = [Drawing.Color]::Gray; $top += 24; $label })
        $bar = New-Object Windows.Forms.ProgressBar -Property @{ Left = 22; Top = $top + 6; Width = 676; Height = 12; Style = 'Marquee' }
        $form.Controls.Add($bar)
        $Ui.Lines = New-Object Windows.Forms.TextBox -Property @{
            Left = 22; Top = $top + 30; Width = 676; Height = 470 - $top - 48; Multiline = $true; ReadOnly = $true; ScrollBars = 'Vertical'
            Font = (New-Object Drawing.Font 'Consolas', 8.5); BackColor = [Drawing.Color]::WhiteSmoke; TabStop = $false
        }
        $form.Controls.Add($Ui.Lines)
        $form.Add_FormClosing({
            param($from, $event)
            if ($Ui.Form -and -not $Ui.Stopped) {
                $event.Cancel = $true
                if ([Windows.Forms.MessageBox]::Show($from, 'Stop now? You can start the file again later and go on from here.', 'Lynewright', 'YesNo', 'Question') -eq 'Yes') { $Ui.Stopped = $true }
            }
        })
        $Ui.Form = $form
        $form.Show()
        Update-Window
    } catch [LynewrightProblem] { throw } catch {
        # A Windows without these parts still has the black window.
        $Ui.Form = $null; $Ui.Lines = $null; $Ui.Headline = $null; $Ui.Labels = @()
    }
}

function Close-Window {
    $form = $Ui.Form
    $Ui.Form = $null; $Ui.Lines = $null; $Ui.Headline = $null; $Ui.Labels = @()
    if ($form) { $form.Close(); $form.Dispose() }
}

# ---------------------------------------------------------------- running programs

function Join-Arguments([string[]]$Words) {
    # The rules of Windows for a command line: quotes around blanks, a backslash before a quote.
    ($Words | ForEach-Object {
        if ($_ -and $_ -notmatch '[\s"]') { $_ } else { '"' + ($_ -replace '(\\*)"', '$1$1\"' -replace '(\\+)$', '$1$1') + '"' }
    }) -join ' '
}

# Runs a program, shows what it writes, keeps the window alive, and gives back its lines and its result.
function Invoke-Program {
    param([string]$File, [string[]]$Words, [string]$InputText = $null, [switch]$Quiet, [int]$Seconds = 0)
    $start = New-Object Diagnostics.ProcessStartInfo -Property @{
        FileName = $File; Arguments = (Join-Arguments $Words); UseShellExecute = $false; CreateNoWindow = $true
        RedirectStandardOutput = $true; RedirectStandardError = $true; RedirectStandardInput = $true
        StandardOutputEncoding = [Text.Encoding]::UTF8; StandardErrorEncoding = [Text.Encoding]::UTF8
        WorkingDirectory = $env:SystemRoot
    }
    $process = [Diagnostics.Process]::Start($start)
    $lines = New-Object Collections.Generic.List[string]
    try {
        if ($InputText) {
            $bytes = (New-Object Text.UTF8Encoding $false).GetBytes($InputText)
            $process.StandardInput.BaseStream.Write($bytes, 0, $bytes.Length)
        }
        $process.StandardInput.BaseStream.Close()
        $watch = [Diagnostics.Stopwatch]::StartNew()
        $readers = @($process.StandardOutput, $process.StandardError)
        $waiting = @($readers[0].ReadLineAsync(), $readers[1].ReadLineAsync())
        while ($waiting[0] -or $waiting[1]) {
            $quietNow = $true
            foreach ($i in 0, 1) {
                while ($waiting[$i] -and $waiting[$i].IsCompleted) {
                    $line = $waiting[$i].Result
                    if ($null -eq $line) { $waiting[$i] = $null; break }
                    $quietNow = $false
                    # Old versions of WSL write two bytes for each letter.
                    $line = $line.Replace([string][char]0, '').TrimEnd()
                    $waiting[$i] = $readers[$i].ReadLineAsync()
                    if (-not $line -or $line -match '^\(Reading database \.\.\. (\d+%)?$') { continue }
                    $lines.Add($line)
                    if (-not $Quiet) { Write-Detail $line }
                }
            }
            Update-Window
            if ($Seconds -and $watch.Elapsed.TotalSeconds -gt $Seconds) { return @{ Code = -1; Lines = $lines.ToArray(); TimedOut = $true } }
            if ($quietNow) { Start-Sleep -Milliseconds 40 }
        }
        $process.WaitForExit()
        @{ Code = $process.ExitCode; Lines = $lines.ToArray(); TimedOut = $false }
    } finally {
        if (-not $process.HasExited) { try { $process.Kill() } catch [InvalidOperationException] { } }
        $process.Dispose()
    }
}

$WslBusy = 'Wsl/Service/\S*0x8007274[c6]'
# What the messages of WSL mean for the person.
function Get-WslAdvice([string[]]$Lines) {
    $text = $Lines -join ' '
    if ($text -match '0x80370102|0x80370114|HCS_E_HYPERV_NOT_INSTALLED|VIRTUAL_MACHINE_PLATFORM_REQUIRED|HCS_E_SERVICE_NOT_AVAILABLE') {
        return 'Windows could not start the small virtual computer that Linux needs. Restart the computer once. If that does not help, virtualization is switched off in the start settings (BIOS or UEFI) of this computer.'
    }
    if ($text -match '0x80070070|No space left') { return 'The disk is full. Make some room, then start this again.' }
    if ($text -match $WslBusy) { return 'WSL did not answer in time. The computer may be very busy. Wait a moment, then start this again.' }
    ''
}

# Runs one step inside the Linux of Lynewright.
function Invoke-Linux {
    param([string]$User, [string[]]$Words, [switch]$Quiet, [switch]$MayFail, [string]$InputText = $null, [int]$Seconds = 0)
    if ($PlanOnly) { Write-Detail "Would run inside `"$Distribution`" as ${User}: $($Words -join ' ')"; return @{ Code = 0; Lines = @(); TimedOut = $false } }
    for ($try = 1; $try -le 4; $try++) {
        $result = Invoke-Program -File $Settings.Wsl -Words (@('-d', $Distribution, '-u', $User, '--cd', '/', '-e') + $Words) -Quiet:$Quiet -InputText $InputText -Seconds $Seconds
        # On a busy computer WSL sometimes does not answer in time and starts nothing. Every step can be repeated.
        if ($result.Code -eq 0 -or ($result.Lines -join ' ') -notmatch $WslBusy) { break }
        if ($try -lt 4) { Write-Detail 'WSL did not answer in time. Trying again'; for ($i = 0; $i -lt 50; $i++) { Update-Window; Start-Sleep -Milliseconds 100 } }
    }
    if ($result.Code -ne 0 -and -not $MayFail) {
        $said = @($result.Lines | Where-Object { $_ -like 'PROBLEM: *' })
        if ($said.Count) { Stop-With $said[-1].Substring(9) }
        $advice = Get-WslAdvice $result.Lines
        if ($advice) { Stop-With $advice }
        Stop-With "A step inside Linux did not work ($($Words[-1])). The details are in $(Join-Path $Folder 'install.log')."
    }
    $result
}

function Invoke-Step([string]$User, [string]$Name, [string[]]$Values = @(), [switch]$Quiet, [switch]$MayFail) {
    Invoke-Linux -User $User -Words (@('bash', $Steps, $Name) + @($Values | Where-Object { $_ })) -Quiet:$Quiet -MayFail:$MayFail
}

function Get-Answer($Result, [string]$Name) {
    $line = @($Result.Lines | Where-Object { $_.StartsWith("$Name=") }) | Select-Object -Last 1
    if ($line) { $line.Substring($Name.Length + 1) } else { '' }
}

# ---------------------------------------------------------------- what is there

function Read-State {
    $file = Join-Path $Folder 'state.json'
    $state = @{ id = ''; distribution = ''; port = 0; restart_asked = ''; finished = $false; follows = '' }
    if (Test-Path -LiteralPath $file) {
        try { $saved = [IO.File]::ReadAllText($file) | ConvertFrom-Json } catch { Stop-With "The file $file is damaged. Rename it, then start this again." }
        foreach ($name in @($state.Keys)) { if ($saved.PSObject.Properties[$name]) { $state[$name] = $saved.$name } }
    }
    $state
}

function Save-State($State) {
    if ($PlanOnly) { return }
    $file = Join-Path $Folder 'state.json'
    Write-New "$file.new" (New-Object Text.UTF8Encoding $false).GetBytes(($State | ConvertTo-Json))
    Move-Item -LiteralPath "$file.new" -Destination $file -Force
}

$OwnFiles = 'Lynewright.cmd', 'Lynewright.cmd.new', 'state.json', 'state.json.new', 'ubuntu.download', 'ubuntu.download.part', 'install.log'

# Always a new file: one that was there before could still belong to somebody else.
function Write-New([string]$Path, [byte[]]$Bytes) {
    if (Test-Path -LiteralPath $Path) { Remove-Item -LiteralPath $Path -Force }
    $stream = New-Object IO.FileStream $Path, 'CreateNew', 'Write', 'None'
    try { $stream.Write($Bytes, 0, $Bytes.Length) } finally { $stream.Dispose() }
}

function Test-Mine($Security) {
    $owner = $Security.GetOwner([Security.Principal.SecurityIdentifier]).Value
    $owner -in $Me.Value, 'S-1-5-18', 'S-1-5-32-544'
}

# The menu entries start a file in this folder, so no other user of this computer may write there. The usual place
# is private already; a folder on another drive is often open to everybody.
function Protect-Folder {
    if ($PlanOnly) { Write-Detail "Would let only you, Windows and its administrators into $Folder"; return }
    [void](New-Item -ItemType Directory -Path $Folder -Force)
    # Drives with FAT or exFAT know no rights at all.
    $canClose = (New-Object IO.DriveInfo ([IO.Path]::GetPathRoot($Folder))).DriveFormat -in 'NTFS', 'ReFS'
    if (-not $canClose) {
        if (Read-YesNo "The folder $Folder cannot be closed to other users of this computer, so they could change the file that starts Lynewright. Go on only if nobody else uses this computer.`r`n`r`nGo on?" -Careful) { return }
        Stop-With 'Choose a folder on another drive with -Folder. Nothing was installed.'
    }
    Test-Content
    $rules = New-Object Security.AccessControl.DirectorySecurity
    $rules.SetAccessRuleProtection($true, $false)
    foreach ($who in $Me, [Security.Principal.SecurityIdentifier]'S-1-5-18', [Security.Principal.SecurityIdentifier]'S-1-5-32-544') {
        $rules.AddAccessRule((New-Object Security.AccessControl.FileSystemAccessRule $who, 'FullControl', 'ContainerInherit, ObjectInherit', 'None', 'Allow'))
    }
    try { [IO.Directory]::SetAccessControl($Folder, $rules) }
    catch [SystemException] { Stop-With "The folder $Folder could not be closed to other users of this computer. Choose another folder with -Folder." }
    # Again, now that nobody else can add something. Then every file here gets the rights of the folder and no others.
    Test-Content
    foreach ($item in Get-ChildItem -LiteralPath $Folder -Force -File) {
        if ($item.Extension -in '.new', '.part') { Remove-Item -LiteralPath $item.FullName -Force; continue }
        $plain = New-Object Security.AccessControl.FileSecurity
        $plain.SetAccessRuleProtection($false, $false)
        [IO.File]::SetAccessControl($item.FullName, $plain)
    }
}

# Only a folder that is empty or was made by this installer is used, and nothing in it may belong to another user.
function Test-Content {
    $other = 'Choose another folder with -Folder.'
    $content = @(Get-Item -LiteralPath $Folder -Force) + @(Get-ChildItem -LiteralPath $Folder -Force)
    foreach ($item in $content) {
        if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { Stop-With "$($item.FullName) is a link to another place. $other" }
        if (-not (Test-Mine $item.GetAccessControl('Owner'))) { Stop-With "$($item.FullName) belongs to another user of this computer. $other" }
    }
    if ((Read-State).id) { return }
    $strange = @($content | Select-Object -Skip 1 | Where-Object { $_.Name -notin $OwnFiles -and $_.Name -ne 'Install-Lynewright.cmd' })
    if ($strange.Count) { Stop-With "The folder $Folder is not empty: $($strange[0].Name) is in it. Choose a new folder with -Folder." }
}

function Get-WslVersion {
    if (-not (Test-Path -LiteralPath $Settings.Wsl)) { return $null }
    # Without WSL this command only prints help, or asks to press a key: hence the closed input and the time limit.
    $result = Invoke-Program -File $Settings.Wsl -Words '--version' -Quiet -Seconds 30
    if ($result.Code -eq 0 -and ($result.Lines -join "`n") -match '(\d+\.\d+\.\d+)') { [Version]$Matches[1] } else { $null }
}

function Get-Distributions {
    $result = Invoke-Program -File $Settings.Wsl -Words '--list', '--quiet' -Quiet -Seconds 60
    if ($result.Code -eq 0) { @($result.Lines | ForEach-Object { $_.Trim() } | Where-Object { $_ }) } else { @() }
}

function Get-Facts {
    $system = Get-CimInstance Win32_ComputerSystem
    $processor = Get-CimInstance Win32_Processor | Select-Object -First 1
    $drive = New-Object IO.DriveInfo ([IO.Path]::GetPathRoot($Folder))
    $architecture = if ($env:PROCESSOR_ARCHITEW6432) { $env:PROCESSOR_ARCHITEW6432 } else { $env:PROCESSOR_ARCHITECTURE }
    @{
        Build           = [Environment]::OSVersion.Version.Build
        Architecture    = $architecture
        MemoryGB        = [Math]::Round($system.TotalPhysicalMemory / 1GB, 1)
        FreeGB          = [Math]::Round($drive.AvailableFreeSpace / 1GB, 1)
        Virtualization  = [bool]($system.HypervisorPresent -or $processor.VirtualizationFirmwareEnabled -or $architecture -eq 'ARM64')
        # This service belongs to the Windows feature "Virtual Machine Platform" and appears after the restart.
        MachinePlatform = [bool](Get-Service -Name vmcompute -ErrorAction SilentlyContinue)
        Wsl             = Get-WslVersion
        Started         = (Get-CimInstance Win32_OperatingSystem).LastBootUpTime
    }
}

# From the facts to what must be done. It only thinks, so it can be tested without a computer that lacks things.
function Get-Decision($facts, $State, [bool]$Exists) {
    $stop = New-Object Collections.Generic.List[string]
    $warn = New-Object Collections.Generic.List[string]
    if ($facts.Build -lt $Settings.MinimumBuild) { $stop.Add('This Windows is too old. Windows 11, or Windows 10 version 21H2 or newer, is needed. Run Windows Update first.') }
    if ($facts.Architecture -notin 'AMD64', 'ARM64') { $stop.Add('This computer has a 32-bit processor or a 32-bit Windows. A 64-bit Windows is needed.') }
    if (-not $facts.Virtualization) {
        $stop.Add('Virtualization is switched off in the start settings (BIOS or UEFI) of this computer. It is often called "Intel Virtualization Technology", "VT-x" or "SVM Mode". Switch it on, then start this again. This page of Microsoft shows how: https://aka.ms/enablevirtualization')
    }
    if ($facts.MemoryGB -lt ($Settings.MemoryNeededGB - 0.5)) { $stop.Add("This computer has $($facts.MemoryGB) GB of memory. At least $($Settings.MemoryNeededGB) GB are needed.") }
    elseif ($facts.MemoryGB -lt ($Settings.MemoryGoodGB - 0.5)) { $warn.Add("This computer has $($facts.MemoryGB) GB of memory. It works, but $($Settings.MemoryGoodGB) GB are better, above all for apps.") }
    if (-not $Exists) {
        if ($facts.FreeGB -lt $Settings.DiskNeededGB) { $stop.Add("Only $($facts.FreeGB) GB are free on the disk. At least $($Settings.DiskNeededGB) GB are needed.") }
        elseif ($facts.FreeGB -lt $Settings.DiskGoodGB) { $warn.Add("$($facts.FreeGB) GB are free on the disk. It is enough to start, but apps need more over time.") }
    }
    $action = 'none'
    if ($null -eq $facts.Wsl) { $action = 'install-wsl' }
    elseif (-not $facts.MachinePlatform) { $action = 'install-wsl' }
    elseif ($facts.Wsl -lt $Settings.MinimumWsl) { $action = 'update-wsl' }
    if ($action -eq 'install-wsl' -and $State.restart_asked -and [DateTime]::Parse($State.restart_asked, [Globalization.CultureInfo]::InvariantCulture) -gt $facts.Started) { $action = 'restart' }
    @{ Stop = $stop.ToArray(); Warn = $warn.ToArray(); Action = $action }
}

# True only for a Linux that this installer made: the same random mark on both sides, or its disk in our folder.
function Test-Ours($State) {
    if (-not $State.id -or $State.distribution -ne $Distribution) { return $false }
    $mark = Invoke-Program -File $Settings.Wsl -Words '-d', $Distribution, '-u', 'root', '--cd', '/', '-e', 'cat', '/etc/lynewright-installer' -Quiet -Seconds 120
    if ($mark.Code -eq 0 -and $mark.Lines -contains $State.id) { return $true }
    $disk = Join-Path $Folder 'disk'
    $known = Get-ItemProperty 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Lxss\*' -ErrorAction SilentlyContinue |
        Where-Object { $_.PSObject.Properties['DistributionName'] -and $_.DistributionName -eq $Distribution }
    [bool]($known -and ($known.BasePath -replace '^\\\\\?\\', '').TrimEnd('\') -eq $disk)
}

# ---------------------------------------------------------------- the steps

function Invoke-AsAdministrator([string]$Command) {
    Write-Detail "Asking Windows for permission to run: $Command"
    if ($PlanOnly) { Write-Detail 'Would run it with administrator rights.'; return 0 }
    try { $process = Start-Process -FilePath (Join-Path $env:SystemRoot 'System32\cmd.exe') -ArgumentList '/d', '/c', $Command -Verb RunAs -PassThru }
    catch { Stop-With 'Windows needs your permission for this step, and it was not given. Start the file again and choose Yes when Windows asks.' }
    while (-not $process.HasExited) { Update-Window; Start-Sleep -Milliseconds 100 }
    $process.ExitCode
}

function Request-Restart($State) {
    $State.restart_asked = (Get-Date).ToString('s', [Globalization.CultureInfo]::InvariantCulture)
    Save-State $State
    $again = 'After the restart, start this same file again. It goes on from here.'
    if (Read-YesNo "Windows must restart once before Linux can run.`r`n`r`n$again`r`n`r`nSave your open work first. Restart now?") {
        if ($PlanOnly) { Write-Detail 'Would restart the computer and stop here. The next steps come after the restart.'; return }
        [void](Invoke-Program -File (Join-Path $env:SystemRoot 'System32\shutdown.exe') -Words '/r', '/t', '20', '/c', 'Lynewright: Windows restarts in 20 seconds. Then start the installer again.' -Quiet)
    }
    Stop-With $again
}

function Install-Wsl($Decision, $State, $Facts) {
    $wsl = Join-Path $env:SystemRoot 'System32\wsl.exe'
    switch ($Decision.Action) {
        'restart' { Request-Restart $State }
        'install-wsl' {
            if (-not (Read-YesNo "Lynewright needs WSL, the part of Windows that runs Linux. It comes from Microsoft and is free.`r`n`r`nWindows will ask for administrator permission, and the computer must restart afterwards.`r`n`r`nInstall WSL now?")) { Stop-With 'Without WSL, Lynewright cannot run on Windows. Nothing was changed.' }
            $code = Invoke-AsAdministrator "`"$wsl`" --install --no-distribution || `"$wsl`" --install --no-distribution --web-download"
            if ($code -notin 0, 3010) { Stop-With "WSL could not be installed (code $code). Please install it as Microsoft describes, then start this again: https://learn.microsoft.com/windows/wsl/install" }
            Request-Restart $State
        }
        'update-wsl' {
            if (-not (Read-YesNo "WSL on this computer is too old ($($facts.Wsl)). Update it now?`r`n`r`nWindows may ask for administrator permission. Other Linux windows on this computer will be closed, so save your work there first.")) { Stop-With 'WSL was not updated. Nothing was changed.' }
            $code = Invoke-AsAdministrator "`"$wsl`" --update || `"$wsl`" --update --web-download"
            if ($PlanOnly) { return }
            $now = Get-WslVersion
            if ($code -ne 0 -or $null -eq $now -or $now -lt $Settings.MinimumWsl) { Stop-With 'WSL could not be updated. Run Windows Update, restart the computer, then start this again.' }
        }
    }
}

# Downloads with a line of progress every few seconds. The copy is only used when its checksum is right.
function Save-Download([string]$Address, [string]$Target, [string]$Sha256) {
    if ($Address -notmatch '^(https|file)://') { Stop-With "This address is not safe: $Address" }
    if ((Test-Path -LiteralPath $Target) -and (Get-FileHash -LiteralPath $Target -Algorithm SHA256).Hash -eq $Sha256) { return }
    if (Test-Path -LiteralPath "$Target.part") { Remove-Item -LiteralPath "$Target.part" -Force }
    $client = New-Object Net.WebClient
    $task = $client.DownloadFileTaskAsync($Address, "$Target.part")
    try {
        $watch = [Diagnostics.Stopwatch]::StartNew()
        while (-not $task.IsCompleted) {
            Update-Window
            Start-Sleep -Milliseconds 100
            if ($watch.Elapsed.TotalSeconds -ge 5 -and (Test-Path -LiteralPath "$Target.part")) {
                Write-Detail ('{0:N0} MB downloaded' -f ((Get-Item -LiteralPath "$Target.part").Length / 1MB)); $watch.Restart()
            }
        }
        if ($task.IsFaulted) { Stop-With "The download from $(([Uri]$Address).Host) did not work. Check the internet connection, then start this again." }
    } finally { if (-not $task.IsCompleted) { $client.CancelAsync() }; $client.Dispose() }
    Write-Detail 'Checking the download'
    if ((Get-FileHash -LiteralPath "$Target.part" -Algorithm SHA256).Hash -ne $Sha256) {
        Remove-Item -LiteralPath "$Target.part" -Force
        Stop-With 'The downloaded file is damaged or was changed on the way, so it was thrown away. Start this again.'
    }
    Move-Item -LiteralPath "$Target.part" -Destination $Target -Force
}

function Get-Image([string]$Architecture) {
    $client = New-Object Net.WebClient
    $client.Encoding = [Text.Encoding]::UTF8
    try { $list = $client.DownloadString($Settings.ImageList) | ConvertFrom-Json } catch { Stop-With 'The list of Linux versions from Microsoft could not be read. Check the internet connection, then start this again.' } finally { $client.Dispose() }
    $found = @($list.ModernDistributions.Ubuntu | Where-Object { $_.Name -eq $Settings.ImageName })
    if (-not $found.Count) { Stop-With "$($Settings.ImageName) is no longer in the list of Microsoft. Download the newest version of this installer." }
    if ($Architecture -eq 'ARM64') { $found[0].Arm64Url } else { $found[0].Amd64Url }
}

# One small text file. It gives back nothing when it cannot be read.
function Get-Text([string]$Address) {
    if ($Address -notmatch '^(https|file)://') { Stop-With "This address is not safe: $Address" }
    $client = New-Object Net.WebClient
    try { $bytes = $client.DownloadData($Address) } catch [Net.WebException] { return $null } finally { $client.Dispose() }
    if ($bytes.Length -gt 2MB) { return $null }
    , $bytes
}

# The name of the newest release. Its page on GitHub sends the reader on to an address that ends with it.
function Get-Newest {
    $request = [Net.WebRequest]::Create($Settings.Newest)
    $request.AllowAutoRedirect = $false; $request.Timeout = 30000
    $to = ''
    try { $answer = $request.GetResponse(); $to = [string]$answer.Headers['Location']; $answer.Close() } catch [Net.WebException] { Write-Detail $_.Exception.Message }
    if ($to -notmatch '/releases/tag/(v[0-9][A-Za-z0-9._-]{0,60})$') { Stop-With 'The newest version of Lynewright could not be found. Check the internet connection, then start this again. Nothing was changed.' }
    $Matches[1]
}

# Which version is installed. A wish given with -Ref always counts. Without one, a file from a release installs that
# release, and later updates go to the newest release; a file from the branch main stays with main.
function Select-Ref($State) {
    $Ui.Follows = if ($Ref) { switch -Regex ($Ref) { '^v[0-9]' { 'release'; break } '^([0-9a-f]{40}|[0-9a-f]{64})$' { 'main'; break } default { $Ref } } }
        elseif ($State.follows) { $State.follows } elseif ($Released) { 'release' } else { 'main' }
    $Ui.Ref = if ($Ref) { $Ref } elseif ($Ui.Follows -ne 'release') { $Ui.Follows }
        elseif ($Do -eq 'Install' -and -not $State.finished -and $Released) { $Released } elseif ($PlanOnly) { 'the newest release' } else { Get-Newest }
    Write-Detail "Version: $($Ui.Ref)"
}

function New-Linux($State, $facts) {
    if ($PlanOnly) {
        Write-Detail "Would download $($Settings.ImageName) (about 400 MB) and check it with the checksum from Microsoft's list"
        Write-Detail "Would run: wsl --import $Distribution `"$(Join-Path $Folder 'disk')`" (download) --version 2"
        return
    }
    $image = Get-Image $facts.Architecture
    Write-Detail "Downloading $($Settings.ImageName) from $(([Uri]$image.Url).Host) (about 400 MB)"
    $file = Join-Path $Folder 'ubuntu.download'
    Save-Download $image.Url $file ($image.Sha256 -replace '^0x', '')
    $State.id = [Guid]::NewGuid().ToString('N')
    $State.distribution = $Distribution
    Save-State $State
    Write-Detail 'Setting up Linux. This takes a minute or two'
    $result = Invoke-Program -File $Settings.Wsl -Words '--import', $Distribution, (Join-Path $Folder 'disk'), $file, '--version', '2'
    if ($result.Code -ne 0) {
        $advice = Get-WslAdvice $result.Lines
        if (-not $advice) { $advice = "Windows could not set up Linux. The details are in $(Join-Path $Folder 'install.log')." }
        Stop-With $advice
    }
    Remove-Item -LiteralPath $file -Force
}

function Write-Steps {
    $text = $LinuxSteps.Replace("`r`n", "`n").TrimEnd() + "`n"
    # Where Windows uses UTF-8 everywhere, it puts three bytes of its own in front of what a program reads. They land in
    # an empty first line, and that line is thrown away.
    [void](Invoke-Linux -User root -Words 'sh', '-c', "mkdir -p $(Split-Path $Steps -Parent | ForEach-Object { $_.Replace('\', '/') }) && tail -n +2 > $Steps.new && mv $Steps.new $Steps" -InputText "`n$text" -Quiet)
}

# Stops only the Linux of Lynewright. Others go on.
function Stop-Linux {
    if ($PlanOnly) { Write-Detail "Would run: wsl --terminate $Distribution"; return }
    [void](Invoke-Program -File $Settings.Wsl -Words '--terminate', $Distribution -Quiet)
}

# WSL ends a Linux when no program is connected to it. One quiet program without a window keeps it alive.
function Start-Keeper {
    if ($PlanOnly) { Write-Detail "Would start a quiet program that keeps `"$Distribution`" running without a window"; return }
    $words = Join-Arguments @('-d', $Distribution, '-u', 'lynewright', '--cd', '/', '-e', 'bash', $Steps, 'keep')
    Start-Process -FilePath $Settings.Wsl -ArgumentList $words -WindowStyle Hidden -WorkingDirectory $env:SystemRoot
}

function New-Shortcut([string]$File, [string]$Words, [string]$About) {
    $shell = New-Object -ComObject WScript.Shell
    $link = $shell.CreateShortcut($File)
    $link.TargetPath = Join-Path $Folder 'Lynewright.cmd'
    $link.Arguments = $Words
    $link.Description = $About
    $link.WorkingDirectory = $env:SystemRoot
    $link.WindowStyle = 7
    $link.IconLocation = (Join-Path $env:SystemRoot 'System32\shell32.dll') + ',13'
    $link.Save()
}

function Add-Menu([bool]$AtSignIn) {
    if ($PlanOnly) {
        foreach ($entry in $MenuEntries) { Write-Detail "Would add to the Start menu: $($entry.Name)" }
        if ($AtSignIn) { Write-Detail 'Would start Lynewright when you sign in to Windows' }
        return
    }
    $target = Join-Path $Folder 'Lynewright.cmd'
    if ($Ui.Self -and $Ui.Self -ne $target) { Copy-Item -LiteralPath $Self -Destination $target -Force }
    [void](New-Item -ItemType Directory -Path $Settings.Menu -Force)
    foreach ($entry in $MenuEntries) { New-Shortcut (Join-Path $Settings.Menu "$($entry.Name).lnk") "-Do $($entry.Do)" $entry.About }
    if ($AtSignIn) { New-Shortcut $StartupLink '-Do Open -Console -StartWithWindows' 'Starts Lynewright without opening the browser' }
}

# The address that answers from Windows. "localhost" first, because apps open under names that end with it.
function Get-Address([int]$OnPort) {
    foreach ($name in 'localhost', '127.0.0.1') {
        for ($try = 0; $try -lt 5; $try++) {
            try {
                $request = [Net.WebRequest]::Create("http://${name}:$OnPort/health")
                $request.Proxy = $null; $request.Timeout = 5000
                $request.GetResponse().Close()
                return "http://${name}:$OnPort"
            } catch [Net.WebException] { Update-Window; Start-Sleep -Milliseconds 500 }
        }
    }
    Stop-With "Lynewright runs inside Linux, but Windows cannot reach it on port $OnPort. A security program or a VPN may block it. Restart the computer and try again."
}

function Find-Port([int]$From) {
    if ($PlanOnly) { Write-Detail "Would look for a free port from $From on"; return $From }
    $used = [Net.NetworkInformation.IPGlobalProperties]::GetIPGlobalProperties().GetActiveTcpListeners() | ForEach-Object { $_.Port } | Sort-Object -Unique
    [int](Get-Answer (Invoke-Step lynewright 'free-port' @("port=$From", "busy=$($used -join ',')") -Quiet) 'PORT')
}

function Test-Email([string]$Text) { $Text -match '^[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}$' }

# The first page: what will happen, the sign-in email, and starting with Windows.
function Read-Wishes([string[]]$Warnings) {
    $wishes = @{ Email = $Email; AtSignIn = [bool]$StartWithWindows }
    if (-not $wishes.Email) { $wishes.Email = 'admin@example.com' }
    $about = "This sets up Lynewright on this computer. It gets its own small Linux, called `"$Distribution`", in $Folder. Other programs, files and Linux systems are not changed. It needs about 10 GB and 15 to 40 minutes, depending on the internet connection."
    if ($Warnings.Count) { $about += "`r`n`r`nPlease note: " + ($Warnings -join ' ') }
    if ($PlanOnly -or $Yes) { Write-Detail $about; return $wishes }
    if (-not $Ui.Form) {
        [Console]::WriteLine("`r`n$about")
        if (-not (Read-YesNo 'Go on?')) { Stop-With 'Nothing was changed.' }
        if (-not $Email) {
            do { $text = (Read-Host "Email to sign in with (press Enter for $($wishes.Email))").Trim(); if (-not $text) { $text = $wishes.Email } } until (Test-Email $text)
            $wishes.Email = $text
        }
        if (-not $StartWithWindows) { $wishes.AtSignIn = Read-YesNo 'Start Lynewright each time you sign in to Windows?' }
        return $wishes
    }
    $form = New-Form 'Lynewright' 560 380
    [void](New-Label $form 'Install Lynewright' 20 16 520 32 14)
    [void](New-Label $form $about 22 56 516 150)
    [void](New-Label $form 'Email to sign in with. Nothing is sent to it, and you can change it later.' 22 214 516)
    $box = New-Object Windows.Forms.TextBox -Property @{ Left = 24; Top = 238; Width = 380; Text = $wishes.Email; Font = (New-Object Drawing.Font 'Segoe UI', 10) }
    $form.Controls.Add($box)
    $tick = New-Object Windows.Forms.CheckBox -Property @{ Left = 24; Top = 276; Width = 510; Height = 24; Text = 'Start Lynewright each time I sign in to Windows'; Checked = $true; Font = (New-Object Drawing.Font 'Segoe UI', 9.5) }
    $form.Controls.Add($tick)
    $go = New-Button $form 'Install' 330 332 100 { if (Test-Email $box.Text.Trim()) { $form.DialogResult = 'OK' } else { [void][Windows.Forms.MessageBox]::Show($form, 'This does not look like an email address.', 'Lynewright') } }
    $no = New-Button $form 'Cancel' 440 332 100 { $form.DialogResult = 'Cancel' }
    $form.AcceptButton = $go; $form.CancelButton = $no
    $answer = $form.ShowDialog($Ui.Form)
    $wishes.Email = $box.Text.Trim(); $wishes.AtSignIn = $tick.Checked
    $form.Dispose()
    if ($answer -ne 'OK') { Stop-With 'Nothing was changed.' }
    $wishes
}

# The last page. The password is shown here once and is never written to the log.
function Show-Finish([string]$Address, [string]$SignIn, [string]$Password, [string]$Note) {
    if (-not $Ui.Form -or $PlanOnly -or $Yes) {
        [Console]::WriteLine("`r`nLynewright is ready.`r`n  Address:   $Address`r`n  Email:     $SignIn`r`n  Password:  $Password`r`nWrite the password down: it is shown only now. You can change it under Account.")
        if ($Note) { [Console]::WriteLine("`r`n$Note") }
        if (-not $Yes -and -not $PlanOnly) { Start-Process $Address }
        return
    }
    $form = New-FinishForm $Address $SignIn $Password $Note
    Close-Window
    [void]$form.ShowDialog()
    $form.Dispose()
}

function New-FinishForm([string]$Address, [string]$SignIn, [string]$Password, [string]$Note) {
    $form = New-Form 'Lynewright is ready' 560 340
    [void](New-Label $form 'Lynewright is ready' 20 16 520 32 14)
    $top = 64
    foreach ($row in @('Address', $Address), @('Email', $SignIn), @('Password', $Password)) {
        [void](New-Label $form $row[0] 22 ($top + 4) 80)
        $box = New-Object Windows.Forms.TextBox -Property @{ Left = 104; Top = $top; Width = 330; Text = $row[1]; ReadOnly = $true; Font = (New-Object Drawing.Font 'Consolas', 10.5); BackColor = [Drawing.Color]::WhiteSmoke; TabStop = $false }
        $form.Controls.Add($box)
        $copy = New-Button $form 'Copy' 444 ($top - 2) 90 { [Windows.Forms.Clipboard]::SetText($this.Tag); $this.Text = 'Copied' }
        $copy.Tag = $row[1]
        $top += 40
    }
    [void](New-Label $form ('Write the password down: it is shown only now. You can change it in Lynewright under Account. ' + $Note) 22 192 516 90)
    $open = New-Button $form 'Open Lynewright' 288 292 146 { Start-Process $this.Tag }
    $open.Tag = $Address
    $form.AcceptButton = $open
    [void](New-Button $form 'Close' 444 292 90 { $this.FindForm().Close() })
    $form
}

# ---------------------------------------------------------------- what the menu entries do

function Assert-Installed($State) {
    if ($PlanOnly) { return }
    if (-not $State.id -or (Get-Distributions) -notcontains $Distribution) { Stop-With 'Lynewright is not installed here. Start the installer first.' }
}

function Install-Lynewright {
    Open-Window 'Installing Lynewright' 'Look at this computer', 'Linux for Windows (WSL)', 'A small Linux for Lynewright', 'Programs inside it', 'Lynewright', 'The part that runs apps', 'Start menu'
    Set-Progress 0
    Write-Step 'Looking at this computer'
    $state = Read-State
    $facts = Get-Facts
    $names = if ($facts.Wsl) { @(Get-Distributions) } else { @() }
    $exists = $names -contains $Distribution
    $decision = Get-Decision $facts $state $exists
    Write-Detail "Windows build:        $($facts.Build), $($facts.Architecture)"
    Write-Detail "Memory:               $($facts.MemoryGB) GB"
    Write-Detail "Free disk space:      $($facts.FreeGB) GB"
    Write-Detail "Virtualization:       $(if ($facts.Virtualization) { 'on' } else { 'off' })"
    Write-Detail "Linux for Windows:    $(if ($facts.Wsl) { "WSL $($facts.Wsl)" } else { 'not installed' })"
    Write-Detail "Linux `"$Distribution`":   $(if ($exists) { 'is there' } else { 'not there yet' })"
    if ($decision.Stop.Count) { Stop-With ($decision.Stop -join "`r`n`r`n") }
    if ($exists -and -not (Test-Ours $state)) {
        Stop-With "There is already a Linux called `"$Distribution`" on this computer, and this installer did not make it. It was not touched. Choose another name: Install-Lynewright.cmd -Distribution Lynewright2 -Folder `"$Folder 2`""
    }
    $wishes = if ($state.finished) { @{ Email = ''; AtSignIn = (Test-Path -LiteralPath $StartupLink) } } else { Read-Wishes $decision.Warn }
    if ($wishes.Email -and -not (Test-Email $wishes.Email)) { Stop-With 'This does not look like an email address.' }
    Protect-Folder
    Select-Ref $state

    Set-Progress 1
    Write-Step 'Linux for Windows (WSL)'
    if ($decision.Action -eq 'none') { Write-Detail "WSL $($facts.Wsl) is there" } else { Install-Wsl $decision $state $facts }

    Set-Progress 2
    Write-Step 'A small Linux for Lynewright'
    if ($exists) { Write-Detail 'It is there already' } else { New-Linux $state $facts }
    Write-Steps

    Set-Progress 3
    Write-Step 'Programs inside it'
    [void](Invoke-Step root 'packages')
    [void](Invoke-Step root 'system' @("id=$($state.id)"))
    # The new settings of this Linux count from its next start.
    if (-not $state.finished) { Stop-Linux }
    Start-Keeper
    [void](Invoke-Step lynewright 'ready')

    Set-Progress 4
    Write-Step 'Lynewright. The first time this takes 10 to 30 minutes'
    $values = @("ref=$($Ui.Ref)")
    if ($Settings.Repository) { $values += "repo=$($Settings.Repository)" }
    if ($Settings.Script) { $values += "script=$($Settings.Script)" }
    if (-not $state.port) { $state.port = Find-Port $Port; Save-State $state }
    $values += "port=$($state.port)", "email=$($wishes.Email)"
    [void](Invoke-Step lynewright 'install' $values)
    $state.port = [int]('0' + (Get-Answer (Invoke-Step lynewright 'start' -Quiet) 'PORT'))

    Set-Progress 5
    $note = Connect-Apps

    Set-Progress 6
    Write-Step 'Start menu'
    Add-Menu $wishes.AtSignIn
    $first = -not $state.finished
    if ($PlanOnly) { Write-Step 'This was only the plan. Nothing was changed.'; return }
    $address = Get-Address $state.port
    $state.finished = $true
    $state.follows = $Ui.Follows
    Save-State $state
    Set-Progress 7
    Write-Step 'Lynewright is ready'
    if ($first) {
        $login = Invoke-Step lynewright 'login' -Quiet
        $password = Get-Answer $login 'PASSWORD'
        $Secrets.Add($password)
        Show-Finish $address (Get-Answer $login 'EMAIL') $password $note
    } else {
        Show-Text "Lynewright is ready at $address. Your password did not change. $note"
    }
}

# Lynewright itself works without this part, so a problem here becomes a note and does not stop the rest.
function Connect-Apps {
    if ($NoApps) { return '' }
    Write-Step 'The part that runs apps'
    $values = @(); if (-not $PlanOnly) { $values = @("port=$(Find-Port $AppPort)") }
    $result = Invoke-Step lynewright 'apps' $values -MayFail
    if ($PlanOnly) { return '' }
    $said = @($result.Lines | Where-Object { $_ -like 'PROBLEM: *' })
    $text = if ($said.Count) { $said[-1].Substring(9) } else { Get-Answer $result 'APPS' }
    if ($text -eq 'ready') { return '' }
    if (-not $text) { $text = 'The part that runs apps is not ready.' }
    "Apps cannot run yet: $text"
}

function Open-Lynewright {
    $state = Read-State
    Assert-Installed $state
    Open-Window 'Starting Lynewright' 'Start', 'Open the browser'
    Set-Progress 0
    Write-Step 'Starting Lynewright'
    Start-Keeper
    $onPort = Get-Answer (Invoke-Step lynewright 'start' -Quiet) 'PORT'
    Set-Progress 1
    if ($PlanOnly) { Write-Detail 'Would open the browser'; return }
    $address = Get-Address ([int]$onPort)
    if (-not $StartWithWindows) { Start-Process $address }
}

function Stop-Lynewright {
    $state = Read-State
    Assert-Installed $state
    if (-not $PlanOnly -and -not (Test-Ours $state)) { Stop-With "The Linux called `"$Distribution`" was not made by this installer, so it was not touched." }
    Open-Window 'Stopping Lynewright' 'Stop Lynewright and its apps', 'Free the memory'
    Set-Progress 0
    Write-Step 'Stopping Lynewright and its apps'
    [void](Invoke-Step lynewright 'stop' -MayFail)
    Set-Progress 1
    Stop-Linux
    Show-Text 'Lynewright is stopped. Lines and apps do not run until you start it again.'
}

function Update-Lynewright {
    $state = Read-State
    Assert-Installed $state
    if (-not $PlanOnly -and -not (Test-Ours $state)) { Stop-With "The Linux called `"$Distribution`" was not made by this installer, so it was not touched." }
    if (-not (Read-YesNo 'Get the newest version of Lynewright? Your lines, runs and files stay. It takes 5 to 30 minutes, and Lynewright pauses for a moment at the end.')) { return }
    Open-Window 'Updating Lynewright' 'Programs inside Linux', 'Lynewright', 'The part that runs apps', 'Start menu'
    Set-Progress 0
    Write-Step 'Programs inside Linux'
    Protect-Folder
    Select-Ref $state
    Start-Keeper
    Write-Steps
    [void](Invoke-Step root 'packages')
    Set-Progress 1
    Write-Step 'Lynewright'
    $values = @("ref=$($Ui.Ref)")
    if ($Settings.Repository) { $values += "repo=$($Settings.Repository)" }
    if ($Settings.Script) { $values += "script=$($Settings.Script)" }
    [void](Invoke-Step lynewright 'install' $values)
    [void](Invoke-Step lynewright 'start' -Quiet)
    $state.follows = $Ui.Follows
    Save-State $state
    Set-Progress 2
    $note = Connect-Apps
    Set-Progress 3
    Write-Step 'Start menu'
    Update-Self
    Add-Menu (Test-Path -LiteralPath $StartupLink)
    Set-Progress 4
    if (-not $PlanOnly) { Show-Text "Lynewright is up to date. $note" }
}

# The menu entries use a copy of this file. Windows gets the new one itself, from the same version of Lynewright, and
# never takes it from the Linux: what runs in there must not decide what runs on Windows.
function Update-Self {
    if ($PlanOnly) { Write-Detail 'Would download the new copy of this file and check it with the checksum of the same version'; return }
    $place = $Settings.Files -f $Ui.Ref
    $keep = 'The Start menu keeps the file that it has: the new one could not be downloaded or its checksum is wrong. Lynewright itself is updated.'
    $sums = Get-Text "$place/SHA256SUMS"
    $new = Get-Text "$place/windows/Install-Lynewright.cmd"
    if ($null -eq $sums -or $null -eq $new) { Write-Detail $keep; return }
    $target = Join-Path $Folder 'Lynewright.cmd'
    Write-New "$target.new" $new
    $sum = (Get-FileHash -LiteralPath "$target.new" -Algorithm SHA256).Hash
    $text = [Text.Encoding]::ASCII.GetString($new)
    $right = [Text.Encoding]::ASCII.GetString($sums) -match "(?im)^$sum [ *]windows/Install-Lynewright\.cmd\r?$"
    if (-not $right -or -not $text.StartsWith('<# : Lynewright for Windows') -or -not $text.TrimEnd().EndsWith('# End of Lynewright for Windows')) {
        Remove-Item -LiteralPath "$target.new" -Force
        Write-Detail $keep
        return
    }
    Move-Item -LiteralPath "$target.new" -Destination $target -Force
    $Ui.Self = $target
}

function Remove-Lynewright {
    $state = Read-State
    $there = (Get-WslVersion) -and ((Get-Distributions) -contains $Distribution)
    if ($there -and -not $PlanOnly -and -not (Test-Ours $state)) { Stop-With "The Linux called `"$Distribution`" was not made by this installer, so it was not touched." }
    if (-not $there -and -not $state.id -and -not $PlanOnly) { Stop-With 'Lynewright is not installed here.' }
    Open-Window 'Removing Lynewright' 'Lynewright and its Linux', 'Start menu and folder'
    $text = "Remove Lynewright from this computer?`r`n`r`nThis deletes its Linux `"$Distribution`" with all lines, runs, files and apps in it. This cannot be undone.`r`n`r`nWSL and other Linux systems stay as they are."
    if (-not (Read-YesNo $text -Careful)) { Close-Window; return }
    Set-Progress 0
    Write-Step 'Removing Lynewright and its Linux'
    if ($PlanOnly) { Write-Detail "Would run: wsl --unregister $Distribution" }
    elseif ($there) {
        $result = Invoke-Program -File $Settings.Wsl -Words '--unregister', $Distribution
        if ($result.Code -ne 0) { Stop-With 'Windows could not remove this Linux. Restart the computer, then try again.' }
    }
    Set-Progress 1
    Write-Step 'Removing the Start menu entries and the folder'
    $files = @($MenuEntries | ForEach-Object { Join-Path $Settings.Menu "$($_.Name).lnk" }) + $StartupLink +
        @($OwnFiles | ForEach-Object { Join-Path $Folder $_ })
    if ($PlanOnly) { foreach ($file in $files) { if (Test-Path -LiteralPath $file) { Write-Detail "Would delete: $file" } }; return }
    # Only names that this installer writes, and folders only when nothing else is in them.
    foreach ($file in $files) { if (Test-Path -LiteralPath $file) { Remove-Item -LiteralPath $file -Force } }
    # 9 tells the first lines of this file that it is gone, so that they do not look for it.
    if ($Self -eq (Join-Path $Folder 'Lynewright.cmd')) { $Ui.EndCode = 9 }
    foreach ($place in (Join-Path $Folder 'disk'), $Folder, $Settings.Menu) {
        if ((Test-Path -LiteralPath $place) -and -not @(Get-ChildItem -LiteralPath $place -Force).Count) { Remove-Item -LiteralPath $place -Force }
    }
    Show-Text 'Lynewright is removed. WSL, the Linux part of Windows, is still there. If you do not use it for anything else, you can remove it under Settings > Apps.'
}

function Start-Lynewright {
    if ($Distribution -notmatch '^[A-Za-z][A-Za-z0-9._-]{0,60}$') { Stop-With 'The name of the Linux may have letters, digits, dots and dashes.' }
    if ($Ref -and $Ref -notmatch '^[A-Za-z0-9][A-Za-z0-9._/-]{0,100}$') { Stop-With 'The version (-Ref) has letters that are not allowed.' }
    switch ($Do) {
        'Install' { Install-Lynewright }
        'Open' { Open-Lynewright }
        'Stop' { Stop-Lynewright }
        'Update' { Update-Lynewright }
        'Remove' { Remove-Lynewright }
    }
}

# Tests load the functions and stop here.
if ($env:LYNEWRIGHT_INSTALL_LOAD_ONLY) { return }

try {
    $saved = Read-State
    if ($saved.distribution -and -not $NameGiven) { $Distribution = $saved.distribution }
    Start-Lynewright
}
catch {
    $Ui.EndCode = 1
    $known = $_.Exception -is [LynewrightProblem]
    $text = if ($known) { $_.Exception.Message } else { "Something went wrong that this installer did not expect.`r`n`r`n$($_.Exception.Message)`r`n`r`nHelp: $($Settings.HelpPage)" }
    [void](Write-Log "STOPPED: $text")
    if (-not $known) { [void](Write-Log $_.ScriptStackTrace) }
    $Ui.Stopped = $false
    Show-Text $text 'Warning'
    if (-not $Ui.Form -and -not $PlanOnly -and -not $Yes -and -not $StartWithWindows) { [void](Read-Host 'Press Enter to close') }
} finally { Close-Window }
exit $Ui.EndCode
# End of Lynewright for Windows

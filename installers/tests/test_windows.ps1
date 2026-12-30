# Tests of installers/windows/Install-Lynewright.cmd with a stand-in for WSL. Windows PowerShell 5.1:
#   powershell -NoProfile -ExecutionPolicy Bypass -File installers\tests\test_windows.ps1
# They install nothing: WSL is replaced, and the folder, the menu and the downloads are temporary.
$ErrorActionPreference = 'Stop'
$file = Join-Path (Split-Path $PSScriptRoot -Parent) 'windows\Install-Lynewright.cmd'
$root = Join-Path ([IO.Path]::GetTempPath()) ('lynewright test ' + [Guid]::NewGuid().ToString('N').Substring(0, 8))
$fake = Join-Path $root 'fake'
$folder = Join-Path $root 'folder'
$menu = Join-Path $root 'menu'
$startup = Join-Path $root 'startup'
[void](New-Item -ItemType Directory -Path $fake, $startup)
$script:Failed = 0; $script:Passed = 0
function Check($Good, [string]$What) {
    if ($Good) { $script:Passed++ } else { $script:Failed++; Write-Host "FAILED: $What" -ForegroundColor Red }
}
function Get-Calls { @(if (Test-Path "$fake\calls.txt") { Get-Content "$fake\calls.txt" }) }
function Clear-Calls { Remove-Item "$fake\calls.txt" -ErrorAction SilentlyContinue }
# What the download of one version has: the Windows file, and its checksum or a wrong one.
function Publish-Version([string]$Name, [string]$Content, [string]$Sum = '') {
    [void](New-Item -ItemType Directory -Path "$fake\files\$Name\windows" -Force)
    [IO.File]::WriteAllText("$fake\files\$Name\windows\Install-Lynewright.cmd", $Content)
    if (-not $Sum) { $Sum = (Get-FileHash "$fake\files\$Name\windows\Install-Lynewright.cmd").Hash.ToLower() }
    [IO.File]::WriteAllText("$fake\files\$Name\SHA256SUMS", "$Sum  windows/Install-Lynewright.cmd`n$('0' * 64)  macos/Install-Lynewright.command`n")
}
# Starts the file the way a double-click does, through cmd.exe.
function Start-File([string]$Words, [string]$Path = $file, [string]$In = $folder) {
    if ($In) { $Words = "-Folder `"$In`" $Words" }
    $start = New-Object Diagnostics.ProcessStartInfo -Property @{
        FileName = 'cmd.exe'; Arguments = "/d /s /c `"`"$Path`" -Console $Words 2>&1`""
        UseShellExecute = $false; RedirectStandardOutput = $true; RedirectStandardInput = $true
    }
    $process = [Diagnostics.Process]::Start($start)
    $process.StandardInput.Close()
    $script:Output = $process.StandardOutput.ReadToEnd()
    $process.WaitForExit()
    $script:Code = $process.ExitCode
}

# ---- the file itself
$bytes = [IO.File]::ReadAllBytes($file)
$text = [Text.Encoding]::ASCII.GetString($bytes)
Check (-not @($bytes | Where-Object { $_ -gt 126 }).Count) 'only plain letters, so that no code page can break it'
Check (([regex]::Matches($text, "`n").Count) -eq ([regex]::Matches($text, "`r`n").Count)) 'every line ends the Windows way'
$tokens = $null; $errors = $null
[void][Management.Automation.Language.Parser]::ParseInput($text, [ref]$tokens, [ref]$errors)
Check (-not $errors.Count) "PowerShell can read it: $($errors | Select-Object -First 1)"
$old = $null
[void][Management.Automation.PSParser]::Tokenize($text, [ref]$old)
Check (-not $old.Count) 'the older parser can read it too'
Check ($text.Contains('"/api/apps/helpers", {"name": "This computer", "all_projects": True}')) 'it connects this computer for all projects'
Check ($text.EndsWith("# End of Lynewright for Windows`r`n")) 'it ends with its mark'

# From here on it is the file of the branch main, also in the commit of a release.
Check ($text -match "(?m)^\`$Released = '(v[0-9][A-Za-z0-9._-]*)?'\r?$") 'its version is empty or a release'
$text = $text -replace "(?m)^\`$Released = '[^']*'", "`$Released = ''"
$file = Join-Path $root 'Install-Lynewright.cmd'
[IO.File]::WriteAllText($file, $text)

# ---- a small list of Linux versions with a small download
[IO.File]::WriteAllText("$fake\linux.wsl", 'not a real Linux')
$sum = (Get-FileHash "$fake\linux.wsl").Hash
function Write-List([string]$Sum) {
    $one = @{ Url = ([Uri]"$fake\linux.wsl").AbsoluteUri; Sha256 = $Sum }
    @{ ModernDistributions = @{ Ubuntu = @(@{ Name = 'Ubuntu-24.04'; Amd64Url = $one; Arm64Url = $one }) } } | ConvertTo-Json -Depth 6 | Set-Content "$fake\list.json" -Encoding UTF8
}
Write-List $sum

# ---- a tiny web server that says that Lynewright is healthy
$probe = New-Object Net.Sockets.TcpListener ([Net.IPAddress]::Loopback, 0); $probe.Start(); $port = $probe.LocalEndpoint.Port; $probe.Stop()
$web = [PowerShell]::Create().AddScript({
    param($Port)
    $server = New-Object Net.Sockets.TcpListener ([Net.IPAddress]::Loopback, $Port); $server.Start()
    while ($true) {
        if (-not $server.Pending()) { Start-Sleep -Milliseconds 20; continue }
        $client = $server.AcceptTcpClient(); $stream = $client.GetStream()
        $asked = New-Object byte[] 4096; $length = $stream.Read($asked, 0, 4096)
        $answer = "HTTP/1.1 200 OK`r`nContent-Length: 2`r`nConnection: close`r`n`r`nok"
        if ([Text.Encoding]::ASCII.GetString($asked, 0, $length).StartsWith('GET /newest ')) {
            $answer = "HTTP/1.1 302 Found`r`nLocation: https://example.com/releases/tag/v9.1.0`r`nContent-Length: 0`r`nConnection: close`r`n`r`n"
        }
        $answer = [Text.Encoding]::ASCII.GetBytes($answer)
        $stream.Write($answer, 0, $answer.Length); $client.Close()
    }
}).AddArgument($port)
[void]$web.BeginInvoke()

$env:LYNEWRIGHT_INSTALL_WSL = Join-Path $PSScriptRoot 'fake_wsl.cmd'
$env:LYNEWRIGHT_INSTALL_IMAGE_LIST = ([Uri]"$fake\list.json").AbsoluteUri
$env:LYNEWRIGHT_INSTALL_MENU = $menu
$env:LYNEWRIGHT_INSTALL_STARTUP = $startup
$env:LYNEWRIGHT_INSTALL_NEWEST = "http://127.0.0.1:$port/newest"
$env:LYNEWRIGHT_INSTALL_FILES = ([Uri]"$fake\files").AbsoluteUri + '/{0}'
$env:LYNEWRIGHT_FAKE = $fake
$env:LYNEWRIGHT_FAKE_PORT = "$port"
$env:LYNEWRIGHT_FAKE_VERSION = '2.6.3'

try {
    # ---- only the plan
    Start-File '-PlanOnly'
    Check ($Code -eq 0) "the plan ends well: $Output"
    Check ($Output -match 'Nothing was changed') 'the plan says that nothing was changed'
    Check (-not (Test-Path $folder) -and -not (Test-Path $menu)) 'the plan makes no folder and no menu'
    Check (-not @(Get-Calls | Where-Object { $_ -notmatch '^--(version|list)' }).Count) 'the plan only asks WSL questions'
    Start-File '-WhatIf'
    Check ($Code -eq 0 -and $Output -match 'Nothing was changed') '-WhatIf is the same as -PlanOnly'

    # ---- a Linux with this name that somebody else made
    Set-Content "$fake\names.txt" 'Ubuntu', 'Lynewright'
    Clear-Calls
    foreach ($do in 'Install', 'Remove') {
        Start-File "-Yes -Do $do"
        Check ($Code -eq 1 -and $Output -match 'not touched') "$do leaves a foreign Linux alone: $Output"
    }
    Check (-not @(Get-Calls | Where-Object { $_ -match 'unregister|terminate|import|steps' }).Count) 'nothing was sent to the foreign Linux'
    Set-Content "$fake\names.txt" 'Ubuntu'

    # ---- a damaged download, and a computer that cannot start Linux
    Write-List ('0' * 64)
    Start-File '-Yes'
    Check ($Code -eq 1 -and $Output -match 'damaged' -and (Get-Content "$fake\names.txt") -notcontains 'Lynewright') 'a wrong checksum stops it'
    Write-List $sum
    $env:LYNEWRIGHT_FAKE_IMPORT_FAILS = '1'
    Start-File '-Yes'
    Check ($Code -eq 1 -and $Output -match 'virtualization') 'the error number of WSL becomes advice'
    $env:LYNEWRIGHT_FAKE_IMPORT_FAILS = ''

    # ---- it stops in the middle and goes on the next time
    $env:LYNEWRIGHT_FAKE_INSTALL_FAILS = '1'
    Start-File '-Yes'
    Check ($Code -eq 1 -and $Output -match 'The setup of Lynewright stopped') 'a problem inside Linux is shown in its own words'
    $env:LYNEWRIGHT_FAKE_INSTALL_FAILS = ''
    $env:LYNEWRIGHT_FAKE_BUSY = '1'
    Clear-Calls
    Start-File '-Yes -StartWithWindows'
    Check ($Code -eq 0) "the second start finishes: $Output"
    Check (-not @(Get-Calls | Where-Object { $_ -match '^--import' }).Count) 'the second start keeps the Linux that is there'
    Check ($Output -match 'Trying again') 'a WSL that does not answer once is asked again'
    Check ($Output -match 'fake-password-123' -and $Output -match "http://localhost:$port") "the address and the password are shown: $Output"
    # It is started without waiting for it, so it may need a moment to write its line.
    for ($i = 0; $i -lt 100 -and -not ((Get-Calls) -match 'steps.sh keep'); $i++) { Start-Sleep -Milliseconds 100 }
    Check (@(Get-Calls | Where-Object { $_ -match 'steps.sh keep' }).Count -eq 1) 'a quiet program keeps Linux running'
    Check (@(Get-Calls | Where-Object { $_ -match "install ref=main port=$port email=admin@example.com" }).Count -eq 1) 'install.sh gets the port and the email'
    Check (-not (Test-Path "$folder\ubuntu.download")) 'the download is removed'
    $log = Get-Content "$folder\install.log" -Raw
    Check ($log -notmatch 'fake-password-123') 'the log has no password'
    Check (-not (Get-ChildItem $folder -Recurse -File | Select-String -SimpleMatch 'fake-password-123')) 'no file has the password'
    $steps = Get-Content "$fake\steps.txt" -Raw
    Check ($steps.StartsWith('#!/bin/bash', [StringComparison]::Ordinal) -and $steps -match 'Unknown step') 'the Linux part arrives complete'
    Check (@(Get-ChildItem $menu).Count -eq 4 -and @(Get-ChildItem $startup).Count -eq 1) 'four menu entries and one start entry'
    $link = (New-Object -ComObject WScript.Shell).CreateShortcut("$menu\Stop Lynewright.lnk")
    Check ($link.TargetPath -eq "$folder\Lynewright.cmd" -and $link.Arguments -eq '-Do Stop') 'a menu entry starts the copy of the file'

    # ---- again, with a password that is not shown a second time
    Start-File '-Yes'
    Check ($Code -eq 0 -and $Output -notmatch 'fake-password-123' -and $Output -match 'did not change') 'a later start does not show the password'
    $env:LYNEWRIGHT_FAKE_APPS = 'Something is missing.'
    Start-File '-Yes'
    Check ($Code -eq 0 -and $Output -match 'Apps cannot run yet: Something is missing') 'a problem with apps does not stop Lynewright'
    $env:LYNEWRIGHT_FAKE_APPS = ''

    # ---- the menu entries, from the copy
    foreach ($do in 'Update', 'Stop') {
        Start-File "-Yes -Do $do" "$folder\Lynewright.cmd" ''
        Check ($Code -eq 0) "$do works: $Output"
    }
    Start-File '-Yes -Do Open -StartWithWindows' "$folder\Lynewright.cmd" ''
    Check ($Code -eq 0) "Open works: $Output"

    # ---- the folder is closed to other users
    $everybody = [Security.Principal.SecurityIdentifier]'S-1-1-0'
    $rights = [IO.Directory]::GetAccessControl($folder)
    $rights.AddAccessRule((New-Object Security.AccessControl.FileSystemAccessRule $everybody, 'Modify', 'ContainerInherit, ObjectInherit', 'None', 'Allow'))
    [IO.Directory]::SetAccessControl($folder, $rights)
    function Get-Who([string]$Path) { @((Get-Item -LiteralPath $Path).GetAccessControl().GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier]) | ForEach-Object { $_.IdentityReference.Value } | Sort-Object -Unique) -join ' ' }
    $closed = (@([Security.Principal.WindowsIdentity]::GetCurrent().User.Value, 'S-1-5-18', 'S-1-5-32-544') | Sort-Object) -join ' '
    Check ((Get-Who "$folder\Lynewright.cmd") -match 'S-1-1-0') 'the test opened the folder to everybody'

    # Files that somebody laid there before, with rights of their own.
    foreach ($name in 'Lynewright.cmd.new', 'state.json.new', 'ubuntu.download.part', 'install.log') {
        if (-not (Test-Path "$folder\$name")) { [IO.File]::WriteAllText("$folder\$name", 'laid here before') }
        $rights = [IO.File]::GetAccessControl("$folder\$name")
        $rights.AddAccessRule((New-Object Security.AccessControl.FileSystemAccessRule $everybody, 'FullControl', 'Allow'))
        [IO.File]::SetAccessControl("$folder\$name", $rights)
    }

    # ---- an update gets the new copy of the file from the web, never from the Linux
    Publish-Version 'main' ($text + '# main' + "`r`n# End of Lynewright for Windows`r`n")
    Clear-Calls
    Start-File '-Yes -Do Update' "$folder\Lynewright.cmd" ''
    Check ($Code -eq 0 -and $Output -match 'up to date') "an update works: $Output"
    Check ((Get-FileHash "$folder\Lynewright.cmd").Hash -eq (Get-FileHash "$fake\files\main\windows\Install-Lynewright.cmd").Hash) 'the menu starts the new file'
    Check (-not @(Get-Calls | Where-Object { $_ -match 'Install-Lynewright|base64' }).Count) 'nothing was read from the Linux'
    Check (@(Get-Calls | Where-Object { $_ -match 'install ref=main' }).Count -eq 1) 'a file from main stays with main'
    Check ((Get-Who $folder) -eq $closed -and (Get-Who "$folder\Lynewright.cmd") -eq $closed) "only this user, Windows and its administrators may write there: $(Get-Who "$folder\Lynewright.cmd")"
    Check (-not @(Get-ChildItem $folder -File | Where-Object { $_.Extension -in '.new', '.part' -or (Get-Who $_.FullName) -ne $closed }).Count) 'no file keeps rights that somebody gave it before'
    $before = (Get-FileHash "$folder\Lynewright.cmd").Hash
    Publish-Version 'main' ($text + "# changed`r`n# End of Lynewright for Windows`r`n") ('1' * 64)
    Start-File '-Yes -Do Update' "$folder\Lynewright.cmd" ''
    Check ($Code -eq 0 -and $Output -match 'keeps the file' -and (Get-FileHash "$folder\Lynewright.cmd").Hash -eq $before) 'a wrong checksum keeps the old file'
    Publish-Version 'main' "@echo something else`r`n"
    Start-File '-Yes -Do Update' "$folder\Lynewright.cmd" ''
    Check ($Code -eq 0 -and (Get-FileHash "$folder\Lynewright.cmd").Hash -eq $before) 'something else with a right checksum keeps the old file'
    Remove-Item "$fake\files" -Recurse
    Start-File '-Yes -Do Update' "$folder\Lynewright.cmd" ''
    Check ($Code -eq 0 -and $Output -match 'keeps the file' -and (Get-FileHash "$folder\Lynewright.cmd").Hash -eq $before -and -not (Test-Path "$folder\Lynewright.cmd.new")) 'without a download the old file stays'

    # ---- from main to the releases, and back, when the person wishes it
    Clear-Calls
    Start-File '-Yes -Do Update -Ref v9.0.0' "$folder\Lynewright.cmd" ''
    Start-File '-Yes -Do Update' "$folder\Lynewright.cmd" ''
    Start-File '-Yes -Do Update -Ref main' "$folder\Lynewright.cmd" ''
    Start-File '-Yes -Do Update' "$folder\Lynewright.cmd" ''
    Check ((@(Get-Calls | Where-Object { $_ -match 'steps.sh install ref=(\S+)' } | ForEach-Object { $_ -replace '^.* ref=(\S+).*$', '$1' }) -join ' ') -eq 'v9.0.0 v9.1.0 main main') 'an update follows the releases or main'

    # ---- remove: only what the installer made
    [IO.File]::WriteAllText("$folder\my notes.txt", 'mine')
    [IO.File]::WriteAllText("$startup\other.lnk", 'other')
    Start-File '-Yes -Do Remove' "$folder\Lynewright.cmd" ''
    Check ($Code -eq 0 -and $Output -notmatch 'batch file') "Remove works: $Output"
    Check ((Get-Content "$fake\names.txt") -join ',' -eq 'Ubuntu') 'only its own Linux is removed'
    Check ((@(Get-ChildItem $folder) | ForEach-Object Name) -join ',' -eq 'my notes.txt') 'files of other people stay'
    Check (-not (Test-Path $menu) -and (Test-Path "$startup\other.lnk") -and @(Get-ChildItem $startup).Count -eq 1) 'its menu is gone, other entries stay'
    Start-File '-Yes -Do Open'
    Check ($Code -eq 1 -and $Output -match 'not installed') 'after that it says that Lynewright is not installed'

    # ---- a folder that is not empty and not from this installer is left alone
    Start-File '-Yes -NoApps'
    Check ($Code -eq 1 -and $Output -match 'is not empty: my notes.txt') "a folder with other files is refused: $Output"
    Check (-not (Test-Path "$folder\Lynewright.cmd") -and (Get-Content "$folder\my notes.txt") -eq 'mine') 'nothing was changed there'

    # ---- another name and folder: the menu entries still find them
    $second = Join-Path $root 'second folder'
    Start-File '-Yes -NoApps -Distribution Other' $file $second
    Check ($Code -eq 0 -and (Get-Content "$fake\names.txt") -contains 'Other') "another name works: $Output"
    Clear-Calls
    Start-File '-Yes -Do Stop' "$second\Lynewright.cmd" ''
    Check ($Code -eq 0 -and (Get-Calls) -contains '--terminate Other') "Stop finds the other name: $Output"
    Start-File '-Yes -Do Remove' "$second\Lynewright.cmd" ''
    Check ($Code -eq 0 -and -not (Test-Path $second)) "Remove finds the other name: $Output"

    # ---- a file from a release installs its own version first, and goes to the newest one later
    $release = Join-Path $root 'release.cmd'; $third = Join-Path $root 'third folder'
    [IO.File]::WriteAllText($release, $text.Replace("`$Released = ''", "`$Released = 'v9.0.0'"))
    Clear-Calls
    Start-File '-Yes -NoApps -Distribution Third' $release $third
    Check ($Code -eq 0) "a file from a release works: $Output"
    Start-File '-Yes -NoApps -Distribution Third' $release $third
    $env:LYNEWRIGHT_INSTALL_NEWEST = "http://127.0.0.1:$port/nothing"
    Start-File '-Yes -NoApps -Do Update' "$third\Lynewright.cmd" ''
    Check ($Code -eq 1 -and $Output -match 'newest version of Lynewright could not be found') 'an unknown newest release stops the update'
    Check ((@(Get-Calls | Where-Object { $_ -match 'steps.sh install ref=(\S+)' } | ForEach-Object { $_ -replace '^.* ref=(\S+).*$', '$1' }) -join ' ') -eq 'v9.0.0 v9.1.0') 'first its own version, then the newest'
    Start-File '-Yes -Do Remove' "$third\Lynewright.cmd" ''
    Check ($Code -eq 0 -and -not (Test-Path $third)) "Remove works for it: $Output"

    # ---- decisions, without a computer that lacks things
    $env:LYNEWRIGHT_INSTALL_LOAD_ONLY = '1'
    . ([ScriptBlock]::Create($text)) -Folder $folder -Console
    $good = @{ Build = 26100; Architecture = 'AMD64'; MemoryGB = 16; FreeGB = 100; Virtualization = $true; MachinePlatform = $true; Wsl = [Version]'2.6.3'; Started = (Get-Date) }
    function Get-Case([hashtable]$Change, [string]$Asked = '', [bool]$Exists = $false) {
        $facts = $good.Clone(); foreach ($key in $Change.Keys) { $facts[$key] = $Change[$key] }
        Get-Decision $facts @{ restart_asked = $Asked } $Exists
    }
    Check ((Get-Case @{}).Action -eq 'none' -and -not (Get-Case @{}).Stop.Count -and -not (Get-Case @{}).Warn.Count) 'a good computer needs nothing'
    Check ((Get-Case @{ Wsl = $null; MachinePlatform = $false }).Action -eq 'install-wsl') 'WSL is missing'
    Check ((Get-Case @{ Wsl = $null; MachinePlatform = $false } '2020-01-01T00:00:00').Action -eq 'install-wsl') 'WSL is still missing after a restart'
    Check ((Get-Case @{ MachinePlatform = $false } '2999-01-01T00:00:00').Action -eq 'restart') 'the restart did not happen yet'
    Check ((Get-Case @{ Wsl = [Version]'2.0.9' }).Action -eq 'update-wsl') 'WSL is too old'
    Check ((Get-Case @{ Virtualization = $false }).Stop -match 'BIOS') 'virtualization is off'
    Check ((Get-Case @{ Build = 19041 }).Stop -match 'too old') 'Windows is too old'
    Check ((Get-Case @{ Architecture = 'x86' }).Stop -match '64-bit') 'a 32-bit Windows'
    Check ((Get-Case @{ MemoryGB = 2 }).Stop -match 'memory' -and (Get-Case @{ MemoryGB = 6.8 }).Warn -match 'memory') 'too little memory, and little memory'
    Check ((Get-Case @{ FreeGB = 5 }).Stop -match 'free' -and -not (Get-Case @{ FreeGB = 5 } '' $true).Stop.Count) 'disk space counts only before the first install'
    Check ((Join-Arguments 'a', 'b c', 'd"e', 'f g\', '') -eq 'a "b c" "d\"e" "f g\\" ""') 'quotes on the command line'
    Check ((Test-Email 'a.b+c@example.co.uk') -and -not (Test-Email "a'b@example.com") -and -not (Test-Email 'a@b') -and -not (Test-Email 'a b@example.com')) 'email addresses'
    Add-Type -AssemblyName System.Windows.Forms, System.Drawing
    $form = New-FinishForm 'http://localhost:1' 'a@example.com' 'secret' ''
    Check (@($form.Controls | Where-Object { $_ -is [Windows.Forms.Button] -and $_.Text -eq 'Copy' }).Count -eq 3) 'the last page has three copy buttons'
    $form.Dispose()
} finally {
    $web.Dispose()
    Get-ChildItem Env:LYNEWRIGHT_* | Remove-Item
    Remove-Item -LiteralPath $root -Recurse -Force
}
Write-Host "$Passed passed, $Failed failed"
exit [int]($Failed -gt 0)

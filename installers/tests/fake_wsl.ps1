# Stands in for wsl.exe in test_windows.ps1. It remembers names and marks in the folder LYNEWRIGHT_FAKE and starts nothing.
$place = $env:LYNEWRIGHT_FAKE
$words = @($args)
# Two of these can write at the same moment.
for ($try = 0; $try -lt 50; $try++) {
    try { [IO.File]::AppendAllText("$place\calls.txt", ($words -join ' ') + "`r`n"); break } catch { Start-Sleep -Milliseconds 40 }
}
$names = @(if (Test-Path "$place\names.txt") { Get-Content "$place\names.txt" })
function Save-Names($List) { Set-Content -LiteralPath "$place\names.txt" -Value $List -Encoding UTF8 }

switch ($words[0]) {
    '--version' { if ($env:LYNEWRIGHT_FAKE_VERSION -eq 'none') { 'WSL is not installed.'; exit 1 }; "WSL version: $env:LYNEWRIGHT_FAKE_VERSION.0"; 'Kernel version: 6.6.87.2-1'; exit 0 }
    '--list' { $names; exit 0 }
    '--import' {
        if ($env:LYNEWRIGHT_FAKE_IMPORT_FAILS) { 'Error code: Wsl/Service/RegisterDistro/0x80370102'; exit 1 }
        Save-Names ($names + $words[1]); exit 0
    }
    '--terminate' { exit 0 }
    '--unregister' { Save-Names @($names | Where-Object { $_ -ne $words[1] }); Remove-Item "$place\mark-$($words[1])" -ErrorAction SilentlyContinue; exit 0 }
}
$name = $words[1]
$rest = @($words | Select-Object -Skip 7)
if ($names -notcontains $name) { "There is no distribution with the supplied name."; exit 1 }
if ($rest[0] -eq 'cat') { if (Test-Path "$place\mark-$name") { Get-Content "$place\mark-$name"; exit 0 }; exit 1 }
if ($rest[0] -eq 'sh') {
    $text = [Console]::In.ReadToEnd()
    if ($rest[2] -match 'tail -n \+2 >') { $text = $text.Substring($text.IndexOf("`n") + 1) }
    [IO.File]::WriteAllText("$place\steps.txt", $text); exit 0
}
if ($env:LYNEWRIGHT_FAKE_BUSY -and $rest[2] -eq 'packages' -and -not (Test-Path "$place\busy")) { Set-Content "$place\busy" '1'; 'Error code: Wsl/Service/0x8007274c'; exit 1 }
switch ($rest[2]) {
    'system' { Set-Content "$place\mark-$name" ($rest[3] -replace '^id=', '') }
    'free-port' { "PORT=$env:LYNEWRIGHT_FAKE_PORT" }
    'install' { if ($env:LYNEWRIGHT_FAKE_INSTALL_FAILS) { 'PROBLEM: The setup of Lynewright stopped.'; exit 1 } }
    'start' { "PORT=$env:LYNEWRIGHT_FAKE_PORT" }
    'apps' { if ($env:LYNEWRIGHT_FAKE_APPS) { "PROBLEM: $env:LYNEWRIGHT_FAKE_APPS"; exit 1 }; 'APPS=ready' }
    'login' { 'EMAIL=admin@example.com'; 'PASSWORD=fake-password-123' } # gitleaks:allow (made up)
}
exit 0

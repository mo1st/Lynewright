param([string] $TestFilter = "")

$ErrorActionPreference = "Stop"

$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$frontendRoot = Join-Path $repoRoot "frontend"
$backendRoot = Join-Path $repoRoot "backend"
$catalogueRoot = Join-Path $repoRoot "catalogue"
$catalogueDist = Join-Path $catalogueRoot "dist"
$tempBase = (Resolve-Path $env:TEMP).Path.TrimEnd('\')
$runId = [Guid]::NewGuid().ToString("N")
$dataRoot = Join-Path $tempBase "lynewright-screens-$runId"
$screenshotRoot = Join-Path $frontendRoot ("e2e\screens\account-" + (Get-Date -Format "yyyyMMdd-HHmmss") + "-" + $runId.Substring(0, 8))
$apiProcess = $null
$webProcess = $null
$catalogueProcess = $null
$openApiProcess = $null
$environmentNames = @(
  "LYNEWRIGHT_DEMO", "LYNEWRIGHT_PLUGINS", "LYNEWRIGHT_DB_PATH", "LYNEWRIGHT_MANAGED_MEDIA_DIR", "LYNEWRIGHT_PUBLIC_URL",
  "LYNEWRIGHT_CATALOGUE_URL", "LYNEWRIGHT_CATALOGUE_ALLOW_DEV_KEY", "LYNEWRIGHT_INSTALL_POLICY", "LYNEWRIGHT_CATALOGUE_INTERNAL_ENDPOINT_REF",
  "LYNEWRIGHT_INTERNAL_ENDPOINT__SCREENS_CATALOGUE", "LYNEWRIGHT_INTERNAL_ENDPOINT__EXAMPLE_OPENAPI", "LYNEWRIGHT_PACKAGES_DIR", "LYNEWRIGHT_PACKAGES_HOST_DIR",
  "LYNEWRIGHT_RUNTIME_WORKER_ENABLED", "LYNEWRIGHT_RUNTIME_WORKER_MODE", "LYNEWRIGHT_DISABLE_BACKGROUND_SCHEDULERS", "LYNEWRIGHT_OPERATOR_AUTOMATION_ENABLED",
  "LYNEWRIGHT_BOOTSTRAP_EMAIL", "LYNEWRIGHT_BOOTSTRAP_PASSWORD", "LYNEWRIGHT_SCREENSHOT_EMAIL", "LYNEWRIGHT_SCREENSHOT_PASSWORD",
  "LYNEWRIGHT_SCREENSHOT_BASE_URL", "LYNEWRIGHT_SCREENSHOT_DIR", "LYNEWRIGHT_SCREENSHOT_OPENAPI_ORIGIN", "LYNEWRIGHT_DEV_API_TARGET", "LYNEWRIGHT_E2E_OUTPUT_DIR", "LYNEWRIGHT_CSS_COVERAGE", "LYNEWRIGHT_CSS_COVERAGE_FILE"
)
$savedEnvironment = @{}
foreach ($name in $environmentNames) { $savedEnvironment[$name] = [Environment]::GetEnvironmentVariable($name, "Process") }

function Get-FreeLoopbackPort {
  $listener = [System.Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback, 0)
  $listener.Start()
  try { return ([Net.IPEndPoint]$listener.LocalEndpoint).Port }
  finally { $listener.Stop() }
}

function Wait-Http([string] $url, [int] $timeoutSeconds, [string] $label) {
  $deadline = (Get-Date).AddSeconds($timeoutSeconds)
  while ((Get-Date) -lt $deadline) {
    try { $response = Invoke-WebRequest -Uri $url -TimeoutSec 2 -UseBasicParsing; if ($response.StatusCode -eq 200) { return } }
    catch { Start-Sleep -Milliseconds 500 }
  }
  throw "$label did not become ready at $url"
}

try {
  New-Item -ItemType Directory -Path $dataRoot -Force | Out-Null
  New-Item -ItemType Directory -Path $screenshotRoot -Force | Out-Null
  foreach ($relative in @("catalogue.json", "catalogue.json.minisig", "artifacts\lynewright_integration_example-1.0.0-py3-none-any.whl")) {
    if (-not (Test-Path -LiteralPath (Join-Path $catalogueDist $relative))) { throw "Signed demo catalogue artifact is missing: $(Join-Path $catalogueDist $relative)" }
  }
  $apiPort = Get-FreeLoopbackPort
  $webPort = Get-FreeLoopbackPort
  $cataloguePort = Get-FreeLoopbackPort
  $openApiPort = Get-FreeLoopbackPort
  $email = "account-$runId@example.test"
  $passwordBytes = New-Object byte[] 36
  $rng = [Security.Cryptography.RandomNumberGenerator]::Create()
  $rng.GetBytes($passwordBytes)
  $password = [Convert]::ToBase64String($passwordBytes)
  [Array]::Clear($passwordBytes, 0, $passwordBytes.Length)
  $rng.Dispose()

  $env:LYNEWRIGHT_DEMO = "1"
  $env:LYNEWRIGHT_PLUGINS = "app.integrations.demo.bootstrap"
  $env:LYNEWRIGHT_DB_PATH = Join-Path $dataRoot "lynewright.sqlite3"
  $env:LYNEWRIGHT_MANAGED_MEDIA_DIR = Join-Path $dataRoot "managed-media"
  $env:LYNEWRIGHT_PACKAGES_DIR = Join-Path $dataRoot "packages"
  $env:LYNEWRIGHT_PACKAGES_HOST_DIR = Join-Path $dataRoot "packages-host"
  $env:LYNEWRIGHT_CATALOGUE_URL = "https://catalogue.example.invalid/catalogue.json"
  $env:LYNEWRIGHT_CATALOGUE_ALLOW_DEV_KEY = "1"
  $env:LYNEWRIGHT_INSTALL_POLICY = "confirm"
  $env:LYNEWRIGHT_CATALOGUE_INTERNAL_ENDPOINT_REF = "SCREENS_CATALOGUE"
  $env:LYNEWRIGHT_INTERNAL_ENDPOINT__SCREENS_CATALOGUE = "http://127.0.0.1:$cataloguePort"
  $env:LYNEWRIGHT_INTERNAL_ENDPOINT__EXAMPLE_OPENAPI = "http://127.0.0.1:$openApiPort"
  $env:LYNEWRIGHT_SCREENSHOT_OPENAPI_ORIGIN = "http://127.0.0.1:$openApiPort"
  $env:LYNEWRIGHT_PUBLIC_URL = "http://127.0.0.1:$apiPort"
  $env:LYNEWRIGHT_RUNTIME_WORKER_ENABLED = "1"
  $env:LYNEWRIGHT_RUNTIME_WORKER_MODE = "embedded"
  $env:LYNEWRIGHT_DISABLE_BACKGROUND_SCHEDULERS = "1"
  $env:LYNEWRIGHT_OPERATOR_AUTOMATION_ENABLED = "0"
  $env:LYNEWRIGHT_BOOTSTRAP_EMAIL = $email
  $env:LYNEWRIGHT_BOOTSTRAP_PASSWORD = $password
  $env:LYNEWRIGHT_SCREENSHOT_EMAIL = $email
  $env:LYNEWRIGHT_SCREENSHOT_PASSWORD = $password
  $env:LYNEWRIGHT_SCREENSHOT_BASE_URL = "http://127.0.0.1:$webPort"
  $env:LYNEWRIGHT_SCREENSHOT_DIR = $screenshotRoot
  $env:LYNEWRIGHT_CSS_COVERAGE = "1"
  $env:LYNEWRIGHT_CSS_COVERAGE_FILE = Join-Path $screenshotRoot "legacy-css-coverage.jsonl"
  $env:LYNEWRIGHT_DEV_API_TARGET = "http://127.0.0.1:$apiPort"
  $env:LYNEWRIGHT_E2E_OUTPUT_DIR = Join-Path $dataRoot "playwright-results"

  $apiOut = Join-Path $dataRoot "api.stdout.log"; $apiErr = Join-Path $dataRoot "api.stderr.log"
  $webOut = Join-Path $dataRoot "web.stdout.log"; $webErr = Join-Path $dataRoot "web.stderr.log"
  $python = (Get-Command python.exe -ErrorAction Stop).Source
  $npm = (Get-Command npm.cmd -ErrorAction Stop).Source
  $catalogueOut = Join-Path $dataRoot "catalogue.stdout.log"; $catalogueErr = Join-Path $dataRoot "catalogue.stderr.log"
  $openApiOut = Join-Path $dataRoot "openapi.stdout.log"; $openApiErr = Join-Path $dataRoot "openapi.stderr.log"
  $catalogueProcess = Start-Process -FilePath $python -ArgumentList @("-m", "http.server", "$cataloguePort", "--bind", "127.0.0.1", "--directory", $catalogueDist) -WorkingDirectory $catalogueRoot -WindowStyle Hidden -PassThru -RedirectStandardOutput $catalogueOut -RedirectStandardError $catalogueErr
  Wait-Http "http://127.0.0.1:$cataloguePort/catalogue.json" 30 "Signed demo catalogue"
  $openApiProcess = Start-Process -FilePath $python -ArgumentList @((Join-Path $frontendRoot "scripts\openapi-stub.py"), "--port", "$openApiPort") -WorkingDirectory $frontendRoot -WindowStyle Hidden -PassThru -RedirectStandardOutput $openApiOut -RedirectStandardError $openApiErr
  Wait-Http "http://127.0.0.1:$openApiPort/openapi.json" 30 "Local OpenAPI example service"
  $apiProcess = Start-Process -FilePath $python -ArgumentList @("-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", "$apiPort") -WorkingDirectory $backendRoot -WindowStyle Hidden -PassThru -RedirectStandardOutput $apiOut -RedirectStandardError $apiErr
  Wait-Http "http://127.0.0.1:$apiPort/health" 90 "Fresh account API"
  $apiProcess.Refresh(); if ($apiProcess.HasExited) { throw "The account API exited with code $($apiProcess.ExitCode)." }
  $webProcess = Start-Process -FilePath $npm -ArgumentList @("run", "dev", "--", "--port", "$webPort") -WorkingDirectory $frontendRoot -WindowStyle Hidden -PassThru -RedirectStandardOutput $webOut -RedirectStandardError $webErr
  Wait-Http "http://127.0.0.1:$webPort/overview" 60 "account dashboard"
  $webProcess.Refresh(); if ($webProcess.HasExited) { throw "The account dashboard exited with code $($webProcess.ExitCode)." }

  Push-Location $frontendRoot
  try {
    $playwrightArgs = @("run", "e2e", "--", "--workers=1")
    if ($TestFilter) { $playwrightArgs += @("--grep", $TestFilter) }
    & $npm @playwrightArgs
    if ($LASTEXITCODE -ne 0) { throw "account Playwright exited with code $LASTEXITCODE." }
  if (Test-Path -LiteralPath $env:LYNEWRIGHT_CSS_COVERAGE_FILE) {
    $coverageRecords = Get-Content -LiteralPath $env:LYNEWRIGHT_CSS_COVERAGE_FILE | ForEach-Object { $_ | ConvertFrom-Json }
    $coverageRules = @{}
    $totalRules = 0
    foreach ($record in $coverageRecords) {
      if ([int]$record.totalRules -gt $totalRules) { $totalRules = [int]$record.totalRules }
      foreach ($rule in $record.rules) {
        $key = "$($rule.startOffset):$($rule.endOffset)"
        if (-not $coverageRules.ContainsKey($key)) { $coverageRules[$key] = [bool]$rule.used }
        elseif ($rule.used) { $coverageRules[$key] = $true }
      }
    }
    $usedRules = @($coverageRules.Values | Where-Object { $_ }).Count
    Write-Output "Legacy CSS coverage: $usedRules / $totalRules total rules used across the complete Playwright walkthrough ($($coverageRules.Count) rules reported by Chromium)."
  } else { Write-Output "Legacy CSS coverage: stylesheet not loaded by the Playwright walkthrough." }
  }
  finally { Pop-Location }
  $pngFiles = Get-ChildItem -LiteralPath $screenshotRoot -File -Filter "*.png" | Sort-Object Name
  if (-not $pngFiles.Count) { throw "Playwright completed without producing screenshots." }
  $figures = foreach ($file in $pngFiles) {
    $name = [System.Net.WebUtility]::HtmlEncode($file.Name)
    "<figure><a href='$name'><img src='$name' loading='lazy' alt='$name'></a><figcaption>$name</figcaption></figure>"
  }
  $contactHtml = "<!doctype html><html lang='en'><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'><title>Lynewright account screenshots</title><style>body{font:14px system-ui;margin:24px;background:#f5f5f2;color:#222}h1{font-size:24px}main{display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));gap:14px}figure{margin:0;padding:8px;background:white;border:1px solid #ccc}img{display:block;width:100%;height:190px;object-fit:contain;background:#eee}figcaption{overflow-wrap:anywhere;font-size:12px;padding:6px 2px}</style><h1>Lynewright account screenshots ($($pngFiles.Count))</h1><main>$($figures -join "`n")</main></html>"
  $contactPath = Join-Path $screenshotRoot "contact-sheet.html"
  [IO.File]::WriteAllText($contactPath, $contactHtml, [Text.UTF8Encoding]::new($false))
  $zipPath = "$screenshotRoot.zip"
  Compress-Archive -Path (Join-Path $screenshotRoot "*") -DestinationPath $zipPath -Force
  Write-Output "Screenshot count: $($pngFiles.Count)"
  Write-Output "Screenshot archive: $zipPath"
  Write-Output "Contact sheet: $contactPath"
  Write-Output "account screenshots: $screenshotRoot"
  Write-Output "Temporary data directory: removed after this run"
} catch {
  Write-Error $_
  if (Test-Path (Join-Path $dataRoot "api.stdout.log")) { Get-Content (Join-Path $dataRoot "api.stdout.log") -Tail 60 }
  if (Test-Path (Join-Path $dataRoot "api.stderr.log")) { Get-Content (Join-Path $dataRoot "api.stderr.log") -Tail 60 }
  if (Test-Path (Join-Path $dataRoot "web.stdout.log")) { Get-Content (Join-Path $dataRoot "web.stdout.log") -Tail 30 }
  if (Test-Path (Join-Path $dataRoot "web.stderr.log")) { Get-Content (Join-Path $dataRoot "web.stderr.log") -Tail 30 }
  throw
} finally {
  if ($webProcess -and -not $webProcess.HasExited) { & taskkill.exe /PID $webProcess.Id /T /F 2>$null | Out-Null }
  if ($apiProcess -and -not $apiProcess.HasExited) { Stop-Process -Id $apiProcess.Id -Force -ErrorAction SilentlyContinue }
  if ($catalogueProcess -and -not $catalogueProcess.HasExited) { Stop-Process -Id $catalogueProcess.Id -Force -ErrorAction SilentlyContinue }
  if ($openApiProcess -and -not $openApiProcess.HasExited) { Stop-Process -Id $openApiProcess.Id -Force -ErrorAction SilentlyContinue }
  foreach ($name in $environmentNames) {
    $value = $savedEnvironment[$name]
    if ($null -eq $value) { [Environment]::SetEnvironmentVariable($name, $null, "Process") }
    else { [Environment]::SetEnvironmentVariable($name, $value, "Process") }
  }
  if (Test-Path -LiteralPath $dataRoot) {
    $resolvedData = (Resolve-Path -LiteralPath $dataRoot).Path.TrimEnd('\')
    if (-not $resolvedData.StartsWith($tempBase + '\', [StringComparison]::OrdinalIgnoreCase) -or (Split-Path $resolvedData -Leaf) -ne "lynewright-screens-$runId") { throw "Refusing to remove unexpected temporary path: $resolvedData" }
    Remove-Item -LiteralPath $resolvedData -Recurse -Force
  }
}


# Build Windows portable onedir package (+ zip)
# Usage (from repo root):
#   powershell -ExecutionPolicy Bypass -File packaging\build_windows.ps1
# Keep this script ASCII-only; Chinese user text lives in README_portable.txt

param(
    [string]$ActivationUrl = $env:INTERVIEW_ACTIVATION_URL,
    [string]$ActivationPublicKey = $env:INTERVIEW_ACTIVATION_PUBLIC_KEY
)

$ErrorActionPreference = "Stop"
$ParsedActivationUrl = $null
if (-not [Uri]::TryCreate($ActivationUrl, [UriKind]::Absolute, [ref]$ParsedActivationUrl) -or
    $ParsedActivationUrl.Scheme -ne "https" -or -not $ParsedActivationUrl.Host -or
    $ParsedActivationUrl.UserInfo -or $ParsedActivationUrl.Query -or $ParsedActivationUrl.Fragment) {
    throw "Provide an HTTPS activation service URL using -ActivationUrl or INTERVIEW_ACTIVATION_URL."
}
if ($ActivationPublicKey.Trim() -notmatch '\A[0-9a-fA-F]{64}\z') {
    throw "Provide the seller tool's public key using -ActivationPublicKey or INTERVIEW_ACTIVATION_PUBLIC_KEY."
}
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

$VersionFile = Join-Path $PSScriptRoot "VERSION"
$Version = "0.0.0"
if (Test-Path $VersionFile) {
    $Version = (Get-Content $VersionFile -Raw -Encoding UTF8).Trim()
}

Write-Host "Installing build deps..."
python -m pip install -r requirements.txt
python -m pip install "pyinstaller>=6.0" pywebview

Write-Host "Cleaning old output..."
Remove-Item -Recurse -Force -ErrorAction SilentlyContinue (Join-Path $Root "dist\InterviewReview")
Remove-Item -Recurse -Force -ErrorAction SilentlyContinue (Join-Path $Root "build\InterviewReview")
Get-ChildItem (Join-Path $Root "dist") -Filter "*-win64.zip" -ErrorAction SilentlyContinue |
    Remove-Item -Force -ErrorAction SilentlyContinue

Write-Host "Running PyInstaller..."
python -m PyInstaller --noconfirm --clean (Join-Path $Root "packaging\InterviewReview.spec")

$Out = Join-Path $Root "dist\InterviewReview"
$Exe = Join-Path $Out "InterviewReview.exe"
if (-not (Test-Path $Exe)) {
    Write-Error "Build failed: exe not found at $Exe"
}

$CfgDir = Join-Path $Out "config"
New-Item -ItemType Directory -Force -Path $CfgDir | Out-Null
[System.IO.File]::WriteAllText((Join-Path $CfgDir "activation-url.txt"), $ActivationUrl.Trim())
[System.IO.File]::WriteAllText((Join-Path $CfgDir "activation-public-key.txt"), $ActivationPublicKey.Trim())

$TemplatePath = Join-Path $Root "config\settings.example.json"
$OutSettings = Join-Path $CfgDir "settings.json"
if (Test-Path $TemplatePath) {
    Copy-Item $TemplatePath $OutSettings -Force
} else {
    [System.IO.File]::WriteAllText($OutSettings, '{"version":1,"stages":{}}', [System.Text.UTF8Encoding]::new($false))
}

$SessionsDir = Join-Path $Out "data\sessions"
$LogsDir = Join-Path $Out "logs"
New-Item -ItemType Directory -Force -Path $SessionsDir | Out-Null
New-Item -ItemType Directory -Force -Path $LogsDir | Out-Null

$ReadmeTemplate = Join-Path $PSScriptRoot "README_portable.txt"
$ReadmePath = Join-Path $Out "README.txt"
if (-not (Test-Path $ReadmeTemplate)) {
    Write-Error "Missing $ReadmeTemplate"
}
$ReadmeBody = [System.IO.File]::ReadAllText($ReadmeTemplate, [System.Text.UTF8Encoding]::new($false))
$ReadmeBody = $ReadmeBody.Replace("__VERSION__", $Version)
[System.IO.File]::WriteAllText($ReadmePath, $ReadmeBody.Replace("`n", "`r`n"), [System.Text.UTF8Encoding]::new($true))

# User docs for recipients (keep short README.txt; full guide is 使用说明.md)
$UserGuide = Join-Path $Root "使用说明.md"
$ModelGuide = Join-Path $Root "模型配置指南.md"
if (-not (Test-Path $UserGuide)) {
    Write-Error "Missing user guide: $UserGuide"
}
Copy-Item $UserGuide (Join-Path $Out "使用说明.md") -Force
if (Test-Path $ModelGuide) {
    Copy-Item $ModelGuide (Join-Path $Out "模型配置指南.md") -Force
}

# --- Privacy self-check ---
Write-Host "Privacy check..."
$PrivacyErrors = New-Object System.Collections.Generic.List[string]

$ForbiddenNames = @(".env", ".env.local", ".env.production")
Get-ChildItem -Path $Out -Recurse -Force -File -ErrorAction SilentlyContinue | ForEach-Object {
    if ($ForbiddenNames -contains $_.Name) {
        [void]$PrivacyErrors.Add("forbidden file: $($_.FullName)")
    }
}

if (Test-Path $OutSettings) {
    if (Test-Path $TemplatePath) {
        $TemplateBytes = [System.IO.File]::ReadAllBytes($TemplatePath)
        $OutBytes = [System.IO.File]::ReadAllBytes($OutSettings)
        $TemplateText = [System.Text.Encoding]::UTF8.GetString($TemplateBytes).Trim()
        $OutText = [System.Text.Encoding]::UTF8.GetString($OutBytes).Trim()
        if ($OutText -ne $TemplateText) {
            [void]$PrivacyErrors.Add("config\settings.json differs from settings.example.json")
        }
    }
    $SettingsText = [System.IO.File]::ReadAllText($OutSettings, [System.Text.UTF8Encoding]::new($false))
    if ($SettingsText -match '"value"\s*:\s*"sk-[^"]+"') {
        [void]$PrivacyErrors.Add("settings.json appears to contain a filled API key value")
    }
}

$SessionFiles = @(Get-ChildItem -Path $SessionsDir -Recurse -Force -File -ErrorAction SilentlyContinue)
if ($SessionFiles.Count -gt 0) {
    [void]$PrivacyErrors.Add("data\sessions is not empty ($($SessionFiles.Count) file(s))")
}

$LogFiles = @(Get-ChildItem -Path $LogsDir -Recurse -Force -File -ErrorAction SilentlyContinue)
if ($LogFiles.Count -gt 0) {
    [void]$PrivacyErrors.Add("logs is not empty ($($LogFiles.Count) file(s))")
}

Get-ChildItem -Path $Out -Recurse -Force -File -ErrorAction SilentlyContinue | ForEach-Object {
    if ($_.Name -eq "app.log") {
        [void]$PrivacyErrors.Add("private-looking path in package: $($_.FullName)")
    }
}

if ($PrivacyErrors.Count -gt 0) {
    Write-Host "PRIVACY CHECK FAILED:" -ForegroundColor Red
    foreach ($err in $PrivacyErrors) {
        Write-Host "  - $err" -ForegroundColor Red
    }
    Write-Error "Aborting: package must not contain private data."
}

Write-Host "Privacy check passed."

# --- Zip for sharing (ASCII name avoids PowerShell encoding issues) ---
$ZipName = "InterviewReview-v$Version-win64.zip"
$ZipPath = Join-Path $Root "dist\$ZipName"
if (Test-Path $ZipPath) { Remove-Item $ZipPath -Force }
Write-Host "Creating zip: $ZipPath"
Compress-Archive -Path $Out -DestinationPath $ZipPath -CompressionLevel Optimal

Write-Host ""
Write-Host "Done."
Write-Host "  Folder: $Out"
Write-Host "  Zip:    $ZipPath"
Write-Host "Share the zip (or the whole folder). Recipients need their own API Key."

# Build Windows portable onedir package
# Usage (from repo root):
#   powershell -ExecutionPolicy Bypass -File packaging\build_windows.ps1

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

Write-Host "Installing build deps..."
python -m pip install -r requirements.txt
python -m pip install "pyinstaller>=6.0" pywebview

Write-Host "Cleaning old output..."
Remove-Item -Recurse -Force -ErrorAction SilentlyContinue (Join-Path $Root "dist\InterviewReview")
Remove-Item -Recurse -Force -ErrorAction SilentlyContinue (Join-Path $Root "build\InterviewReview")
# also clean Chinese-named output if present
Remove-Item -Recurse -Force -ErrorAction SilentlyContinue (Join-Path $Root "dist\面试复盘助手")
Remove-Item -Recurse -Force -ErrorAction SilentlyContinue (Join-Path $Root "build\面试复盘助手")

Write-Host "Running PyInstaller..."
python -m PyInstaller --noconfirm --clean (Join-Path $Root "packaging\InterviewReview.spec")

$Out = Join-Path $Root "dist\InterviewReview"
$Exe = Join-Path $Out "InterviewReview.exe"
if (-not (Test-Path $Exe)) {
    Write-Error "Build failed: exe not found at $Exe"
}

$CfgDir = Join-Path $Out "config"
New-Item -ItemType Directory -Force -Path $CfgDir | Out-Null

$TemplatePath = Join-Path $Root "config\settings.example.json"
if (Test-Path $TemplatePath) {
    Copy-Item $TemplatePath (Join-Path $CfgDir "settings.json") -Force
} else {
    Set-Content -Path (Join-Path $CfgDir "settings.json") -Value '{"version":1,"stages":{}}' -Encoding UTF8
}

New-Item -ItemType Directory -Force -Path (Join-Path $Out "data\sessions") | Out-Null
New-Item -ItemType Directory -Force -Path (Join-Path $Out "logs") | Out-Null

$ReadmeLines = @(
    "Interview Review Assistant - Windows portable build"
    "1. Copy this whole folder anywhere"
    "2. Double-click InterviewReview.exe (no Python needed)"
    "3. Open Settings at the bottom of the sidebar; fill Base URL / API Key / model per stage"
    "4. Sessions: data\sessions ; config: config\settings.json"
    "Do NOT share config\settings.json after you put a real API Key in it."
    "Closing the window exits the app."
)
$ReadmePath = Join-Path $Out "README.txt"
Set-Content -Path $ReadmePath -Value ($ReadmeLines -join "`r`n") -Encoding UTF8

Write-Host ""
Write-Host "Done: $Out"
Write-Host "Share the whole folder with others."

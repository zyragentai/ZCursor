$ErrorActionPreference = "Stop"

$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

Write-Host "==> Building standalone dist/ZCursor.exe via PyInstaller..." -ForegroundColor Cyan
pyinstaller `
  --noconfirm `
  --clean `
  --onefile `
  --windowed `
  --name ZCursor `
  --icon "static/zcursor.ico" `
  --add-data "static;static" `
  --collect-all webview `
  --collect-all pythonnet `
  --collect-all clr_loader `
  --exclude-module IPython `
  --exclude-module notebook `
  --exclude-module matplotlib `
  --exclude-module scipy `
  --exclude-module pandas `
  --exclude-module pytest `
  ZCursor.pyw

if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed with exit code $LASTEXITCODE" }
if (-not (Test-Path "dist/ZCursor.exe")) { throw "dist/ZCursor.exe not created" }

Write-Host "==> Building dist/ZCursor-Setup.msi via WiX Toolset..." -ForegroundColor Cyan
wix build "installer/ZCursor.wxs" -o "dist/ZCursor-Setup.msi"
if ($LASTEXITCODE -ne 0) { throw "WiX build failed with exit code $LASTEXITCODE" }
if (-not (Test-Path "dist/ZCursor-Setup.msi")) { throw "dist/ZCursor-Setup.msi not created" }

Get-Item "dist/ZCursor.exe", "dist/ZCursor-Setup.msi" | Select-Object Name, Length, FullName | Format-Table -AutoSize

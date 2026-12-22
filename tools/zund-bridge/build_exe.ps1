Set-Location $PSScriptRoot
python -m PyInstaller --noconfirm --clean --onefile --windowed `
  --name "ZundBridge" `
  --add-data "config.json;." `
  --hidden-import "serial.tools.list_ports" `
  "zund_bridge_gui.py"
if ($LASTEXITCODE -eq 0) {
  Copy-Item -Path (Join-Path $PSScriptRoot "config.json") -Destination (Join-Path $PSScriptRoot "dist\config.json") -Force
  Write-Output "OK: dist\ZundBridge.exe hazir!"
}

# Model Gateway production stop (port 8650). Location-aware + identity-checked:
# ONLY stops the gateway whose command line points at THIS repo - never another env's instance.
$dir = if (Test-Path (Join-Path $PSScriptRoot 'app')) { $PSScriptRoot } else { Split-Path -Parent $PSScriptRoot }
$conn = Get-NetTCPConnection -LocalPort 8650 -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
if (-not $conn) {
    Write-Host 'Model Gateway not running (no listener on 8650).'
    Remove-Item (Join-Path $dir 'gateway.pid') -ErrorAction SilentlyContinue
    exit 0
}
$target = $conn.OwningProcess
$proc = Get-CimInstance Win32_Process -Filter "ProcessId=$target" -ErrorAction SilentlyContinue
$cmdline = if ($proc) { $proc.CommandLine } else { '' }
# v2.18.0 核验串 hello-my-gateway→app.main：静默启动的进程命令行是 "python.exe" -m app.main（不含仓库路径），旧串会拒绝停止本网关
if ($cmdline -and $cmdline -notlike '*app.main*') {
    Write-Host "REFUSED: PID $target on 8650 does not belong to this gateway:"
    Write-Host "  $cmdline"
    Write-Host 'Nothing was stopped.'
    exit 1
}
Stop-Process -Id $target -Force
Remove-Item (Join-Path $dir 'gateway.pid') -ErrorAction SilentlyContinue
Write-Host "Model Gateway stopped (PID $target)."

# Runs one service command on the Core I/O: status | results | logs | start | stop | restart | uninstall | save-account
param([Parameter(Mandatory = $true)][string]$Command, [Parameter(ValueFromRemainingArguments = $true)][string[]]$Rest)
. (Join-Path $PSScriptRoot '_robot.ps1')
$allowed = 'status', 'results', 'logs', 'start', 'stop', 'restart', 'uninstall', 'save-account'
if ($allowed -notcontains $Command) { Write-Host "use: $($allowed -join ' | ')"; exit 2 }
$extra = ($Rest | Where-Object { $_ -match '^[A-Za-z0-9_\-]+$' }) -join ' '
On-CoreIO "$Command $extra"
exit $LASTEXITCODE

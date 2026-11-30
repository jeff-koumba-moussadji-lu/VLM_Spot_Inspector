# Shared by the scripts in this folder (Windows edition). Reads robot.conf written by CONFIGURE.
$ErrorActionPreference = 'Stop'
$KIT = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)   # the folder that holds app/, linux/, windows/
$Conf = @{ ROBOT_NAME = 'unnamed'; SITE = ''; COREIO_USER = 'spot'; COREIO_HOST = '192.168.50.5'; COREIO_PORT = '22' }
$ConfFile = Join-Path $KIT 'robot.conf'
if (Test-Path $ConfFile) {
  foreach ($line in Get-Content $ConfFile) {
    if ($line -match '^\s*([A-Z_]+)=(.*)$') { $Conf[$Matches[1]] = $Matches[2].Trim().Trim("'") }
  }
}
$TARGET = "$($Conf.COREIO_USER)@$($Conf.COREIO_HOST)"
$PORT = $Conf.COREIO_PORT
$REMOTE = '/data/home/spot/gauge-ai'
$SshDir = Join-Path $env:USERPROFILE '.ssh'
if (-not (Test-Path $SshDir)) { New-Item -ItemType Directory -Path $SshDir | Out-Null }
$KEY = Join-Path $SshDir 'spot_gauge_ai_ed25519'
$Common = @('-o', 'ConnectTimeout=10', '-o', "UserKnownHostsFile=$(Join-Path $KIT '.known_hosts')", '-o', 'StrictHostKeyChecking=accept-new')
if (Test-Path $KEY) { $Common += @('-i', $KEY) }

function Need-Tool($name) {
  if (-not (Get-Command $name -ErrorAction SilentlyContinue)) {
    throw "$name.exe not found. Windows 10/11 includes it: Settings > Apps > Optional features > OpenSSH Client (ssh, scp); tar.exe ships with Windows 10 1803+."
  }
}
# The helpers below never capture the output of ssh/scp (so password prompts show at once);
# check $LASTEXITCODE after calling them.
function RSsh([string]$cmd)  { & ssh -n -p $PORT @Common $TARGET $cmd }   # -n: never read this window's input
function RSshT([string]$cmd) { & ssh -t -p $PORT @Common $TARGET $cmd }
function RCopy([string[]]$sources, [string]$remotePath, [switch]$Recurse) {
  $base = @('-P', $PORT) + $Common
  if ($Recurse) { $base += '-r' }
  $argv = $base + $sources + @("${TARGET}:$remotePath")
  & scp @argv
  if ($LASTEXITCODE -ne 0) {   # newer Windows scp uses SFTP; retry with the classic protocol
    Write-Host 'Retrying the copy with the classic scp protocol ...'
    $argv = @('-O') + $argv
    & scp @argv
  }
  if ($LASTEXITCODE -ne 0) { throw "Copy to the Core I/O failed ($remotePath)" }
}
function RFetch([string[]]$remotePaths, [string]$localDir) {
  $base = @('-P', $PORT) + $Common + @('-r')
  $src = $remotePaths | ForEach-Object { "${TARGET}:$_" }
  $argv = $base + $src + @($localDir)
  & scp @argv
  if ($LASTEXITCODE -ne 0) { $argv = @('-O') + $argv; & scp @argv }
  if ($LASTEXITCODE -ne 0) { throw 'Copy from the Core I/O failed' }
}
function Put-Tools {
  RSsh "mkdir -p $REMOTE/tools"
  if ($LASTEXITCODE -ne 0) { throw "Cannot reach $TARGET port $PORT. Run CONFIGURE again or check the network." }
  RCopy @((Join-Path $KIT 'tools/coreio_tools.sh')) "$REMOTE/tools/coreio_tools.sh"
}
function On-CoreIO([string]$what) { RSshT "bash $REMOTE/app/service/coreio.sh $what" }
function Tools([string]$what)     { RSshT "bash $REMOTE/tools/coreio_tools.sh $what" }
function Test-Sums([string]$folder) {
  # SHA256SUMS lines: <hash>  <relative/path>
  $sums = Join-Path $folder 'SHA256SUMS'
  if (-not (Test-Path $sums)) { Write-Host "MISSING: $sums"; return $false }
  $good = $true
  foreach ($line in Get-Content $sums) {
    if ($line -notmatch '^([0-9a-fA-F]{64})\s+\*?(.+)$') { continue }
    $want = $Matches[1].ToLower(); $rel = $Matches[2].Trim()
    $path = Join-Path $folder ($rel -replace '/', '\')
    if (-not (Test-Path $path)) { Write-Host "MISSING  $rel"; $good = $false; continue }
    Write-Host -NoNewline "checking $rel ... "
    $have = (Get-FileHash -Algorithm SHA256 -LiteralPath $path).Hash.ToLower()
    if ($have -eq $want) { Write-Host 'OK' } else { Write-Host 'DAMAGED'; $good = $false }
  }
  return $good
}
Need-Tool 'ssh'; Need-Tool 'scp'
Write-Host "Robot: $($Conf.ROBOT_NAME)  Core I/O: $TARGET port $PORT"

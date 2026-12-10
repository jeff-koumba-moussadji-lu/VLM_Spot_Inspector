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
# ---- copying the base: only what the Core I/O still needs, and a stopped copy continues where it stopped
# (a dropped cable or Wi-Fi link costs a retry, not a restart). Needs the login key (installed by CONFIGURE or
# INSTALL_ALL). Without sftp it falls back to scp, which restarts a file from zero.
$script:SendMode = 'sftp'
function Stop-Copy([string]$text) { Write-Host ''; Write-Host "STOPPED: $text"; exit 1 }
function Get-RemoteSize([string]$path) {   # size of a file on the Core I/O, -1 if absent, $null if the Core I/O does not answer
  $old = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
  $out = & ssh -n -p $PORT @Common $TARGET "stat -c %s '$path' 2>/dev/null || echo -1" 2>$null
  $code = $LASTEXITCODE; $ErrorActionPreference = $old
  if ($code -ne 0) { return $null }
  $text = (($out | Out-String) -replace '[^0-9-]', '')
  if ($text -match '^-?\d+$') { return [int64]$text }
  return $null
}
function Get-Parts([string]$path) {   # <file>.part00, .part01 ... (a base copied through a FAT32 USB drive), in order
  $dir = Split-Path -Parent $path; $leaf = Split-Path -Leaf $path
  if (-not (Test-Path -LiteralPath $dir)) { return @() }
  return @(Get-ChildItem -LiteralPath $dir -File | Where-Object { $_.Name.StartsWith($leaf + '.part') -and ($_.Name.Substring($leaf.Length + 5) -match '^\d+$') } |
    Sort-Object { [int]($_.Name.Substring($leaf.Length + 5)) })
}
function Get-LocalSha([string]$path) {   # checksum of the file, or of its parts joined
  if (Test-Path -LiteralPath $path) { return (Get-FileHash -Algorithm SHA256 -LiteralPath $path).Hash.ToLower() }
  $parts = Get-Parts $path
  if ($parts.Count -eq 0) { return '' }
  $sha = [System.Security.Cryptography.SHA256]::Create(); $buf = New-Object byte[] (4MB)
  foreach ($p in $parts) {
    $fs = [System.IO.File]::OpenRead($p.FullName)
    try { while (($n = $fs.Read($buf, 0, $buf.Length)) -gt 0) { [void]$sha.TransformBlock($buf, 0, $n, $null, 0) } } finally { $fs.Close() }
  }
  [void]$sha.TransformFinalBlock($buf, 0, 0)
  return ([BitConverter]::ToString($sha.Hash) -replace '-', '').ToLower()
}
function Send-File([string]$src, [string]$dst, [string]$label) {
  $want = [int64](Get-Item -LiteralPath $src).Length
  $mb = [math]::Floor($want / 1000000)
  if (-not (Get-Command sftp -ErrorAction SilentlyContinue)) { $script:SendMode = 'scp' }
  $before = [int64]-2; $stuck = 0
  $batch = Join-Path ([System.IO.Path]::GetTempPath()) ("sgai_sftp_{0}.txt" -f [guid]::NewGuid().ToString('N'))
  try {
    while ($true) {
      $have = Get-RemoteSize $dst
      if ($null -eq $have) {
        $stuck++
        if ($stuck -ge 6) { Stop-Copy "the Core I/O stopped answering while copying $label. Check the cable or Wi-Fi and run this again: the copy continues where it stopped." }
        Write-Host '  (the Core I/O does not answer; trying again in 10 s)'; Start-Sleep -Seconds 10; continue
      }
      if ($have -eq $want) { Write-Host "  ${label}: on the Core I/O ($mb MB)"; return }
      if ($have -eq $before) { $stuck++ } else { $stuck = 0 }
      if ($stuck -ge 3) { Stop-Copy "copying $label keeps failing (connection lost?). Check the cable or Wi-Fi and run this again: the copy continues where it stopped." }
      $before = $have
      if ($script:SendMode -eq 'scp') {
        Write-Host "  ${label}: copying $mb MB (scp; a stopped copy restarts this file)"
        try { RCopy @($src) $dst } catch { Start-Sleep -Seconds 5 }
        continue
      }
      if ($have -gt 0 -and $have -lt $want) { $verb = 'reput'; Write-Host ("  {0}: continuing at {1} of {2} MB" -f $label, [math]::Floor($have / 1000000), $mb) }
      else { $verb = 'put'; Write-Host "  ${label}: copying $mb MB" }
      Set-Content -Path $batch -Encoding ASCII -Value @('@progress', ('@{0} "{1}" "{2}"' -f $verb, ($src -replace '\\', '/'), $dst))
      $old = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
      & sftp -q -b $batch -P $PORT @Common -o ServerAliveInterval=15 -o ServerAliveCountMax=4 $TARGET
      $code = $LASTEXITCODE; $ErrorActionPreference = $old
      if ($code -ne 0) {
        if ($before -eq -1 -and $stuck -eq 0 -and (Get-RemoteSize $dst) -eq -1) {
          Write-Host '  (sftp did not work with this Core I/O: copying with scp instead, without resume)'; $script:SendMode = 'scp'
        } else { Write-Host "  ${label}: the copy stopped; trying again in 5 s"; Start-Sleep -Seconds 5 }
      }
    }
  } finally { Remove-Item -Force -ErrorAction SilentlyContinue $batch }
}
function Send-Base([string]$base) {   # copies to $REMOTE/base_upload what the Core I/O does not have yet
  $up = "$REMOTE/base_upload"
  $sums = Join-Path $base 'SHA256SUMS'
  if (-not (Test-Path -LiteralPath $sums)) { Stop-Copy "$base has no SHA256SUMS: give the VLM_Spot_Inspector_BASE folder (fully downloaded, not online-only)" }
  RSsh "mkdir -p $up"
  RCopy @($sums) "$up/SHA256SUMS"
  $old = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
  $needs = & ssh -n -p $PORT @Common $TARGET "bash $REMOTE/tools/coreio_tools.sh base-needs $up/SHA256SUMS"
  $code = $LASTEXITCODE; $ErrorActionPreference = $old
  if ($code -ne 0) { Stop-Copy 'the Core I/O could not compare the base' }
  $wanted = @{}
  foreach ($line in Get-Content -LiteralPath $sums) {
    if ($line -match '^([0-9a-fA-F]{64})\s+\*?(?:\./)?(\S+)\s*$') { $wanted[$Matches[2]] = $Matches[1].ToLower() }
  }
  $lines = @($needs | ForEach-Object { "$_".Trim() } | Where-Object { $_ })
  foreach ($l in $lines) { if ($l -like 'HAVE *') { Write-Host "  $($l.Substring(5)): already on the robot, not copied" } }
  foreach ($l in $lines) {
    if ($l -notlike 'NEED *') { continue }
    $rel = $l.Substring(5)
    $local = Join-Path $base $rel
    Write-Host "  ${rel}: checking it on this computer ..."
    if ((Get-LocalSha $local) -ne $wanted[$rel]) { Stop-Copy "$rel in $base is damaged or incomplete (checksum differs, or the file is missing). Copy the package again; CHECK_PACKAGE shows which files are damaged" }
    RSsh "mkdir -p '$up/$($rel.Substring(0, $rel.LastIndexOf('/')))'"
    if (Test-Path -LiteralPath $local) { Send-File $local "$up/$rel" $rel; continue }
    $parts = Get-Parts $local
    $total = [int64](($parts | Measure-Object -Property Length -Sum).Sum)
    if ((Get-RemoteSize "$up/$rel") -eq $total) { Write-Host "  ${rel}: on the Core I/O (joined)"; continue }
    foreach ($p in $parts) { $suffix = $p.Name.Substring($p.Name.LastIndexOf('.')); Send-File $p.FullName "$up/$rel$suffix" "$rel$suffix" }
  }
}
Need-Tool 'ssh'; Need-Tool 'scp'
Write-Host "Robot: $($Conf.ROBOT_NAME)  Core I/O: $TARGET port $PORT"

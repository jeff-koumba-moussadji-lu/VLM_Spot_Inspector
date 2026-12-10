# Checks this package on THIS computer before going to a robot (no robot needed, changes nothing):
#   1. every file of the kit is complete and unchanged (PACKAGE_FILES.sha256);
#   2. the base (Docker image + 4 model files, 10 GB) is complete: every file against its checksum, and against the
#      checksums of the base exported from the OC19 pilot robot on 2 Dec (tools\base_expected.sha256);
#   3. the site asset tables can be read; 4. the tools the install needs are on this computer.
# Takes 2 to 5 minutes (it reads the 10 GB). Ends with PACKAGE OK or PACKAGE NOT READY.
param([string]$Base = '')
$ErrorActionPreference = 'Stop'
$KIT = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$given = $Base; $noBase = $false
if (-not $Base) { $Base = Join-Path $KIT 'VLM_Spot_Inspector_BASE' }
$script:Problems = 0
function Ok([string]$t) { Write-Host "  OK       $t" }
function Bad([string]$t) { Write-Host "  MISSING  $t"; $script:Problems++ }
function Info([string]$t) { Write-Host "  INFO     $t" }
function Read-Sums([string]$path) {   # "<sha> <relative path>" lines -> ordered list of @(sha, rel)
  $out = @()
  foreach ($line in Get-Content -LiteralPath $path) {
    if ($line -match '^([0-9a-fA-F]{64})\s+\*?(?:\./)?(\S+)\s*$') { $out += ,@($Matches[1].ToLower(), $Matches[2]) }
  }
  return ,$out
}
function Get-Parts([string]$path) {
  $dir = Split-Path -Parent $path; $leaf = Split-Path -Leaf $path
  if (-not (Test-Path -LiteralPath $dir)) { return @() }
  return @(Get-ChildItem -LiteralPath $dir -File | Where-Object { $_.Name.StartsWith($leaf + '.part') -and ($_.Name.Substring($leaf.Length + 5) -match '^\d+$') } |
    Sort-Object { [int]($_.Name.Substring($leaf.Length + 5)) })
}
function Test-OnlineOnly($item) {   # OneDrive "online-only" placeholder: offline / recall-on-data-access attributes
  $a = [int64]$item.Attributes
  return (($a -band 0x1000) -ne 0) -or (($a -band 0x400000) -ne 0) -or (($a -band 0x40000) -ne 0)
}
function Get-Sha([object[]]$files) {
  if ($files.Count -eq 1) { return (Get-FileHash -Algorithm SHA256 -LiteralPath $files[0].FullName).Hash.ToLower() }
  $sha = [System.Security.Cryptography.SHA256]::Create(); $buf = New-Object byte[] (4MB)
  foreach ($p in $files) {
    $fs = [System.IO.File]::OpenRead($p.FullName)
    try { while (($n = $fs.Read($buf, 0, $buf.Length)) -gt 0) { [void]$sha.TransformBlock($buf, 0, $n, $null, 0) } } finally { $fs.Close() }
  }
  [void]$sha.TransformFinalBlock($buf, 0, 0)
  return ([BitConverter]::ToString($sha.Hash) -replace '-', '').ToLower()
}

$version = '?'; try { $version = (Get-Content (Join-Path $KIT 'VERSION') -Raw).Trim() } catch { }
Write-Host "VLM_Spot_Inspector ${version}: checking the package in $KIT"

Write-Host '== 1/4 kit files'
$manifest = Join-Path $KIT 'PACKAGE_FILES.sha256'
if (Test-Path -LiteralPath $manifest) {
  $n = 0; $wrong = 0
  foreach ($e in (Read-Sums $manifest)) {
    $n++
    $f = Join-Path $KIT $e[1]
    if (-not (Test-Path -LiteralPath $f)) { Bad "$($e[1]) is missing"; $wrong++ }
    elseif ((Get-FileHash -Algorithm SHA256 -LiteralPath $f).Hash.ToLower() -ne $e[0]) {
      if ($e[1] -like 'sites/*') { Info "$($e[1]) was changed after the package was made (fine if someone edited the site table on purpose)" }
      else { Bad "$($e[1]) is damaged or was changed"; $wrong++ }
    }
  }
  if ($wrong -eq 0) { Ok "all $n kit files complete and unchanged" }
} else { Bad 'PACKAGE_FILES.sha256 is missing: unzip the package again' }

Write-Host "== 2/4 base: $Base"
$sumsFile = Join-Path $Base 'SHA256SUMS'
if (-not (Test-Path -LiteralPath $Base) -and -not $given) {
  Info 'no VLM_Spot_Inspector_BASE folder inside: this package only updates robots that already have the base'; $noBase = $true
} elseif (-not (Test-Path -LiteralPath $Base)) {
  Bad "no base folder at $Base"
} elseif (-not (Test-Path -LiteralPath $sumsFile)) {
  Bad "$Base has no SHA256SUMS (copy the whole VLM_Spot_Inspector_BASE folder)"
} else {
  $pilot = @{}; foreach ($e in (Read-Sums (Join-Path $KIT 'tools/base_expected.sha256'))) { $pilot[$e[1]] = $e[0] }
  $listed = Read-Sums $sumsFile
  $same = 0; $before = $script:Problems
  foreach ($e in $listed) {
    $rel = $e[1]; $path = Join-Path $Base $rel
    if (Test-Path -LiteralPath $path) { $files = @(Get-Item -LiteralPath $path); $how = 'whole' }
    else { $files = Get-Parts $path; $how = "$($files.Count) parts" }
    if ($files.Count -eq 0) { Bad "$rel is not in the base folder"; continue }
    $online = @($files | Where-Object { Test-OnlineOnly $_ })
    if ($online.Count -gt 0) { Bad "$rel is 'online-only' in OneDrive: right-click the package folder > Always keep on this device, wait for the download, run this again"; continue }
    $size = [int64](($files | Measure-Object -Property Length -Sum).Sum)
    if ($size -le 0) { Bad "$rel is empty (an unfinished download?)"; continue }
    Write-Host ("  ...      {0} ({1} MB, {2}): checking" -f $rel, [math]::Floor($size / 1000000), $how)
    if ((Get-Sha $files) -ne $e[0]) { Bad "$rel ($how) does not match its checksum: damaged or incomplete copy. Download or copy it again." }
    else {
      Ok ("{0} ({1} MB, {2})" -f $rel, [math]::Floor($size / 1000000), $how)
      if ($pilot[$rel] -eq $e[0]) { $same++ }
    }
  }
  foreach ($rel in $pilot.Keys) { if (-not ($listed | Where-Object { $_[1] -eq $rel })) { Bad "$rel is not listed in $sumsFile" } }
  if ($same -eq 5 -and $listed.Count -eq 5) { Ok 'the base is exactly the one exported from the OC19 pilot robot on 2 Dec (5 files)' }
  else { Info "$same of the 5 files are the ones exported from the OC19 pilot on 2 Dec (a newer base is fine if its files are OK above)" }
  # MAKE_PACKAGE opened every file (Docker image layer by layer, model files) and recorded the checksums it opened
  $checked = Join-Path $Base 'BASE_CHECKED.txt'
  $opened = $false
  if ((Test-Path -LiteralPath $checked) -and $script:Problems -eq $before) {
    $a = @((Read-Sums $sumsFile) | ForEach-Object { $_[0] + ' ' + $_[1] } | Sort-Object)
    $b = @((Read-Sums $checked) | ForEach-Object { $_[0] + ' ' + $_[1] } | Sort-Object)
    $opened = ($a.Count -gt 0) -and (($a -join ';') -eq ($b -join ';'))
  }
  if ($script:Problems -ne $before) { }
  elseif ($opened) { Ok ("Docker image and model files opened and found complete when the package was made ({0})" -f (Get-Content -LiteralPath $checked -TotalCount 1)) }
  else { Info 'the Docker image was not opened yet, only compared (on the NUC: bash linux/CHECK_PACKAGE.sh --deep)' }
}

Write-Host '== 3/4 site asset tables'
$found = 0
foreach ($d in (Get-ChildItem -LiteralPath (Join-Path $KIT 'sites') -Directory)) {
  if ($d.Name -eq 'TEMPLATE') { continue }
  $t = Join-Path $d.FullName 'assets.csv'
  if (-not (Test-Path -LiteralPath $t)) { continue }
  $first = (Get-Content -LiteralPath $t -TotalCount 1) -replace '^\uFEFF', ''
  if ($first -like 'asset_id_or_action,instrument*') { Ok ("sites\{0}\assets.csv ({1} rows)" -f $d.Name, ((Get-Content -LiteralPath $t).Count - 1)); $found++ }
  else { Bad "sites\$($d.Name)\assets.csv does not start with asset_id_or_action,instrument,..." }
}
if ($found -eq 0) { Info 'no site table (the reader then works from the photos and names only)' }
$df = Join-Path $KIT 'sites\DEFAULT'
if (Test-Path -LiteralPath $df) {
  $d = ((Get-Content -LiteralPath $df -TotalCount 1) -replace '\s', '')
  if ($d -and (Test-Path -LiteralPath (Join-Path (Join-Path (Join-Path $KIT 'sites') $d) 'assets.csv'))) { Ok "INSTALL_ALL puts sites\$d\assets.csv on every robot (sites\DEFAULT)" }
  else { Bad "sites\DEFAULT names $d, which has no assets.csv" }
}

Write-Host '== 4/4 tools on this computer'
foreach ($t in @('ssh', 'scp', 'sftp', 'ssh-keygen', 'tar')) {
  if (Get-Command $t -ErrorAction SilentlyContinue) { Ok $t } else { Bad "$t (Settings > Apps > Optional features > OpenSSH Client; tar comes with Windows 10 1803 and later)" }
}

Write-Host ''
if ($script:Problems -eq 0 -and $noBase) {
  Write-Host 'PACKAGE OK FOR UPDATES ONLY: no base inside, so only for robots that already have it. A new robot needs the full package.'
  exit 0
}
if ($script:Problems -eq 0) {
  Write-Host 'PACKAGE OK: ready for a robot. Next: cable in Spot''s rear port, then double-click INSTALL_ALL.cmd'
  exit 0
}
Write-Host "PACKAGE NOT READY: $($script:Problems) problem(s) above."
exit 1

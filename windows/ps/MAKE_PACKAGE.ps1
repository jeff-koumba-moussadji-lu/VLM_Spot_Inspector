# Builds the full technicians' package on Windows, the same way linux/MAKE_PACKAGE.sh does on Linux:
# puts the base (Docker image + model files, about 10 GB) INSIDE this package, checks every base file, checks the
# whole package, and with -Zip makes ONE zip next to this folder: VLM_Spot_Inspector_<version>_FULL.zip.
#
#   windows\MAKE_PACKAGE.cmd D:\VLM_Spot_Inspector_BASE          the folder, ready to copy (USB drive, OneDrive)
#   windows\MAKE_PACKAGE.cmd D:\VLM_Spot_Inspector_BASE -Zip     also the one zip
#
# Files over 3.9 GB (the Docker image) are cut in parts so that a FAT32 USB drive and every unzip tool can hold them;
# the installer joins them again on the robot. The base folder given is only read, never changed.
# Checking the base: every file must have the checksum of the base exported from the OC19 pilot robot on 2 Dec
# (tools\base_expected.sha256). With Python 3 on this computer, every file is also opened (each layer of the Docker
# image, each model file), as on Linux; a base other than the 2 Dec one needs Python.
# Needs about 11 GB free next to the package (22 GB with -Zip). 10 to 30 minutes.
param([Parameter(Position = 0)][string]$Base = '', [switch]$Zip, [int64]$PartBytes = 3900MB)
$ErrorActionPreference = 'Stop'
$KIT = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$DST = Join-Path $KIT 'VLM_Spot_Inspector_BASE'
$PART = $PartBytes   # 3.9 GB; smaller only for tests
$SEP = [System.IO.Path]::DirectorySeparatorChar
function Stop-Here([string]$t) { Write-Host "STOPPED: $t"; exit 1 }
function Read-Sums([string]$path) {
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
function Get-Sha([object[]]$files) {
  $sha = [System.Security.Cryptography.SHA256]::Create(); $buf = New-Object byte[] (4MB)
  foreach ($p in $files) {
    $fs = [System.IO.File]::OpenRead($p.FullName)
    try { while (($n = $fs.Read($buf, 0, $buf.Length)) -gt 0) { [void]$sha.TransformBlock($buf, 0, $n, $null, 0) } } finally { $fs.Close() }
  }
  [void]$sha.TransformFinalBlock($buf, 0, 0)
  return ([BitConverter]::ToString($sha.Hash) -replace '-', '').ToLower()
}
function Split-File([string]$path) {   # big.tar.gz -> big.tar.gz.part00, .part01 ... (same names as Linux split -d)
  $buf = New-Object byte[] (4MB); $i = 0
  $in = [System.IO.File]::OpenRead($path)
  try {
    while ($in.Position -lt $in.Length) {
      $name = '{0}.part{1:D2}' -f $path, $i
      $out = [System.IO.File]::Create($name + '.copying')
      try {
        $left = [Math]::Min([int64]$PART, $in.Length - $in.Position)
        while ($left -gt 0) {
          $n = $in.Read($buf, 0, [int][Math]::Min([int64]$buf.Length, $left))
          if ($n -le 0) { throw "could not read $path" }
          $out.Write($buf, 0, $n); $left -= $n
        }
      } finally { $out.Close() }
      Move-Item -LiteralPath ($name + '.copying') -Destination $name -Force
      $i++
    }
  } finally { $in.Close() }
  Remove-Item -LiteralPath $path -Force
}
function Find-Python {   # a real Python 3, not the Microsoft Store shortcut
  foreach ($c in @(@('py', '-3'), @('python3'), @('python'))) {
    if (-not (Get-Command $c[0] -ErrorAction SilentlyContinue)) { continue }
    $args1 = @(); if ($c.Count -gt 1) { $args1 = $c[1..($c.Count - 1)] }
    try {
      $v = & $c[0] @args1 -c 'import sys; print(sys.version_info[0])' 2>$null
      if ("$v".Trim() -eq '3') { return ,$c }
    } catch { }
  }
  return $null
}

if (-not $Base) { Stop-Here 'give the base folder, for example:  windows\MAKE_PACKAGE.cmd D:\VLM_Spot_Inspector_BASE -Zip' }
if (-not (Test-Path -LiteralPath $Base -PathType Container)) { Stop-Here "no folder $Base" }
$SRC = (Resolve-Path -LiteralPath $Base).Path.TrimEnd([char]'\', [char]'/')
$version = (Get-Content -LiteralPath (Join-Path $KIT 'VERSION') -Raw).Trim()
$pilot = @{}; foreach ($e in (Read-Sums (Join-Path $KIT 'tools/base_expected.sha256'))) { $pilot[$e[1]] = $e[0] }
Write-Host "VLM_Spot_Inspector ${version}: making the package in $KIT"

if ($SRC -ne $DST) {
  $need = [int64]((Get-ChildItem -LiteralPath $SRC -Recurse -File | Measure-Object -Property Length -Sum).Sum)
  if ($Zip) { $need = 2 * $need }
  $drive = [System.IO.DriveInfo]::new([System.IO.Path]::GetPathRoot($KIT))
  if ($drive.AvailableFreeSpace -lt $need + 500MB) {
    Stop-Here ("not enough free space on {0}: need about {1} GB" -f $drive.Name, [math]::Ceiling(($need + 500MB) / 1GB))
  }
}

$listFile = Join-Path $KIT 'PACKAGE_FILES.sha256'
if (-not (Test-Path -LiteralPath $listFile)) {
  # code downloaded from GitHub has no file list yet: list every code file with its checksum, as it is here
  Write-Host '== the code files get their checksum list (PACKAGE_FILES.sha256), taken from this folder as it is'
  $skip = @('VLM_Spot_Inspector_BASE', '.git', '__pycache__', '.pytest_cache')
  $lines = foreach ($f in (Get-ChildItem -LiteralPath $KIT -Recurse -File -Force | Sort-Object FullName)) {
    $relp = $f.FullName.Substring($KIT.Length + 1) -replace '\\', '/'
    $first = ($relp -split '/')
    if ($first | Where-Object { $skip -contains $_ }) { continue }
    if ($relp -like 'developer/install_tests/logs/*') { continue }
    if ($f.Name -in @('PACKAGE_FILES.sha256', 'robot.conf', '.known_hosts') -or $f.Name.StartsWith('support_') -or $f.Name.EndsWith('.copying')) { continue }
    '{0}  {1}' -f (Get-FileHash -Algorithm SHA256 -LiteralPath $f.FullName).Hash.ToLower(), $relp
  }
  [System.IO.File]::WriteAllText($listFile, (($lines -join "`n") + "`n"))
}

Write-Host "== 1/5 the base goes inside the package: $DST"
if ($SRC -eq $DST) {
  Write-Host '   already inside'
} else {
  New-Item -ItemType Directory -Force -Path $DST | Out-Null
  if (Test-Path -LiteralPath (Join-Path $SRC 'SHA256SUMS')) { Copy-Item -LiteralPath (Join-Path $SRC 'SHA256SUMS') -Destination (Join-Path $DST 'SHA256SUMS') -Force }
  else {
    Write-Host "   ($SRC has no SHA256SUMS: using the checksums of the pilot export of 2 Dec)"
    Copy-Item -LiteralPath (Join-Path $KIT 'tools/base_expected.sha256') -Destination (Join-Path $DST 'SHA256SUMS') -Force
  }
  if (Test-Path -LiteralPath (Join-Path $SRC 'BASE_INFO.txt')) { Copy-Item -LiteralPath (Join-Path $SRC 'BASE_INFO.txt') -Destination (Join-Path $DST 'BASE_INFO.txt') -Force }
  foreach ($e in (Read-Sums (Join-Path $DST 'SHA256SUMS'))) {
    $rel = $e[1] -replace '/', $SEP
    $from = Join-Path $SRC $rel; $to = Join-Path $DST $rel
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $to) | Out-Null
    if (Test-Path -LiteralPath $from) {
      $size = (Get-Item -LiteralPath $from).Length
      if ((Test-Path -LiteralPath $to) -and (Get-Item -LiteralPath $to).Length -eq $size) { Write-Host "   $($e[1]): already there" }
      elseif ((Get-Parts $to).Count -gt 0) { Write-Host "   $($e[1]): already there (in parts)" }
      else {
        Write-Host ("   {0} ({1} MB)" -f $e[1], [math]::Floor($size / 1000000))
        Copy-Item -LiteralPath $from -Destination ($to + '.copying') -Force
        Move-Item -LiteralPath ($to + '.copying') -Destination $to -Force
      }
    } elseif ((Get-Parts $from).Count -gt 0) {
      if ((Get-Parts $to).Count -gt 0) { Write-Host "   $($e[1]): already there (in parts)" }
      else { Write-Host "   $($e[1]) (in parts)"; foreach ($p in (Get-Parts $from)) { Copy-Item -LiteralPath $p.FullName -Destination (Split-Path -Parent $to) -Force } }
    } else {
      Stop-Here "$($e[1]) is not in $SRC"
    }
  }
}

Write-Host '== 2/5 cutting files over 3.9 GB in parts (FAT32 USB drive, zip)'
foreach ($big in @(Get-ChildItem -LiteralPath $DST -Recurse -File | Where-Object { $_.Length -gt $PART -and $_.Name -notmatch '\.part\d+$' -and $_.Name -notlike '*.copying' })) {
  Write-Host "   $($big.Name)"
  Split-File $big.FullName
}

Write-Host '== 3/5 checking every base file: 3 to 10 minutes'
$checked = Join-Path $DST 'BASE_CHECKED.txt'
Remove-Item -LiteralPath $checked -Force -ErrorAction SilentlyContinue
$sums = Read-Sums (Join-Path $DST 'SHA256SUMS')
$same = 0
foreach ($e in $sums) {
  $path = Join-Path $DST ($e[1] -replace '/', $SEP)
  if (Test-Path -LiteralPath $path) { $files = @(Get-Item -LiteralPath $path) } else { $files = Get-Parts $path }
  if ($files.Count -eq 0) { Stop-Here "$($e[1]) is not in the package" }
  Write-Host "  ...      $($e[1])"
  $sha = Get-Sha $files
  if ($sha -ne $e[0]) { Stop-Here "$($e[1]) does not match its checksum: the copy in $SRC is damaged or incomplete. The package was NOT made." }
  if ($pilot[$e[1]] -eq $sha) { $same++ }
  Write-Host "  OK       $($e[1]): checksum matches"
}
$python = Find-Python
if ($python) {
  Write-Host '   Python 3 found: opening every file too (each layer of the Docker image, each model file)'
  $pyArgs = @(); if ($python.Count -gt 1) { $pyArgs = $python[1..($python.Count - 1)] }
  & $python[0] @pyArgs -I (Join-Path $KIT 'tools/check_base_files.py') $DST
  if ($LASTEXITCODE -ne 0) { Stop-Here 'a base file is incomplete or damaged (see above): the package was NOT made' }
  $how = 'every layer of the Docker image and every model file opened, complete'
} elseif ($same -eq 5 -and $sums.Count -eq 5) {
  Write-Host '   OK       all 5 files are exactly the base exported from the OC19 pilot robot on 2 Dec'
  $how = 'every file identical (SHA-256) to the base exported from the OC19 pilot robot on 2 Dec, which was opened layer by layer when it was exported'
} else {
  Stop-Here 'this base is not the 2 Dec pilot export, so every file must be opened, and that needs Python 3 on this computer (python.org, or the Microsoft Store). Install it and run this again.'
}
$lines = @("checked $(Get-Date -Format 'yyyy-MM-dd HH:mm') on $env:COMPUTERNAME by MAKE_PACKAGE $version (Windows): $how")
$lines += @(Get-Content -LiteralPath (Join-Path $DST 'SHA256SUMS') | Where-Object { $_ -match '^[0-9a-fA-F]{64}\s' })
[System.IO.File]::WriteAllLines($checked, [string[]]$lines)

Write-Host '== 4/5 checking the whole package'
& (Join-Path $PSScriptRoot 'CHECK_PACKAGE.ps1') -Base $DST
if ($LASTEXITCODE -ne 0) { Stop-Here 'the package is not ready (see above)' }

if (-not $Zip) {
  Write-Host '== 5/5 (no zip; add -Zip to make one)'
  Write-Host ''
  Write-Host "PACKAGE READY: $KIT"
  Write-Host 'Give the technicians this whole folder (OneDrive, or any USB drive), or run again with -Zip for one zip file.'
  exit 0
}

$out = Join-Path (Split-Path -Parent $KIT) ("VLM_Spot_Inspector_{0}_FULL.zip" -f $version)
Write-Host "== 5/5 one zip: $out (stored, not compressed: the base is already compressed)"
Add-Type -AssemblyName System.IO.Compression
Add-Type -AssemblyName System.IO.Compression.FileSystem
$tmp = $out + '.making'
Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue
$skipDirs = @('__pycache__', '.pytest_cache', '.git')
$all = @(Get-ChildItem -LiteralPath $KIT -Recurse -File -Force | Where-Object {
    $relp = $_.FullName.Substring($KIT.Length + 1)
    $parts = $relp -split '[\\/]'
    -not ($parts | Where-Object { $skipDirs -contains $_ }) -and
    $_.Name -ne 'robot.conf' -and $_.Name -ne '.known_hosts' -and -not $_.Name.StartsWith('support_') -and -not $_.Name.EndsWith('.copying')
  } | Sort-Object FullName)
$zipFile = [System.IO.File]::Open($tmp, [System.IO.FileMode]::CreateNew)
try {
  $archive = New-Object System.IO.Compression.ZipArchive($zipFile, [System.IO.Compression.ZipArchiveMode]::Create)
  try {
    foreach ($f in $all) {
      $name = 'VLM_Spot_Inspector/' + ($f.FullName.Substring($KIT.Length + 1) -replace '\\', '/')
      [void][System.IO.Compression.ZipFileExtensions]::CreateEntryFromFile($archive, $f.FullName, $name, [System.IO.Compression.CompressionLevel]::NoCompression)
    }
  } finally { $archive.Dispose() }
} finally { $zipFile.Close() }
# read it back: every file present with its size
$check = [System.IO.Compression.ZipFile]::OpenRead($tmp)
try {
  $sizes = @{}; foreach ($en in $check.Entries) { $sizes[$en.FullName] = $en.Length }
  foreach ($f in $all) {
    $name = 'VLM_Spot_Inspector/' + ($f.FullName.Substring($KIT.Length + 1) -replace '\\', '/')
    if ($sizes[$name] -ne $f.Length) { Stop-Here "the zip is damaged at $name" }
  }
} finally { $check.Dispose() }
Move-Item -LiteralPath $tmp -Destination $out -Force
Write-Host ("   {0} files, {1:N1} GB, read back OK" -f $all.Count, ((Get-Item -LiteralPath $out).Length / 1e9))
Write-Host ''
Write-Host "PACKAGE READY: $out"
Write-Host 'Give the technicians this one zip (OneDrive, the network, or a USB drive formatted exFAT or NTFS: FAT32 cannot'
Write-Host 'hold a file over 4 GB). They unzip it and run CHECK_PACKAGE first.'
exit 0

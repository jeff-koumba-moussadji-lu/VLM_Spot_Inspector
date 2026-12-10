# One command for a technician (Windows): answer the questions, then everything installs by itself:
# connection + login key, check, base (Docker image + model files), program + boot service, site table, STATUS.
# The Core I/O password is typed once and never saved. About 1 hour on a new robot (mostly copying the base),
# a few minutes on a robot that already has the base. Running it again is safe: finished parts are skipped.
. (Join-Path $PSScriptRoot '_install_common.ps1')
Write-Host "VLM_Spot_Inspector $((Get-Content (Join-Path $KIT 'app/VERSION') -Raw).Trim()): install everything on one robot"
Write-Host ''
Ask-Connection

# base folder: needed only if the robot does not have the image and model files yet
$Base = ''
$cands = @((Join-Path $KIT 'VLM_Spot_Inspector_BASE'), (Join-Path (Split-Path -Parent $KIT) 'VLM_Spot_Inspector_BASE'), (Join-Path $HomeDir 'VLM_Spot_Inspector_BASE'), (Join-Path $HomeDir 'Downloads/VLM_Spot_Inspector_BASE'))
$cands += @(Get-ChildItem -Path $HomeDir -Directory -Filter 'OneDrive*' -ErrorAction SilentlyContinue | ForEach-Object { Join-Path $_.FullName 'VLM_Spot_Inspector_BASE' })
foreach ($c in $cands) { if (Test-Path (Join-Path $c 'SHA256SUMS')) { $Base = $c; break } }
$shown = if ($Base) { $Base } else { 'none found; Enter = robot already has it' }
$ans = (Read-Host "Base folder (VLM_Spot_Inspector_BASE) [$shown]").Trim('"', ' ')
if ($ans) { $Base = $ans }
if ($Base -and -not (Test-Path (Join-Path $Base 'SHA256SUMS'))) { Stop-Install "$Base has no SHA256SUMS: give the VLM_Spot_Inspector_BASE folder (fully downloaded, not online-only)" }

# site table: the one named in sites\DEFAULT is used without asking (technicians choose nothing); otherwise a choice
$Sites = @(Get-ChildItem -Path (Join-Path $KIT 'sites') -Directory | Where-Object { $_.Name -ne 'TEMPLATE' -and (Test-Path (Join-Path $_.FullName 'assets.csv')) })
$Table = ''
$DefaultSite = ''
$DefaultFile = Join-Path $KIT 'sites\DEFAULT'
if (Test-Path -LiteralPath $DefaultFile) { $DefaultSite = ((Get-Content -LiteralPath $DefaultFile -TotalCount 1) -replace '\s', '') }
if ($DefaultSite) {
  $Table = Join-Path (Join-Path (Join-Path $KIT 'sites') $DefaultSite) 'assets.csv'
  if (-not (Test-Path -LiteralPath $Table)) { Stop-Install "sites\DEFAULT names $DefaultSite, which has no assets.csv: use the full package again" }
  Write-Host "Asset table: sites\$DefaultSite\assets.csv (the package's table)"
} elseif ($Sites.Count -gt 0) {
  Write-Host 'Asset table for this site (optional, raises accuracy):'
  Write-Host '  0) none'
  for ($i = 0; $i -lt $Sites.Count; $i++) { Write-Host ("  {0}) sites\{1}\assets.csv" -f ($i + 1), $Sites[$i].Name) }
  $t = Read-Host 'Choice [0]'
  if ($t -and $t -ne '0') {
    $n = 0; if (-not [int]::TryParse($t, [ref]$n) -or $n -lt 1 -or $n -gt $Sites.Count) { Stop-Install 'answer a number from the list' }
    $Table = Join-Path $Sites[$n - 1].FullName 'assets.csv'
  }
}
$PW = Ask-Password
Write-Host ''
Write-Host 'Starting. You can leave it running; it ends with RUNNING or with a clear message.'
Ensure-Key
. (Join-Path $PSScriptRoot '_robot.ps1')

Step '1/6 Connecting'
Connect-WithPassword $PW
Put-InstallTools

Step '2/6 Checking the Core I/O (changes nothing)'
RSudo $PW "bash $REMOTE/tools/coreio_tools.sh preflight"
RSudo $PW "bash $REMOTE/tools/coreio_tools.sh check-extension"
if ($LASTEXITCODE -ne 0) { Stop-Install 'see above' }

Step '3/6 Base: Docker image and model files'
RSudo $PW "bash $REMOTE/tools/coreio_tools.sh verify-base"
if ($LASTEXITCODE -eq 0) {
  Write-Host 'Base already on the robot: nothing to copy.'
} else {
  if (-not $Base) { Stop-Install 'the robot has no base and this package has no VLM_Spot_Inspector_BASE folder inside. Use the full package (it has that folder; check it with CHECK_PACKAGE), then run this again.' }
  Write-Host 'Copying what the Core I/O still needs (up to 10 GB: about 10 minutes on the rear ethernet cable, much longer on Wi-Fi).'
  Write-Host 'If it stops, run INSTALL_ALL again: the copy continues where it stopped.'
  Send-Base $Base
  RSudo $PW "bash $REMOTE/tools/coreio_tools.sh install-base $REMOTE/base_upload"
  if ($LASTEXITCODE -ne 0) { Stop-Install 'installing the base did not finish (see above). Run INSTALL_ALL again: only damaged or missing files are copied.' }
}

Step '4/6 Program and boot service'
Need-Tool 'tar'
$tmp = Join-Path ([IO.Path]::GetTempPath()) ("vlm_spot_inspector_kit_{0}.tgz" -f [guid]::NewGuid().ToString('N'))
& tar -C $KIT -czf $tmp app
if ($LASTEXITCODE -ne 0) { Stop-Install 'tar could not pack the program' }
RCopy @($tmp) "$REMOTE/kit_upload.tgz"
Remove-Item -Force -ErrorAction SilentlyContinue $tmp
RSsh "bash $REMOTE/tools/coreio_tools.sh unpack-kit $REMOTE/kit_upload.tgz"
if ($LASTEXITCODE -ne 0) { Stop-Install 'unpacking the program on the Core I/O failed' }
RSudo $PW "bash $REMOTE/incoming/app/service/coreio.sh install"
if ($LASTEXITCODE -ne 0) { Stop-Install 'the program install failed (see above)' }

Step '5/6 Site table'
if ($Table) {
  RCopy @($Table) "$REMOTE/assets_upload.csv"
  RSsh "bash $REMOTE/tools/coreio_tools.sh put-assets $REMOTE/assets_upload.csv"
} else { Write-Host 'None chosen (the reader works from the photos, Orbit tags and names).' }

Step '6/6 Status'
$State = ''; $Out = ''
for ($i = 0; $i -lt 12; $i++) {
  $Out = RSudoText $PW "bash $REMOTE/app/service/coreio.sh status"
  $m = [regex]::Match($Out, 'RUNNING since|WAITING FOR THE ROBOT|NEEDS A ROBOT LOGIN|RESTARTING|STOPPED|NOT INSTALLED')
  $State = if ($m.Success) { $m.Value } else { '' }
  if ($State -eq 'RUNNING since' -or $State -eq 'NEEDS A ROBOT LOGIN') { break }
  Start-Sleep -Seconds 10
}
Write-Host $Out
$Sup = Join-Path $KIT ("support_{0}_install_{1}.txt" -f $Conf.ROBOT_NAME, (Get-Date -Format 'yyyyMMdd_HHmmss'))
$check = RSudoText $PW "bash $REMOTE/tools/coreio_tools.sh preflight"
Set-Content -Path $Sup -Value @("VLM_Spot_Inspector INSTALL_ALL $(Get-Date -Format s)", (Get-Content (Join-Path $KIT 'robot.conf') -Raw), '### CHECK', $check, '### STATUS', $Out)
Write-Host ''
switch ($State) {
  'RUNNING since' { Write-Host 'INSTALL_ALL: DONE. The reader is RUNNING. Run a short mission from Orbit; readings appear a few minutes after each photo.' }
  'NEEDS A ROBOT LOGIN' { Write-Host "INSTALL_ALL: installed, but the robot refused the Core I/O payload login. Approve the CORE I/O payload in Spot's admin console, then run RESTART." }
  'WAITING FOR THE ROBOT' { Write-Host 'INSTALL_ALL: installed; the reader is waiting for the robot (Spot off or not reachable from the Core I/O). It connects by itself.' }
  'NOT INSTALLED' { Write-Host "INSTALL_ALL: the boot service did not start. Send $Sup" }
  default { Write-Host "INSTALL_ALL: installed; status is '$State'. Run STATUS in a minute; if it does not say RUNNING, send $Sup" }
}
Write-Host "Record of this install: $Sup"

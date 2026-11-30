# Step 1, once per robot: how this computer reaches the robot's Core I/O. Writes robot.conf. One copy of the whole VLM_Spot_Inspector folder per robot.
$ErrorActionPreference = 'Stop'
$KIT = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)   # the folder that holds app/, linux/, windows/
Write-Host 'How is this computer connected to the robot?'
Write-Host "  1) On the robot's payload network (Core I/O at 192.168.50.5, port 22)"
Write-Host "  2) On the robot's own Wi-Fi access point (robot at 192.168.80.3, Core I/O through port 20022)"
Write-Host '  3) Robot is on the site network (its IP on that network, Core I/O through port 20022)'
$choice = Read-Host 'Choice [1/2/3]'
switch ($choice) {
  '1' { $h = '192.168.50.5'; $p = '22' }
  '2' { $h = '192.168.80.3'; $p = '20022' }
  '3' { $h = (Read-Host 'Robot IP address on the site network').Trim(); $p = '20022' }
  default { Write-Host 'STOPPED: answer 1, 2 or 3'; exit 2 }
}
$name = (Read-Host 'Robot name (label for you, e.g. spot-siteA-01)') -replace "'", ''
$site = (Read-Host 'Site name (label, e.g. OC19)') -replace "'", ''
$text = @("# written by CONFIGURE $(Get-Date -Format s); no passwords are stored",
  "ROBOT_NAME='$name'", "SITE='$site'", 'COREIO_USER=spot', "COREIO_HOST='$h'", "COREIO_PORT=$p")
Set-Content -Path (Join-Path $KIT 'robot.conf') -Value $text -Encoding ASCII
Remove-Item -Force -ErrorAction SilentlyContinue (Join-Path $KIT '.known_hosts')
Write-Host "Saved $(Join-Path $KIT 'robot.conf')"
. (Join-Path $PSScriptRoot '_robot.ps1')
Write-Host "Testing the connection (the Core I/O password of user 'spot' may be asked) ..."
RSsh 'echo CONNECTED to $(hostname)'
if ($LASTEXITCODE -ne 0) { Write-Host "STOPPED: cannot reach $TARGET port $PORT. Check the network, then run CONFIGURE again."; exit 1 }
$yn = Read-Host 'Set up a login key so the Core I/O password is asked less often? [Y/n]'
if ($yn -notmatch '^[Nn]') {
  Need-Tool 'ssh-keygen'
  if (-not (Test-Path $KEY)) {
    Start-Process -FilePath 'ssh-keygen' -ArgumentList "-q -t ed25519 -N `"`" -C spot-gauge-ai@$env:COMPUTERNAME -f `"$KEY`"" -NoNewWindow -Wait
  }
  $pub = (Get-Content "$KEY.pub" -Raw).Trim()
  RSsh "umask 077; mkdir -p ~/.ssh; grep -qxF '$pub' ~/.ssh/authorized_keys 2>/dev/null || echo '$pub' >> ~/.ssh/authorized_keys"
  if ($LASTEXITCODE -eq 0) { Write-Host "Key installed for $TARGET (sudo still asks the password once per install)." }
}
Write-Host 'Next:  CHECK'

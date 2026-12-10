# Used by INSTALL_ALL.ps1 (Windows): the questions, the connection with the Core I/O
# password typed once, and running Core I/O commands that need sudo with that password.
# The password is kept in this window's memory only. It is never saved, never put on a command line, and never
# written to a log.
$ErrorActionPreference = 'Stop'
$KIT = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$REMOTE = '/data/home/spot/gauge-ai'
$OutputEncoding = New-Object System.Text.UTF8Encoding $false   # what PowerShell sends to ssh's input
$OnWindows = ($PSVersionTable.PSVersion.Major -lt 6) -or $IsWindows
$HomeDir = if ($env:USERPROFILE) { $env:USERPROFILE } else { $HOME }

function Step([string]$text) { Write-Host ''; Write-Host "==== $text" }
function Stop-Install([string]$text) { Write-Host ''; Write-Host "STOPPED: $text"; exit 1 }

function Ask-Connection {
  $conf = Join-Path $KIT 'robot.conf'
  if (Test-Path $conf) {
    $c = @{}; foreach ($l in Get-Content $conf) { if ($l -match '^\s*([A-Z_]+)=(.*)$') { $c[$Matches[1]] = $Matches[2].Trim().Trim("'") } }
    $yn = Read-Host "Use the saved robot '$($c.ROBOT_NAME)' (Core I/O $($c.COREIO_HOST), port $($c.COREIO_PORT))? [Y/n]"
    if ($yn -notmatch '^[Nn]') { return }
  }
  Write-Host 'How is this computer connected to the robot?'
  Write-Host "  1) Cable in Spot's rear ethernet port (robot 10.0.0.3)"
  Write-Host "  2) The robot's own Wi-Fi (robot 192.168.80.3)"
  Write-Host '  3) The robot is on the site network (you type its IP)'
  Write-Host "  4) The robot's payload network (Core I/O 192.168.50.5)"
  switch (Read-Host 'Choice [1-4]') {
    '1' { $h = '10.0.0.3'; $p = '20022' }
    '2' { $h = '192.168.80.3'; $p = '20022' }
    '3' { $h = (Read-Host 'Robot IP address').Trim(); $p = '20022' }
    '4' { $h = '192.168.50.5'; $p = '22' }
    default { Stop-Install 'answer 1, 2, 3 or 4' }
  }
  $name = (Read-Host 'Robot name (label for you, e.g. spot-siteA-01)') -replace "'", ''
  $site = (Read-Host 'Site name (label, e.g. OC19)') -replace "'", ''
  Set-Content -Path $conf -Encoding ASCII -Value @("# written by INSTALL_ALL $(Get-Date -Format s); no passwords are stored",
    "ROBOT_NAME='$name'", "SITE='$site'", 'COREIO_USER=spot', "COREIO_HOST='$h'", "COREIO_PORT=$p")
  Remove-Item -Force -ErrorAction SilentlyContinue (Join-Path $KIT '.known_hosts')
}

function Ask-Password {
  if ([Console]::IsInputRedirected) {   # answers piped in (not a person at the keyboard): a hidden prompt is impossible
    $plain = Read-Host 'Core I/O password (user spot)'
  } else {
    $secure = Read-Host 'Core I/O password (user spot; typed once, never saved)' -AsSecureString
    $ptr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
    try { $plain = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($ptr) } finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($ptr) }
  }
  if (-not $plain) { Stop-Install 'no password given' }
  return $plain
}

function Ensure-Key {   # before _robot.ps1 is loaded, so that it uses the key
  $sshDir = Join-Path $HomeDir '.ssh'
  if (-not (Test-Path $sshDir)) { New-Item -ItemType Directory -Path $sshDir | Out-Null }
  $key = Join-Path $sshDir 'spot_gauge_ai_ed25519'
  if (-not (Test-Path $key)) {
    if (-not (Get-Command ssh-keygen -ErrorAction SilentlyContinue)) { Stop-Install 'ssh-keygen not found: turn on the OpenSSH Client (Settings > Apps > Optional features)' }
    Start-Process -FilePath 'ssh-keygen' -ArgumentList "-q -t ed25519 -N `"`" -C spot-gauge-ai -f `"$key`"" -NoNewWindow -Wait
  }
}

function Test-Reachable([string]$h, [int]$p) {
  $client = New-Object System.Net.Sockets.TcpClient
  try { $ok = $client.ConnectAsync($h, $p).Wait(6000) -and $client.Connected } catch { $ok = $false } finally { $client.Close() }
  if (-not $ok) {
    Write-Host "This computer cannot reach $h port $p."
    if ($h -eq '10.0.0.3') {
      Write-Host "For Spot's rear port this computer needs an address in 10.0.0.x on its cable network adapter, e.g. 10.0.0.10 /"
      Write-Host '255.255.255.0 (Settings > Network > Ethernet > IP assignment > Edit > Manual), or as administrator:'
      Write-Host '    netsh interface ip add address "Ethernet" 10.0.0.10 255.255.255.0'
    }
    Stop-Install 'check the cable or Wi-Fi and the address, then run this again'
  }
}

function Test-KeyLogin {
  $old = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
  $script:LastSshError = (& ssh -n -o BatchMode=yes -p $PORT @Common $TARGET true 2>&1 | ForEach-Object { "$_" }) -join "`n"
  $code = $LASTEXITCODE; $ErrorActionPreference = $old
  return ($code -eq 0)
}

function Connect-WithPassword([string]$pw) {   # needs _robot.ps1 loaded
  Test-Reachable $Conf.COREIO_HOST ([int]$PORT)
  if (Test-KeyLogin) { Write-Host 'Login key already accepted by the Core I/O.'; return }
  if ($script:LastSshError -match 'IDENTIFICATION HAS CHANGED|Host key verification failed') {
    Stop-Install "the robot at $($Conf.COREIO_HOST) is not the saved robot '$($Conf.ROBOT_NAME)' (its Core I/O identity is different). If the cable is now on another robot: run this again and answer n to 'Use the saved robot'. (A Core I/O that was re-flashed also has a new identity: answer n too.)"
  }
  $pub = (Get-Content "$KEY.pub" -Raw).Trim()
  # Let ssh take the typed password from a helper (the helper holds no password; it prints SGAI_PW).
  if ($OnWindows) {
    $ask = Join-Path $env:TEMP ("sgai_askpass_{0}.cmd" -f [guid]::NewGuid().ToString('N'))
    Set-Content -Path $ask -Encoding ASCII -Value '@powershell -NoProfile -NonInteractive -Command "[Console]::Out.Write($env:SGAI_PW)"'
  } else {
    $ask = Join-Path ([IO.Path]::GetTempPath()) ("sgai_askpass_{0}.sh" -f [guid]::NewGuid().ToString('N'))
    Set-Content -Path $ask -Value "#!/bin/sh`nprintf '%s\n' `"`$SGAI_PW`"" ; & chmod 700 $ask
  }
  $env:SGAI_PW = $pw; $env:SSH_ASKPASS = $ask; $env:SSH_ASKPASS_REQUIRE = 'force'
  if (-not $env:DISPLAY) { $env:DISPLAY = 'localhost:0'; $setDisplay = $true }
  Write-Host 'Installing a login key on the Core I/O (if Windows asks for the password, type it once more) ...'
  try {
    $old = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
    & ssh -n -o NumberOfPasswordPrompts=1 -o PreferredAuthentications=password,keyboard-interactive -p $PORT @Common $TARGET "umask 077; mkdir -p ~/.ssh; grep -qxF '$pub' ~/.ssh/authorized_keys 2>/dev/null || echo '$pub' >> ~/.ssh/authorized_keys"
    $ErrorActionPreference = $old
  } finally {
    Remove-Item Env:SGAI_PW, Env:SSH_ASKPASS, Env:SSH_ASKPASS_REQUIRE -ErrorAction SilentlyContinue
    if ($setDisplay) { Remove-Item Env:DISPLAY -ErrorAction SilentlyContinue }
    Remove-Item -Force -ErrorAction SilentlyContinue $ask
  }
  if (-not (Test-KeyLogin)) { Stop-Install 'the Core I/O did not accept the password for user spot (or SSH login is blocked)' }
  Write-Host 'Connected; login key installed.'
}

function Put-InstallTools {
  RSsh "mkdir -p $REMOTE/tools"
  if ($LASTEXITCODE -ne 0) { Stop-Install "cannot reach $TARGET port $PORT" }
  RCopy @((Join-Path $KIT 'tools/coreio_tools.sh'), (Join-Path $KIT 'tools/with_password.sh')) "$REMOTE/tools/"
}

function RSudo([string]$pw, [string]$what) {   # Core I/O command whose sudo calls get the typed password (sent on input)
  $pw | & ssh -p $PORT @Common $TARGET "bash $REMOTE/tools/with_password.sh $what"
}
function RSudoText([string]$pw, [string]$what) {   # same, returns the output as text
  $old = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
  $out = ($pw | & ssh -p $PORT @Common $TARGET "bash $REMOTE/tools/with_password.sh $what" 2>&1 | ForEach-Object { "$_" }) -join "`n"
  $ErrorActionPreference = $old
  return $out
}

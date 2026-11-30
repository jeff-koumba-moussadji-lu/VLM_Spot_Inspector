# Step 3, once per robot: put the Docker image and the Qwen3-VL model files on the Core I/O.
#   INSTALL_BASE "C:\Users\me\OneDrive\VLM_Spot_Inspector_BASE"
param([string]$Base = '')
. (Join-Path $PSScriptRoot '_robot.ps1')
Put-Tools
Write-Host '== Is the base already on the Core I/O?'
Tools 'verify-base'
if ($LASTEXITCODE -eq 0) { Write-Host 'Base already installed. Nothing to do. Next:  INSTALL'; exit 0 }
if (-not $Base) { $Base = (Read-Host 'Path of the downloaded base folder (contains SHA256SUMS, image, models)').Trim('"', ' ') }
if (-not (Test-Path (Join-Path $Base 'SHA256SUMS'))) { Write-Host "STOPPED: $Base has no SHA256SUMS. Give the base folder downloaded from OneDrive (all files downloaded, not online-only)."; exit 2 }
Write-Host '== Checking the downloaded base on this computer (a few minutes)'
if (-not (Test-Sums $Base)) { Write-Host 'STOPPED: the download is damaged or incomplete; download it again'; exit 1 }
Write-Host '== Uploading to the Core I/O (15 to 60 minutes, longer on Wi-Fi). Keep this window open.'
RSsh "rm -rf $REMOTE/base_upload && mkdir -p $REMOTE/base_upload"
RCopy @((Join-Path $Base 'image'), (Join-Path $Base 'models'), (Join-Path $Base 'SHA256SUMS')) "$REMOTE/base_upload/" -Recurse
Tools "install-base $REMOTE/base_upload"
$code = $LASTEXITCODE
if ($code -eq 0) { Write-Host 'Next:  INSTALL' }
exit $code

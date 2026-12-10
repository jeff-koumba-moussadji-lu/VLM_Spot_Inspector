# Step 3, once per robot: put the Docker image and the Qwen3-VL model files on the Core I/O.
#   INSTALL_BASE                       (the base inside this package)
#   INSTALL_BASE "D:\VLM_Spot_Inspector_BASE"
# Copies only what the Core I/O does not have yet. A stopped copy continues where it stopped: run it again.
# Big files may also be in parts (<file>.part00, .part01 ... e.g. from a FAT32 USB drive): they are joined on the Core I/O.
param([string]$Base = '')
. (Join-Path $PSScriptRoot '_robot.ps1')
Put-Tools
Write-Host '== Is the base already on the Core I/O?'
Tools 'verify-base'
if ($LASTEXITCODE -eq 0) { Write-Host 'Base already installed. Nothing to do. Next:  INSTALL'; exit 0 }
$inside = Join-Path (Split-Path -Parent (Split-Path -Parent $PSScriptRoot)) 'VLM_Spot_Inspector_BASE'
if (-not $Base -and (Test-Path (Join-Path $inside 'SHA256SUMS'))) { $Base = $inside }   # inside the package
if (-not $Base) { $Base = (Read-Host 'Path of the downloaded base folder (contains SHA256SUMS, image, models)').Trim('"', ' ') }
if (-not (Test-Path (Join-Path $Base 'SHA256SUMS'))) { Write-Host "STOPPED: $Base has no SHA256SUMS. Use the full package (it has VLM_Spot_Inspector_BASE inside; check it with CHECK_PACKAGE), or give that folder."; exit 2 }
Write-Host '== Copying what the Core I/O still needs (up to 10 GB: about 10 minutes on the rear ethernet cable, much longer on Wi-Fi).'
Write-Host '   If it stops, run INSTALL_BASE again: the copy continues where it stopped.'
Send-Base $Base
Tools "install-base $REMOTE/base_upload"
$code = $LASTEXITCODE
if ($code -eq 0) { Write-Host 'Next:  INSTALL' } else { Write-Host 'STOPPED: see above. Run INSTALL_BASE again: only damaged or missing files are copied.' }
exit $code

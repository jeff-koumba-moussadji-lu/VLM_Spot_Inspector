# For the person preparing the rollout, once: copy the base (Docker image + model files) FROM a robot that already
# has it into a local folder, to upload to OneDrive.   EXPORT_BASE C:\VLM_Spot_Inspector_BASE
param([string]$Out = '')
. (Join-Path $PSScriptRoot '_robot.ps1')
if (-not $Out) { $Out = (Read-Host 'New local folder for the base (e.g. C:\VLM_Spot_Inspector_BASE)').Trim('"', ' ') }
if (Test-Path $Out) { Write-Host "STOPPED: $Out already exists; give a new folder"; exit 2 }
$exp = '/data/home/spot/gauge-ai-base-export'
Put-Tools
Tools "export-base $exp"
if ($LASTEXITCODE -ne 0) { Write-Host 'STOPPED: export on the Core I/O failed (see above)'; exit 1 }
New-Item -ItemType Directory -Path $Out | Out-Null
Write-Host "== Downloading to $Out (several GB) ..."
RFetch @("$exp/image", "$exp/models", "$exp/SHA256SUMS", "$exp/BASE_INFO.txt") $Out
if (-not (Test-Sums $Out)) { Write-Host 'STOPPED: the download does not match; run again'; exit 1 }
RSsh "rm -rf $exp"
Write-Host "EXPORT_BASE: DONE. Upload the whole folder $Out to OneDrive (keep the folder structure)."

# Optional: put this site's asset table on the Core I/O. Used from the next photo on; no restart.
#   ASSET_TABLE sites\MYSITE\assets.csv
param([string]$File = '')
. (Join-Path $PSScriptRoot '_robot.ps1')
if (-not $File) { $File = (Read-Host 'Path of the assets.csv').Trim('"', ' ') }
if (-not (Test-Path $File) -and (Test-Path (Join-Path $KIT $File))) { $File = Join-Path $KIT $File }   # path given from the top folder
if (-not (Test-Path $File)) { Write-Host "STOPPED: $File not found"; exit 2 }
$first = (Get-Content $File -TotalCount 1) -replace "^\uFEFF", ''
if ($first -notmatch '^asset_id_or_action,instrument') { Write-Host "STOPPED: $File does not start with the header asset_id_or_action,instrument,..."; exit 2 }
Put-Tools
RCopy @((Resolve-Path $File).Path) "$REMOTE/assets_upload.csv"
RSsh "bash $REMOTE/tools/coreio_tools.sh put-assets $REMOTE/assets_upload.csv"
$code = $LASTEXITCODE
On-CoreIO 'status'
exit $code

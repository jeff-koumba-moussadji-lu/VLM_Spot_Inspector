# Step 4: install (or upgrade) the reader on the Core I/O. Earlier settings, queue and results are kept.
. (Join-Path $PSScriptRoot '_robot.ps1')
Need-Tool 'tar'
$version = (Get-Content (Join-Path $KIT 'app/VERSION') -Raw).Trim()
$tmp = Join-Path $env:TEMP "spot_gauge_ai_kit_$version.tgz"
Write-Host "Packing the kit ($version) ..."
Remove-Item -Force -ErrorAction SilentlyContinue $tmp
& tar -C $KIT -czf $tmp app
if ($LASTEXITCODE -ne 0) { throw 'tar.exe could not pack the kit' }
Put-Tools
Write-Host 'Copying the kit to the Core I/O ...'
RCopy @($tmp) "$REMOTE/kit_upload.tgz"
Remove-Item -Force -ErrorAction SilentlyContinue $tmp
RSsh "bash $REMOTE/tools/coreio_tools.sh unpack-kit $REMOTE/kit_upload.tgz"
if ($LASTEXITCODE -ne 0) { throw 'Unpacking on the Core I/O failed' }
RSshT "bash $REMOTE/incoming/app/service/coreio.sh install"
exit $LASTEXITCODE

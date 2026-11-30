# Step 2: check what is present and missing on the Core I/O. Changes nothing.
. (Join-Path $PSScriptRoot '_robot.ps1')
Put-Tools
Tools 'preflight'
exit $LASTEXITCODE

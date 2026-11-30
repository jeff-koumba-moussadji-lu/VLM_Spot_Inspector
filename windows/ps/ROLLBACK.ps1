# Go back to the version that was installed before the last INSTALL.
. (Join-Path $PSScriptRoot '_robot.ps1')
Put-Tools
Tools 'rollback'
exit $LASTEXITCODE

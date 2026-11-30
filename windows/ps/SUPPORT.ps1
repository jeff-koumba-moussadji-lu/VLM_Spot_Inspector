# Collect check + status + logs + latest results into one text file to send to support.
. (Join-Path $PSScriptRoot '_robot.ps1')
$ErrorActionPreference = 'Continue'   # ssh writes notes on stderr
$out = Join-Path $KIT ("support_{0}_{1}.txt" -f $Conf.ROBOT_NAME, (Get-Date -Format 'yyyyMMdd_HHmmss'))
Put-Tools
& { "VLM_Spot_Inspector support bundle $(Get-Date -Format s)"; Get-Content (Join-Path $KIT 'robot.conf') -ErrorAction SilentlyContinue
    '### CHECK';   & ssh -t -p $PORT @Common $TARGET "bash $REMOTE/tools/coreio_tools.sh preflight"
    '### STATUS';  & ssh -t -p $PORT @Common $TARGET "bash $REMOTE/app/service/coreio.sh status"
    '### RESULTS'; & ssh -p $PORT @Common $TARGET "bash $REMOTE/app/service/coreio.sh results --limit 40"
    '### LOGS';    & ssh -t -p $PORT @Common $TARGET "bash $REMOTE/app/service/coreio.sh logs" } | Tee-Object -FilePath $out
Write-Host "Written: $out"

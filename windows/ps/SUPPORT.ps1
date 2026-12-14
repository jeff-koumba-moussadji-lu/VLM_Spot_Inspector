# Collect check + status + logs + latest results into one text file to send to support.
# Nothing here asks for the Core I/O password (NO_PROMPT=1, no -t): the output is written to a file, and a password
# prompt inside it could echo what is typed (seen 2026-12-10). Steps that need sudo say so and are skipped.
. (Join-Path $PSScriptRoot '_robot.ps1')
$ErrorActionPreference = 'Continue'   # ssh writes notes on stderr
$out = Join-Path $KIT ("support_{0}_{1}.txt" -f $Conf.ROBOT_NAME, (Get-Date -Format 'yyyyMMdd_HHmmss'))
Put-Tools
& { "VLM_Spot_Inspector support bundle $(Get-Date -Format s)"; Get-Content (Join-Path $KIT 'robot.conf') -ErrorAction SilentlyContinue
    '### CHECK';   & ssh -p $PORT @Common $TARGET "NO_PROMPT=1 bash $REMOTE/tools/coreio_tools.sh preflight"
    '### STATUS';  & ssh -p $PORT @Common $TARGET "NO_PROMPT=1 bash $REMOTE/app/service/coreio.sh status"
    '### RESULTS'; & ssh -p $PORT @Common $TARGET "bash $REMOTE/app/service/coreio.sh results --limit 40"
    '### LOGS';    & ssh -p $PORT @Common $TARGET "NO_PROMPT=1 bash $REMOTE/app/service/coreio.sh logs"
    '### MEMORY';  & ssh -p $PORT @Common $TARGET "NO_PROMPT=1 bash $REMOTE/tools/coreio_tools.sh memory-report" } | Tee-Object -FilePath $out
Write-Host "Written: $out"

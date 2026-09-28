param(
    [Parameter(Mandatory = $true, Position = 0)][int]$Users,
    [string]$HostUrl = "https://api.questxquiz.com",
    [string]$RunTime = "10m"
)

$SpawnRate = [Math]::Max([Math]::Ceiling($Users / 10), 1)
$LoadTestDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$LocustFile = Join-Path $LoadTestDir "locustfile.py"
$ReportBase = Join-Path $LoadTestDir "report"
$HtmlReport = Join-Path $LoadTestDir "report.html"

locust -f $LocustFile --host $HostUrl `
       --users $Users --spawn-rate $SpawnRate --run-time $RunTime `
    --headless --csv $ReportBase --html $HtmlReport

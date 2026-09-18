param(
    [Parameter(Mandatory = $true, Position = 0)][int]$Users,
    [string]$HostUrl = "https://api.questxquiz.com",
    [string]$RunTime = "10m"
)

$SpawnRate = [Math]::Max([Math]::Ceiling($Users / 10), 1)

locust -f loadtest/locustfile.py --host $HostUrl `
       --users $Users --spawn-rate $SpawnRate --run-time $RunTime `
       --headless --csv loadtest/report --html loadtest/report.html

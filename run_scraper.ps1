Set-Location $PSScriptRoot
$timestamp = Get-Date -Format "yyyy-MM-dd_HHmm"
$report = "scraper_run_reports\${timestamp}_crawl.txt"
$env:PYTHONUNBUFFERED = "1"
# The task can start seconds after the laptop wakes, before Wi-Fi is up. Wait up to about 5 minutes.
foreach ($i in 1..30) {
    if (Resolve-DnsName alonhadat.com.vn -ErrorAction SilentlyContinue) { break }
    Start-Sleep -Seconds 10
}
# alonhadat stops answering after about 40 search pages and apartments use all of them,
# so land and villas get their own days. Houses are not searched.
$types = switch ((Get-Date).DayOfWeek) {
    "Wednesday" { "land" }
    "Saturday" { "villa" }
    default { "apartment" }
}
& ".\venv\Scripts\python.exe" manage.py scrape_listings --source alonhadat --types $types *>> $report
& ".\venv\Scripts\python.exe" manage.py score_listings *>> $report
& ".\venv\Scripts\python.exe" manage.py scrape_listings --source homedy --pages 10 *>> $report
& ".\venv\Scripts\python.exe" manage.py snapshot_districts *>> $report
if ((Get-Date).DayOfWeek -eq "Monday") { & ".\venv\Scripts\python.exe" manage.py scrape_offices *>> $report }

# Builds, packs, commits, tags and publishes a GitHub Release that the widgets' updater picks up.
#   .\release.ps1                      -> next patch version (1.0.0 -> 1.0.1)
#   .\release.ps1 1.2.0 "Ghi chú bản này"
param([string]$Version = "", [string]$Notes = "")
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $root
$app  = (Get-ChildItem "$root\dist" -Directory | Select-Object -First 1).Name          # ClaudeUsageWidget / ServerMonitorWidget
$gh   = (Get-Command gh -ErrorAction SilentlyContinue).Source
if (-not $gh) { $gh = "C:\Program Files\GitHub CLI\gh.exe" }
if (-not (Test-Path $gh)) { throw "Chưa cài GitHub CLI (winget install GitHub.cli)" }

$info = Get-Content "$root\version.json" -Raw | ConvertFrom-Json
if (-not $Version) { $p = $info.version.Split('.'); $Version = "{0}.{1}.{2}" -f $p[0], $p[1], ([int]$p[2] + 1) }
if ($Version -notmatch '^\d+\.\d+\.\d+$') { throw "Version phải dạng 1.2.3" }
if (-not $Notes) { $Notes = "Bản $Version" }
if (git tag -l "v$Version") { throw "Tag v$Version đã có" }

$info.version = $Version
[IO.File]::WriteAllText("$root\version.json", ($info | ConvertTo-Json -Compress), (New-Object Text.UTF8Encoding $false))

& "$root\src\windows\build.ps1" -ErrorAction Continue
& "$root\src\ubuntu\build.ps1"
$out  = "$root\src\windows\out\$app.exe"
$win  = "$root\dist\$app\Windows\$app.exe"
$ubu  = "$root\dist\$app\Ubuntu\$app"
try { Copy-Item $out $win -Force } catch { }
if ((Get-FileHash $out).Hash -ne (Get-FileHash $win).Hash) { throw "Không chép được $app.exe vào dist (widget đang chạy từ dist?). Thoát widget rồi chạy lại." }
& "$root\package.ps1"
$zip  = Join-Path ([Environment]::GetFolderPath('Desktop')) "$app.zip"

$sums = foreach ($f in @($win, $ubu, $zip)) { "sha256 {0} {1}" -f (Split-Path $f -Leaf), (Get-FileHash $f -Algorithm SHA256).Hash.ToLower() }
$body = $Notes + "`n`n" + ($sums -join "`n")

$ErrorActionPreference = 'Continue'     # git writes progress/warnings to stderr
function Invoke-Git { git @args 2>&1 | ForEach-Object { "$_" }; if ($LASTEXITCODE) { throw "git $args thất bại" } }
Invoke-Git add -A
Invoke-Git commit -q -m "Release v$Version"
Invoke-Git tag "v$Version"
Invoke-Git push -q -u origin HEAD --tags
$nf = [IO.Path]::GetTempFileName(); [IO.File]::WriteAllText($nf, $body, (New-Object Text.UTF8Encoding $false))
& $gh release create "v$Version" $win $ubu $zip --title "v$Version" --notes-file $nf
Remove-Item $nf
"Đã phát hành v$Version"

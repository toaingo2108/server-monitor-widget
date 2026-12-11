# Packs dist\ServerMonitorWidget into Desktop\ServerMonitorWidget.zip with Unix permissions,
# so Ubuntu's Archive Manager / unzip keep the executable bit of Ubuntu/ServerMonitorWidget.
$ErrorActionPreference = 'Stop'
$rel  = Split-Path -Parent $MyInvocation.MyCommand.Path
$dist = Join-Path $rel 'dist\ServerMonitorWidget'
$zip  = Join-Path ([Environment]::GetFolderPath('Desktop')) 'ServerMonitorWidget.zip'
Add-Type -AssemblyName System.IO.Compression, System.IO.Compression.FileSystem

if (Test-Path $zip) { Remove-Item $zip }
$z = [IO.Compression.ZipFile]::Open($zip, 'Create')
foreach ($f in Get-ChildItem $dist -Recurse -File) {
  $name = $f.FullName.Substring((Join-Path $rel 'dist').Length + 1).Replace('\', '/')
  [void][IO.Compression.ZipFileExtensions]::CreateEntryFromFile($z, $f.FullName, $name)
}
$z.Dispose()

# Walk the real central directory (found via the end-of-central-directory record) and mark each
# entry as made on Unix with its mode. Never search the whole file: entry data can contain the same bytes.
$b = [IO.File]::ReadAllBytes($zip)
$eocd = -1
for ($i = $b.Length - 22; $i -ge [Math]::Max(0, $b.Length - 22 - 65535); $i--) {
  if ($b[$i] -eq 0x50 -and $b[$i+1] -eq 0x4B -and $b[$i+2] -eq 5 -and $b[$i+3] -eq 6) { $eocd = $i; break }
}
if ($eocd -lt 0) { throw 'end of central directory not found' }
$count = [BitConverter]::ToUInt16($b, $eocd + 10)
$p     = [int][BitConverter]::ToUInt32($b, $eocd + 16)
for ($n = 0; $n -lt $count; $n++) {
  if ([BitConverter]::ToUInt32($b, $p) -ne 0x02014B50) { throw "bad central header at $p" }
  $nl = [BitConverter]::ToUInt16($b, $p + 28); $xl = [BitConverter]::ToUInt16($b, $p + 30); $cl = [BitConverter]::ToUInt16($b, $p + 32)
  $name = [Text.Encoding]::UTF8.GetString($b, $p + 46, $nl)
  $mode = if ($name -like '*/Ubuntu/ServerMonitorWidget') { 0x81ED } else { 0x81A4 }   # rwxr-xr-x / rw-r--r--
  $b[$p + 5] = 3                                                                          # made by: Unix
  [BitConverter]::GetBytes([int]($mode -shl 16)).CopyTo($b, $p + 38)
  $p += 46 + $nl + $xl + $cl
}
[IO.File]::WriteAllBytes($zip, $b)
"Packed: $zip"

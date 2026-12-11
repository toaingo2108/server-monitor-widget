# Builds the Ubuntu double-click executable: dist\ServerMonitorWidget\Ubuntu\ServerMonitorWidget
#
# GNOME Files will not run scripts on double-click, but it does run real programs. So the output is:
#   [tiny static x86-64 ELF launcher] + [zip containing __main__.py]
# The launcher does readlink("/proc/self/exe") and execve("/usr/bin/python3", [python3, <its own path>]).
# Python runs a zip file directly (data in front of a zip is allowed), so __main__.py starts the widget.
$ErrorActionPreference = 'Stop'
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$src  = Join-Path $here 'server_monitor_widget.py'
$out  = Join-Path $here '..\..\dist\ServerMonitorWidget\Ubuntu\ServerMonitorWidget'

# ---- launcher code (x86-64, Linux syscalls), loaded at 0x400078 ----
#  0  48 89 E3                mov  rbx, rsp            ; keep initial stack (argc, argv, envp)
#  3  48 81 EC 00 10 00 00    sub  rsp, 4096           ; path buffer
# 10  B8 59 00 00 00          mov  eax, 89             ; readlink
# 15  48 8D 3D 40 00 00 00    lea  rdi, [rip+0x40]     ; "/proc/self/exe" (at 86)
# 22  48 89 E6                mov  rsi, rsp
# 25  BA FF 0F 00 00          mov  edx, 4095
# 30  0F 05                   syscall
# 32  48 85 C0                test rax, rax
# 35  78 25                   js   fail (74)
# 37  C6 04 04 00             mov  byte [rsp+rax], 0
# 41  49 89 E4                mov  r12, rsp            ; r12 = own path
# 44  48 8D 3D 32 00 00 00    lea  rdi, [rip+0x32]     ; "/usr/bin/python3" (at 101)
# 51  6A 00                   push 0                   ; argv[2] = NULL
# 53  41 54                   push r12                 ; argv[1] = own path
# 55  57                      push rdi                 ; argv[0] = python3
# 56  48 89 E6                mov  rsi, rsp            ; argv
# 59  48 8B 0B                mov  rcx, [rbx]          ; argc
# 62  48 8D 54 CB 10          lea  rdx, [rbx+rcx*8+16] ; envp
# 67  B8 3B 00 00 00          mov  eax, 59             ; execve
# 72  0F 05                   syscall
# 74  BF 7F 00 00 00          fail: mov edi, 127
# 79  B8 3C 00 00 00          mov  eax, 60             ; exit
# 84  0F 05                   syscall
# 86  "/proc/self/exe\0"  101 "/usr/bin/python3\0"
$code = [byte[]](
  0x48,0x89,0xE3, 0x48,0x81,0xEC,0x00,0x10,0x00,0x00, 0xB8,0x59,0x00,0x00,0x00,
  0x48,0x8D,0x3D,0x40,0x00,0x00,0x00, 0x48,0x89,0xE6, 0xBA,0xFF,0x0F,0x00,0x00, 0x0F,0x05,
  0x48,0x85,0xC0, 0x78,0x25, 0xC6,0x04,0x04,0x00, 0x49,0x89,0xE4,
  0x48,0x8D,0x3D,0x32,0x00,0x00,0x00, 0x6A,0x00, 0x41,0x54, 0x57, 0x48,0x89,0xE6,
  0x48,0x8B,0x0B, 0x48,0x8D,0x54,0xCB,0x10, 0xB8,0x3B,0x00,0x00,0x00, 0x0F,0x05,
  0xBF,0x7F,0x00,0x00,0x00, 0xB8,0x3C,0x00,0x00,0x00, 0x0F,0x05)
if ($code.Length -ne 86) { throw "code size $($code.Length) != 86" }
$strings = [Text.Encoding]::ASCII.GetBytes("/proc/self/exe`0/usr/bin/python3`0")
[byte[]]$body = $code + $strings               # 118 bytes
$total = 64 + 56 + $body.Length                 # 238

$ms = New-Object IO.MemoryStream; $w = New-Object IO.BinaryWriter($ms)
# ELF64 header
$w.Write([byte[]](0x7F,0x45,0x4C,0x46, 2,1,1,0, 0,0,0,0,0,0,0,0))
$w.Write([uint16]2); $w.Write([uint16]0x3E); $w.Write([uint32]1)
$w.Write([uint64]0x400078)       # entry
$w.Write([uint64]64)             # phoff
$w.Write([uint64]0)              # shoff
$w.Write([uint32]0)              # flags
$w.Write([uint16]64); $w.Write([uint16]56); $w.Write([uint16]1)
$w.Write([uint16]64); $w.Write([uint16]0); $w.Write([uint16]0)
# PT_LOAD, R+X
$w.Write([uint32]1); $w.Write([uint32]5)
$w.Write([uint64]0); $w.Write([uint64]0x400000); $w.Write([uint64]0x400000)
$w.Write([uint64]$total); $w.Write([uint64]$total); $w.Write([uint64]0x1000)
$w.Write($body); $w.Flush()
$elf = $ms.ToArray()
if ($elf.Length -ne $total) { throw "elf size $($elf.Length) != $total" }

# ---- zip with __main__.py ----
Add-Type -AssemblyName System.IO.Compression
$zs = New-Object IO.MemoryStream
$za = New-Object IO.Compression.ZipArchive($zs, [IO.Compression.ZipArchiveMode]::Create, $true)
$py = [IO.File]::ReadAllText($src) -replace "`r`n", "`n"
# version + GitHub repo for the update check, from version.json in the release root
$ver = '0.0.0-dev'; $repo = ''
$vj = Join-Path $here '..\..\version.json'
if (Test-Path $vj) {
  $info = Get-Content $vj -Raw -Encoding UTF8 | ConvertFrom-Json
  if ($info.version) { $ver = [string]$info.version }
  if ($info.repo) { $repo = [string]$info.repo }
}
if ($ver -notmatch '^[0-9A-Za-z.+-]+$' -or $repo -notmatch '^([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)?$') { throw "bad version.json: $ver / $repo" }
$py = $py.Replace('"@APP_VERSION@"', '"' + $ver + '"').Replace('"@GITHUB_REPO@"', '"' + $repo + '"')
$e = $za.CreateEntry('__main__.py', [IO.Compression.CompressionLevel]::Optimal)
$sw = New-Object IO.StreamWriter($e.Open(), (New-Object Text.UTF8Encoding($false))); $sw.Write($py); $sw.Dispose()
$za.Dispose()

$outFull = [IO.Path]::GetFullPath($out)
[IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($outFull)) | Out-Null
[byte[]]$all = $elf + $zs.ToArray()
[IO.File]::WriteAllBytes($outFull, $all)
"Built: $outFull ($([math]::Round((Get-Item $outFull).Length/1KB)) KB)"

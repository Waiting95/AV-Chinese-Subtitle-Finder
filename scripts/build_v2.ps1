$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $root
$py = Join-Path $root '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $py)) { throw 'Run from the project environment with .venv\Scripts\python.exe present.' }
$version = (& $py -c 'import subtitle_finder; print(subtitle_finder.VERSION)').Trim()
if (-not $version) { throw 'subtitle_finder.VERSION could not be read.' }

# The approved A1 icon is copied byte-for-byte and validated (10 ICO frames).
# Packaging must never synthesize an older icon again.
& $py (Join-Path $root 'scripts\make_icon.py')
if ($LASTEXITCODE -ne 0) { throw 'Official A1 icon verification failed.' }

# PyInstaller writes normal progress to stderr. Windows PowerShell 5 treats
# redirected native stderr as a terminating error under ErrorAction Stop, so
# relax it just for the child process and decide success by the real exit code.
$previous = $ErrorActionPreference
$ErrorActionPreference = 'Continue'
& $py -m PyInstaller --noconfirm --clean SubtitleFinder.spec
$buildCode = $LASTEXITCODE
$ErrorActionPreference = $previous
if ($buildCode -ne 0) { throw "PyInstaller failed with exit code $buildCode" }
$built = Join-Path $root 'dist\SubtitleFinder.exe'
if (-not (Test-Path -LiteralPath $built)) { throw 'dist\SubtitleFinder.exe was not produced.' }
$versioned = Join-Path $root "dist\SubtitleFinder-v$version.exe"
Copy-Item -LiteralPath $built -Destination $versioned -Force
$hash = (Get-FileHash -LiteralPath $built -Algorithm SHA256).Hash.ToLower()
$size = (Get-Item -LiteralPath $built).Length
"v$version  $size bytes  SHA256 $hash  $built" | Set-Content -LiteralPath (Join-Path $root "dist\SHA256-v$version.txt") -Encoding utf8
Get-Item -LiteralPath $built, $versioned | Select-Object FullName, Length

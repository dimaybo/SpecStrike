# Builds the SpecStrike installer: packaging\dist\SpecStrike-<version>-setup.exe
# Needs: Node (portable is fine), the orchestrator venv with PyInstaller, Inno Setup (ISCC.exe).
#   powershell -ExecutionPolicy Bypass -File packaging\build.ps1
$ErrorActionPreference = "Stop"
$here = $PSScriptRoot
$repo = Split-Path $here -Parent
$python = Join-Path $repo "orchestrator\.venv\Scripts\python.exe"
$stage = Join-Path $here "build\stage"

$version = (Select-String -Path (Join-Path $repo "orchestrator\atg\__init__.py") -Pattern '__version__ = "(.+)"').Matches[0].Groups[1].Value
Write-Host "SpecStrike $version"

# 1. The UI
$node = Join-Path $env:LOCALAPPDATA "Programs\node-22"
if (Test-Path $node) { $env:Path = "$node;$env:Path" }
Push-Location (Join-Path $repo "app")
try {
    if (-not (Test-Path node_modules)) { npm ci --no-fund --no-audit; if ($LASTEXITCODE) { throw "npm ci failed" } }
    npm run build; if ($LASTEXITCODE) { throw "UI build failed" }
} finally { Pop-Location }

# 2. Staged inputs: the template without build output, the icon, the exe's version resource
if (Test-Path $stage) { Remove-Item -Recurse -Force $stage }
New-Item -ItemType Directory -Force $stage | Out-Null
robocopy (Join-Path $repo "template") (Join-Path $stage "template") /E /XD target .idea /NFL /NDL /NJH /NJS /NP | Out-Null
if ($LASTEXITCODE -ge 8) { throw "copying the template failed" }
& $python (Join-Path $here "make_icon.py") (Join-Path $stage "specstrike.ico"); if ($LASTEXITCODE) { throw "icon failed" }
$numbers = ([regex]::Matches($version, "\d+") | ForEach-Object { $_.Value }) + @("0", "0", "0", "0") | Select-Object -First 4
$tuple = $numbers -join ", "
@"
VSVersionInfo(
  ffi=FixedFileInfo(filevers=($tuple), prodvers=($tuple), mask=0x3f, flags=0x0, OS=0x40004, fileType=0x1, subtype=0x0, date=(0, 0)),
  kids=[StringFileInfo([StringTable('040904B0', [
    StringStruct('CompanyName', 'SpecStrike contributors'),
    StringStruct('FileDescription', 'SpecStrike'),
    StringStruct('FileVersion', '$version'),
    StringStruct('ProductName', 'SpecStrike'),
    StringStruct('ProductVersion', '$version'),
    StringStruct('LegalCopyright', 'Apache License 2.0')])]),
    VarFileInfo([VarStruct('Translation', [1033, 1200])])]
)
"@ | Set-Content -Encoding utf8 (Join-Path $stage "version.txt")

# 3. The app folder
Push-Location $here
try {
    & $python -m PyInstaller --noconfirm --clean --log-level WARN --distpath dist --workpath build\pyinstaller specstrike.spec
    if ($LASTEXITCODE) { throw "PyInstaller failed" }
} finally { Pop-Location }

# 4. The installer
$iscc = @("$env:LOCALAPPDATA\Programs\Inno Setup 7\ISCC.exe", "${env:ProgramFiles(x86)}\Inno Setup 7\ISCC.exe",
          "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe", "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe") |
        Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $iscc) { throw "Inno Setup (ISCC.exe) not found" }
Push-Location $here
try {
    & $iscc /Q "/DAppVersion=$version" "/DSourceDir=dist\SpecStrike" specstrike.iss
    if ($LASTEXITCODE) { throw "Inno Setup failed" }
} finally { Pop-Location }
$setup = Join-Path $here "dist\SpecStrike-$version-setup.exe"
Write-Host ("Built {0} ({1:N0} MB)" -f $setup, ((Get-Item $setup).Length / 1MB))

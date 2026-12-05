param([Parameter(Mandatory=$true)][string]$CoachRepository, [Parameter(Mandatory=$true)][string]$OutputDirectory)
$ErrorActionPreference = 'Stop'
$source = (Resolve-Path $CoachRepository).Path
$revision = git -C $source rev-parse HEAD
if ($LASTEXITCODE -ne 0 -or $revision -ne '499f688c4548e6097264b9847193d40e401341f0') { throw 'Expected gt7-coach revision 499f688.' }
$changes = git -C $source status --porcelain -- gt7coach LICENSE
if ($LASTEXITCODE -ne 0 -or $changes) { throw 'Coach package or license has local edits.' }
$out = [IO.Directory]::CreateDirectory($OutputDirectory).FullName
$stage = [IO.Directory]::CreateDirectory((Join-Path $out ([guid]::NewGuid().ToString()))).FullName
$pack = Join-Path $source 'gt7coach/voicepacks'
pyinstaller --onefile --name gt7-coach --distpath $stage --workpath (Join-Path $stage 'work') --specpath $stage --paths $source --add-data "${pack};gt7coach/voicepacks" (Join-Path $PSScriptRoot 'coach.py')
if ($LASTEXITCODE -ne 0) { throw 'Coach build failed.' }
Copy-Item (Join-Path $source 'LICENSE') (Join-Path $stage 'LICENSE-gt7-coach.txt')
Compress-Archive -Path (Join-Path $stage 'gt7-coach.exe'),(Join-Path $stage 'LICENSE-gt7-coach.txt') -DestinationPath (Join-Path $out 'gt7-coach-windows-x64.zip') -Force

[CmdletBinding()]
param(
    [string]$EnvironmentRoot = (Join-Path $env:LOCALAPPDATA 'runlog\runtime'),
    [string]$OutputDirectory = '',
    [switch]$RefreshLock
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$env:PYTHONNOUSERSITE = '1'
$env:PYTHONDONTWRITEBYTECODE = '1'
foreach ($threadLimitName in @('OMP_NUM_THREADS', 'OMP_THREAD_LIMIT', 'MKL_NUM_THREADS', 'OPENBLAS_NUM_THREADS', 'OPENCV_FOR_THREADS_NUM', 'RAYON_NUM_THREADS', 'UV_THREADPOOL_SIZE')) {
    [Environment]::SetEnvironmentVariable($threadLimitName, '1', 'Process')
}
$frontendRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))
$repositoryRoot = [IO.Path]::GetFullPath((Join-Path $frontendRoot '..'))
$lockFile = Join-Path $frontendRoot 'runtime\requirements-win-py313.lock'
$requirementsFile = Join-Path $repositoryRoot 'backend\requirements.txt'
$requirementsHash = (Get-FileHash -LiteralPath $requirementsFile -Algorithm SHA256).Hash
$startupSource = Join-Path $frontendRoot 'runtime\sitecustomize.py'
$startupHash = (Get-FileHash -LiteralPath $startupSource -Algorithm SHA256).Hash
$pythonVersion = '3.13.17'
$pythonPackageHash = 'DCE409744B088F94C6E37BA41F8100C384C27E029E843237364C602D30D475E5'
$baseDirectory = Join-Path $EnvironmentRoot "python-$pythonVersion"
$basePython = Join-Path $baseDirectory 'tools\python.exe'
$venvDirectory = Join-Path $EnvironmentRoot 'venv-3.13'
$venvPython = Join-Path $venvDirectory 'Scripts\python.exe'
if (-not $OutputDirectory) { $OutputDirectory = Join-Path $frontendRoot '.runtime\python' }
$OutputDirectory = [IO.Path]::GetFullPath($OutputDirectory)
$existingMarker = Join-Path $OutputDirectory 'runlog-runtime.json'
if (-not $RefreshLock -and (Test-Path -LiteralPath $lockFile) -and (Test-Path -LiteralPath $existingMarker)) {
    $existing = Get-Content -LiteralPath $existingMarker -Raw | ConvertFrom-Json
    if ($existing.lock_sha256 -eq (Get-FileHash -LiteralPath $lockFile -Algorithm SHA256).Hash -and
        $existing.python_version -eq $pythonVersion -and $existing.runtime_revision -eq 3 -and $existing.startup_sha256 -eq $startupHash -and $existing.requirements_sha256 -eq $requirementsHash -and
        (Test-Path -LiteralPath (Join-Path $OutputDirectory 'python.exe'))) {
        Write-Host 'Portable Python runtime is current.'
        Write-Output (Join-Path $OutputDirectory 'python.exe')
        return
    }
}
New-Item -ItemType Directory -Path $EnvironmentRoot -Force | Out-Null

function Invoke-Checked([string]$Executable, [string[]]$Arguments) {
    & $Executable @Arguments
    if ($LASTEXITCODE -ne 0) { throw "$Executable exited with code $LASTEXITCODE" }
}

if (-not (Test-Path -LiteralPath $basePython)) {
    $archive = Join-Path $EnvironmentRoot "python-$pythonVersion.nupkg"
    if (-not (Test-Path -LiteralPath $archive)) {
        Write-Host "Downloading private CPython $pythonVersion..."
        Invoke-WebRequest -UseBasicParsing -Uri "https://api.nuget.org/v3-flatcontainer/python/$pythonVersion/python.$pythonVersion.nupkg" -OutFile $archive
    }
    if ((Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash -ne $pythonPackageHash) {
        throw 'Private Python package checksum does not match the pinned release'
    }
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    [IO.Compression.ZipFile]::ExtractToDirectory($archive, $baseDirectory)
}

Invoke-Checked $basePython @('-c', "import struct,sys; assert sys.version_info[:2] == (3,13) and struct.calcsize('P') == 8; print(sys.version)")
if (-not (Test-Path -LiteralPath $venvPython)) {
    Write-Host 'Creating isolated RunLog Python environment...'
    Invoke-Checked $basePython @('-m', 'venv', $venvDirectory)
}

if ($RefreshLock) {
    $report = Join-Path $EnvironmentRoot 'resolved-packages.json'
    Write-Host 'Resolving the Windows CPU runtime and recording wheel hashes...'
    Invoke-Checked $venvPython @('-m', 'pip', '--require-virtualenv', 'install', '--upgrade', '--force-reinstall', '--upgrade-strategy', 'eager', '--only-binary=:all:', '--disable-pip-version-check', '--report', $report,
        '--index-url', 'https://pypi.org/simple', '--extra-index-url', 'https://download.pytorch.org/whl/cpu',
        '-r', (Join-Path $repositoryRoot 'backend\requirements.txt'), 'torch==2.11.0+cpu', 'torchvision==0.26.0+cpu')
    $resolved = Get-Content -LiteralPath $report -Raw | ConvertFrom-Json
    $lines = @('# Windows x64 / CPython 3.13. Generated from verified wheel downloads.',
        '--index-url https://pypi.org/simple', '--extra-index-url https://download.pytorch.org/whl/cpu', '')
    foreach ($package in ($resolved.install | Sort-Object { $_.metadata.name })) {
        $digest = $package.download_info.archive_info.hashes.sha256
        if (-not $digest) {
            $uri = [uri]$package.download_info.url
            if ($uri.Scheme -ne 'https') { throw "Missing verified wheel digest for $($package.metadata.name)" }
            $wheel = Join-Path $EnvironmentRoot ([IO.Path]::GetFileName($uri.AbsolutePath))
            Invoke-WebRequest -UseBasicParsing -Uri $uri -OutFile $wheel
            $digest = (Get-FileHash -LiteralPath $wheel -Algorithm SHA256).Hash.ToLowerInvariant()
        }
        $lines += "$($package.metadata.name)==$($package.metadata.version) --hash=sha256:$digest"
    }
    New-Item -ItemType Directory -Path (Split-Path -Parent $lockFile) -Force | Out-Null
    [IO.File]::WriteAllLines($lockFile, $lines, [Text.UTF8Encoding]::new($false))
}

if (-not (Test-Path -LiteralPath $lockFile)) { throw 'The pinned Windows runtime lockfile is missing' }
$lockHash = (Get-FileHash -LiteralPath $lockFile -Algorithm SHA256).Hash
$installedMarker = Join-Path $venvDirectory 'runlog-lock.sha256'
if (-not (Test-Path -LiteralPath $installedMarker) -or (Get-Content -LiteralPath $installedMarker -Raw).Trim() -ne $lockHash) {
    Write-Host 'Installing pinned packages into the isolated environment...'
    Invoke-Checked $venvPython @('-m', 'pip', '--require-virtualenv', 'install', '--only-binary=:all:', '--disable-pip-version-check', '--require-hashes', '-r', $lockFile)
    Invoke-Checked $venvPython @('-m', 'pip', 'check')
    [IO.File]::WriteAllText($installedMarker, $lockHash)
}

$runtimeMarker = Join-Path $OutputDirectory 'runlog-runtime.json'
if (Test-Path -LiteralPath $runtimeMarker) {
    $current = Get-Content -LiteralPath $runtimeMarker -Raw | ConvertFrom-Json
    if ($current.lock_sha256 -eq $lockHash -and $current.python_version -eq $pythonVersion -and $current.runtime_revision -eq 3 -and $current.startup_sha256 -eq $startupHash -and $current.requirements_sha256 -eq $requirementsHash) {
        Write-Host 'Portable Python runtime is current.'
        Write-Output (Join-Path $OutputDirectory 'python.exe')
        return
    }
}

$expected = [IO.Path]::GetFullPath((Join-Path $frontendRoot '.runtime\python'))
if ($OutputDirectory -ne $expected) { throw "Refusing to replace an unexpected runtime directory: $OutputDirectory" }
Invoke-Checked $venvPython @('-s', (Join-Path $PSScriptRoot 'verify-python-runtime.py'), '--requirements', $requirementsFile)
$assemblyDirectory = Join-Path (Split-Path -Parent $OutputDirectory) ('python-staging-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $assemblyDirectory -Force | Out-Null
Write-Host 'Assembling the portable Python runtime...'
& robocopy.exe (Join-Path $baseDirectory 'tools') $assemblyDirectory /E /COPY:DAT /DCOPY:DAT /R:2 /W:1 /NFL /NDL /NJH /NJS
if ($LASTEXITCODE -ge 8) { throw 'Could not copy the private Python base' }
$sitePackages = Join-Path $assemblyDirectory 'Lib\site-packages'
& robocopy.exe (Join-Path $venvDirectory 'Lib\site-packages') $sitePackages /E /COPY:DAT /DCOPY:DAT /R:2 /W:1 /NFL /NDL /NJH /NJS
if ($LASTEXITCODE -ge 8) { throw 'Could not copy the locked Python packages' }
$portablePython = Join-Path $assemblyDirectory 'python.exe'
Invoke-Checked $basePython @('-B', (Join-Path $PSScriptRoot 'trim-python-runtime.py'), $assemblyDirectory)
Copy-Item -LiteralPath $startupSource -Destination (Join-Path $sitePackages 'sitecustomize.py') -Force
Invoke-Checked $portablePython @('-c', "import fastapi,uvicorn,sqlalchemy,pydantic,anthropic,PIL,cv2,numpy,scipy,winocr,soundcard,torch,torchvision; assert '+cpu' in torch.__version__; print('Portable runtime imports OK')")
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'verify-python-runtime.py') -Destination (Join-Path $assemblyDirectory 'verify-runlog-runtime.py') -Force
Invoke-Checked $portablePython @('-s', (Join-Path $assemblyDirectory 'verify-runlog-runtime.py'), '--requirements', $requirementsFile)
$manifest = @{ runtime_revision = 3; startup_sha256 = $startupHash; python_version = $pythonVersion; lock_sha256 = $lockHash; requirements_sha256 = $requirementsHash; implementation = 'CPython'; architecture = 'x64'; torch = '2.11.0+cpu' } | ConvertTo-Json
[IO.File]::WriteAllText((Join-Path $assemblyDirectory 'runlog-runtime.json'), $manifest, [Text.UTF8Encoding]::new($false))
$previousDirectory = Join-Path (Split-Path -Parent $OutputDirectory) ('python-previous-' + [guid]::NewGuid().ToString('N'))
if ([IO.Path]::GetDirectoryName([IO.Path]::GetFullPath($previousDirectory)) -ne [IO.Path]::GetDirectoryName($expected) -or
    [IO.Path]::GetDirectoryName([IO.Path]::GetFullPath($assemblyDirectory)) -ne [IO.Path]::GetDirectoryName($expected)) {
    throw 'Refusing to move a runtime outside frontend/.runtime'
}
if (Test-Path -LiteralPath $OutputDirectory) { Move-Item -LiteralPath $OutputDirectory -Destination $previousDirectory }
try { Move-Item -LiteralPath $assemblyDirectory -Destination $OutputDirectory }
catch {
    if (Test-Path -LiteralPath $previousDirectory) { Move-Item -LiteralPath $previousDirectory -Destination $OutputDirectory }
    throw
}
if (Test-Path -LiteralPath $previousDirectory) {
    $runtimeRoot = [IO.Path]::GetFullPath((Join-Path $frontendRoot '.runtime'))
    $resolvedPrevious = [IO.Path]::GetFullPath($previousDirectory)
    if ((Split-Path -Parent $resolvedPrevious) -ne $runtimeRoot -or -not (Split-Path -Leaf $resolvedPrevious).StartsWith('python-previous-')) {
        throw 'Refusing to remove an unexpected previous runtime directory'
    }
    try { [IO.Directory]::Delete(('\\?\' + $resolvedPrevious), $true) }
    catch { Write-Warning "The validated runtime is ready; an old build cache remains at $resolvedPrevious" }
}
Write-Host 'Portable Python runtime prepared.'
Write-Output (Join-Path $OutputDirectory 'python.exe')

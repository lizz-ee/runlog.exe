[CmdletBinding()]
param(
    [switch]$SourceFrozen,
    [string]$StagingDirectory = '',
    [int]$ProcessorIndex = -1,
    [string]$RceditDirectory = $env:ELECTRON_BUILDER_RCEDIT_PATH
)

# Run only after Root's full-suite freeze. This stages and verifies; it does
# not launch the app, replace release/, prepare runtimes or rebuild Rust.
$ErrorActionPreference = 'Stop'
$frontendRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))
$repositoryRoot = [IO.Path]::GetFullPath((Join-Path $frontendRoot '..'))
if (-not $SourceFrozen) { throw 'The final source/test freeze must precede staging. Pass -SourceFrozen after that condition is met.' }
if (-not $StagingDirectory) { $StagingDirectory = Join-Path $frontendRoot ('.runtime\package-staging-' + [guid]::NewGuid().ToString('N')) }
$StagingDirectory = [IO.Path]::GetFullPath($StagingDirectory)
$releaseRoot = [IO.Path]::GetFullPath((Join-Path $repositoryRoot 'release'))
if ($StagingDirectory -eq $releaseRoot -or $StagingDirectory.StartsWith($releaseRoot + '\', [StringComparison]::OrdinalIgnoreCase)) { throw 'Staging must not overwrite the existing release' }
if (Test-Path -LiteralPath $StagingDirectory) { throw 'Use a new staging directory; existing output is preserved' }

$node = (Get-Command node.exe -ErrorAction Stop).Source
$npmCli = Join-Path (Split-Path -Parent $node) 'node_modules\npm\bin\npm-cli.js'
$electronDist = Join-Path $frontendRoot 'node_modules\electron\dist'
if (-not $RceditDirectory) { $RceditDirectory = Join-Path $frontendRoot '.runtime\rcedit' }
$RceditDirectory = [IO.Path]::GetFullPath($RceditDirectory)
foreach ($file in @($npmCli, (Join-Path $electronDist 'electron.exe'), (Join-Path $RceditDirectory 'rcedit-x64.exe'),
    (Join-Path $frontendRoot '.runtime\python\python.exe'), (Join-Path $frontendRoot '.runtime\python\runlog-runtime.json'),
    (Join-Path $frontendRoot '.runtime\media-tools\ffmpeg.exe'), (Join-Path $frontendRoot '.runtime\media-tools\ffprobe.exe'),
    (Join-Path $frontendRoot '.runtime\ocr-models\model\craft_mlt_25k.pth'), (Join-Path $frontendRoot '.runtime\ocr-models\model\english_g2.pth'),
    (Join-Path $repositoryRoot 'backend\recorder\target\release\runlog-recorder.exe'))) {
    if (-not (Test-Path -LiteralPath $file -PathType Leaf)) { throw "Required prepared artifact is missing (no download/build fallback): $file" }
}
$runtime = Get-Content -LiteralPath (Join-Path $frontendRoot '.runtime\python\runlog-runtime.json') -Raw | ConvertFrom-Json
if ($runtime.runtime_revision -lt 3 -or $runtime.startup_sha256 -ne (Get-FileHash -LiteralPath (Join-Path $frontendRoot 'runtime\sitecustomize.py') -Algorithm SHA256).Hash) {
    throw 'The prepared private runtime needs the current long-path startup customization'
}
if ($runtime.lock_sha256 -ne (Get-FileHash -LiteralPath (Join-Path $frontendRoot 'runtime\requirements-win-py313.lock') -Algorithm SHA256).Hash -or
    $runtime.requirements_sha256 -ne (Get-FileHash -LiteralPath (Join-Path $repositoryRoot 'backend\requirements.txt') -Algorithm SHA256).Hash) {
    throw 'The prepared private runtime does not match the current requirements and lockfile'
}

function Invoke-Checked([string]$Program, [string[]]$Arguments) {
    & $Program @Arguments
    if ($LASTEXITCODE -ne 0) { throw "$Program exited with code $LASTEXITCODE" }
}

$ownedProcess = [Diagnostics.Process]::GetCurrentProcess()
$previousPriority = $ownedProcess.PriorityClass
$previousAffinity = $ownedProcess.ProcessorAffinity
$availableMask = [BitConverter]::ToUInt64([BitConverter]::GetBytes($previousAffinity.ToInt64()), 0)
if ($ProcessorIndex -lt 0) {
    for ($candidate = 63; $candidate -ge 0; $candidate--) {
        if (($availableMask -band ([UInt64]1 -shl $candidate)) -ne 0) { $ProcessorIndex = $candidate; break }
    }
}
if ($ProcessorIndex -lt 0 -or $ProcessorIndex -gt 63 -or ($availableMask -band ([UInt64]1 -shl $ProcessorIndex)) -eq 0) { throw 'Selected logical processor is outside the current allowed processor group' }
$singleProcessor = [UInt64]1 -shl $ProcessorIndex
$signedMask = [BitConverter]::ToInt64([BitConverter]::GetBytes($singleProcessor), 0)
foreach ($threadLimitName in @('OMP_NUM_THREADS', 'OMP_THREAD_LIMIT', 'MKL_NUM_THREADS', 'OPENBLAS_NUM_THREADS', 'OPENCV_FOR_THREADS_NUM', 'RAYON_NUM_THREADS', 'UV_THREADPOOL_SIZE')) {
    [Environment]::SetEnvironmentVariable($threadLimitName, '1', 'Process')
}
$env:GOMAXPROCS = '1'
$env:CSC_IDENTITY_AUTO_DISCOVERY = 'false'
$env:ELECTRON_BUILDER_RCEDIT_PATH = $RceditDirectory
$env:ELECTRON_BUILDER_COMPRESSION_LEVEL = '0'
$env:NODE_ENV = 'production'
$env:npm_config_update_notifier = 'false'
$env:npm_config_audit = 'false'
$env:npm_config_fund = 'false'
$env:npm_config_offline = 'true'
$env:PYTHONDONTWRITEBYTECODE = '1'
try {
    $ownedProcess.PriorityClass = [Diagnostics.ProcessPriorityClass]::BelowNormal
    $ownedProcess.ProcessorAffinity = [IntPtr]::new($signedMask)
    New-Item -ItemType Directory -Path $StagingDirectory -Force | Out-Null
    Write-Host "Sequential staging on logical processor $ProcessorIndex at BelowNormal: $StagingDirectory"
    Push-Location $frontendRoot
    try {
        Invoke-Checked $node @($npmCli, 'run', 'build')
        Invoke-Checked $node @('scripts\electron-builder-low-impact.js', '--win', '--x64', '--dir', '--publish', 'never',
            '--config.compression=store', '--config.concurrency.jobs=1', '--config.npmRebuild=false',
            '--config.buildDependenciesFromSource=false', '--config.win.signExecutable=false',
            "--config.electronDist=$electronDist", "--config.directories.output=$StagingDirectory")
        $unpacked = Join-Path $StagingDirectory 'win-unpacked'
        Invoke-Checked $node @('scripts\verify-packaged-app.js', '--release-dir', $unpacked)
        @{ stage = 'verified-awaiting-hidden-functional-QA'; unpacked = $unpacked; processor_index = $ProcessorIndex;
            priority = 'BelowNormal'; native_threads = 1; builder_jobs = 1; file_requests = 1; compression = 'store';
            prepared_runtime_lock = $runtime.lock_sha256; existing_release_preserved = $true } |
            ConvertTo-Json | Set-Content -LiteralPath (Join-Path $StagingDirectory 'stage-manifest.json') -Encoding UTF8
        Write-Host "Staged verifier passed. Hidden functional QA must target: $unpacked"
        Write-Host 'The existing release has not been replaced.'
    } finally { Pop-Location }
} finally {
    $ownedProcess.ProcessorAffinity = $previousAffinity
    $ownedProcess.PriorityClass = $previousPriority
}

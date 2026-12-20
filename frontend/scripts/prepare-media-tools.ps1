[CmdletBinding()]
param([string]$CacheDirectory = (Join-Path $env:LOCALAPPDATA 'runlog\runtime'))

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$frontendRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))
$output = Join-Path $frontendRoot '.runtime\media-tools'
$manifestPath = Join-Path $frontendRoot 'runtime\media-tools.json'
$manifest = Get-Content -LiteralPath $manifestPath -Raw | ConvertFrom-Json
$version = $manifest.version
$checksum = $manifest.sha256
$current = $true
foreach ($file in $manifest.files.PSObject.Properties) {
    $filePath = Join-Path $output $file.Name
    if (-not (Test-Path -LiteralPath $filePath) -or (Get-FileHash -LiteralPath $filePath -Algorithm SHA256).Hash -ne $file.Value) { $current = $false }
}
if ($current -and (Test-Path -LiteralPath (Join-Path $output 'LICENSE'))) {
    Copy-Item -LiteralPath $manifestPath -Destination (Join-Path $output 'runlog-media-tools.json') -Force
    Write-Host 'Private FFmpeg tools are ready.'
    return
}
New-Item -ItemType Directory -Path $CacheDirectory -Force | Out-Null
$archive = Join-Path $CacheDirectory "ffmpeg-$version.zip"
if (-not (Test-Path -LiteralPath $archive)) {
    Write-Host "Downloading pinned FFmpeg $version tools..."
    Invoke-WebRequest -UseBasicParsing -Uri $manifest.source -OutFile $archive
}
if ((Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash -ne $checksum) {
    throw 'FFmpeg archive checksum does not match the published release'
}
Add-Type -AssemblyName System.IO.Compression.FileSystem
New-Item -ItemType Directory -Path $output -Force | Out-Null
$zip = [IO.Compression.ZipFile]::OpenRead($archive)
try {
    foreach ($name in @('ffmpeg.exe', 'ffprobe.exe', 'LICENSE', 'README.txt')) {
        $entry = $zip.Entries | Where-Object { $_.Name -eq $name } | Select-Object -First 1
        if (-not $entry) { throw "FFmpeg archive is missing $name" }
        [IO.Compression.ZipFileExtensions]::ExtractToFile($entry, (Join-Path $output $name), $true)
    }
} finally { $zip.Dispose() }
Copy-Item -LiteralPath $manifestPath -Destination (Join-Path $output 'runlog-media-tools.json') -Force
foreach ($tool in @('ffmpeg.exe', 'ffprobe.exe')) {
    if ((Get-FileHash -LiteralPath (Join-Path $output $tool) -Algorithm SHA256).Hash -ne $manifest.files.$tool) { throw "$tool checksum mismatch" }
    $versionOutput = & (Join-Path $output $tool) -version
    if ($LASTEXITCODE -ne 0) { throw "$tool could not run" }
    Write-Host $versionOutput[0]
}

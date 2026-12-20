[CmdletBinding()]
param([string]$CacheDirectory = (Join-Path $env:LOCALAPPDATA 'runlog\runtime'))

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$frontendRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))
$manifestPath = Join-Path $frontendRoot 'runtime\ocr-models.json'
$manifest = Get-Content -LiteralPath $manifestPath -Raw | ConvertFrom-Json
$output = Join-Path $frontendRoot '.runtime\ocr-models'
$modelDirectory = Join-Path $output 'model'
New-Item -ItemType Directory -Path $modelDirectory -Force | Out-Null
New-Item -ItemType Directory -Path (Join-Path $output 'user_network') -Force | Out-Null
[IO.File]::WriteAllText((Join-Path $output 'user_network\.keep'), '')
New-Item -ItemType Directory -Path $CacheDirectory -Force | Out-Null
Add-Type -AssemblyName System.IO.Compression.FileSystem
foreach ($model in $manifest.models) {
    if ([IO.Path]::GetFileName($model.filename) -ne $model.filename) { throw 'Invalid model filename' }
    $destination = Join-Path $modelDirectory $model.filename
    if ((Test-Path -LiteralPath $destination) -and (Get-FileHash -LiteralPath $destination -Algorithm SHA256).Hash -eq $model.sha256) { continue }
    $cachedModel = Join-Path $env:USERPROFILE ('.EasyOCR\model\' + $model.filename)
    if ((Test-Path -LiteralPath $cachedModel) -and (Get-FileHash -LiteralPath $cachedModel -Algorithm SHA256).Hash -eq $model.sha256) {
        Copy-Item -LiteralPath $cachedModel -Destination $destination -Force
    } else {
        $archive = Join-Path $CacheDirectory ($model.filename + '.zip')
        Write-Host "Downloading pinned OCR model $($model.filename)..."
        Invoke-WebRequest -UseBasicParsing -Uri $model.url -OutFile $archive
        $zip = [IO.Compression.ZipFile]::OpenRead($archive)
        try {
            $entry = $zip.Entries | Where-Object { $_.Name -eq $model.filename } | Select-Object -First 1
            if (-not $entry) { throw 'OCR archive is missing its model' }
            [IO.Compression.ZipFileExtensions]::ExtractToFile($entry, $destination, $true)
        } finally { $zip.Dispose() }
    }
    if ((Get-FileHash -LiteralPath $destination -Algorithm SHA256).Hash -ne $model.sha256) {
        Remove-Item -LiteralPath $destination -Force
        throw "OCR model checksum mismatch: $($model.filename)"
    }
}
Copy-Item -LiteralPath $manifestPath -Destination (Join-Path $output 'runlog-ocr-models.json') -Force
Write-Host 'Pinned English OCR models are ready for offline use.'

[CmdletBinding()]
param()
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$frontendRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))
$cacheRoot = Join-Path $frontendRoot '.runtime'
$archive = Join-Path $cacheRoot 'rcedit-windows-2_0_0.zip'
$output = Join-Path $cacheRoot 'rcedit'
# Pinned by installed app-builder-lib/toolsets/windows.js win-codesign@1.1.0.
$expected = 'c66591ebe0919c60231f0bf79ff223e6504bfa69bc13edc1fa8bfc6177b73402'
$url = 'https://github.com/electron-userland/electron-builder-binaries/releases/download/win-codesign%401.1.0/rcedit-windows-2_0_0.zip'
$ownedProcess = [Diagnostics.Process]::GetCurrentProcess()
$previousPriority = $ownedProcess.PriorityClass
try {
    $ownedProcess.PriorityClass = [Diagnostics.ProcessPriorityClass]::BelowNormal
    New-Item -ItemType Directory -Path $cacheRoot -Force | Out-Null
    if (-not (Test-Path -LiteralPath $archive)) { Invoke-WebRequest -UseBasicParsing -Uri $url -OutFile $archive -TimeoutSec 60 }
    if ((Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash -ne $expected) { throw 'Pinned rcedit archive checksum mismatch' }
    New-Item -ItemType Directory -Path $output -Force | Out-Null
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $zip = [IO.Compression.ZipFile]::OpenRead($archive)
    try {
        foreach ($filename in @('rcedit-x64.exe', 'rcedit-x86.exe')) {
            $entry = $zip.Entries | Where-Object { $_.Name -eq $filename } | Select-Object -First 1
            if (-not $entry) { throw "Pinned rcedit archive is missing $filename" }
            [IO.Compression.ZipFileExtensions]::ExtractToFile($entry, (Join-Path $output $filename), $true)
        }
    } finally { $zip.Dispose() }
    Write-Output $output
} finally { $ownedProcess.PriorityClass = $previousPriority }

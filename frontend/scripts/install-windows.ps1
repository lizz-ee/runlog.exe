[CmdletBinding()]
param([switch]$DryRun, [switch]$NoPause)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$frontendRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))
$repositoryRoot = [IO.Path]::GetFullPath((Join-Path $frontendRoot '..'))
$releaseDirectory = Join-Path $repositoryRoot 'release'
$executable = Join-Path $releaseDirectory 'win-unpacked\runlog.exe'
$localRoot = [IO.Path]::GetFullPath((Join-Path $env:LOCALAPPDATA 'runlog'))
$cacheDirectory = Join-Path $localRoot 'installer-cache'
$configurationRoot = Join-Path $env:APPDATA 'runlog'
$utf8 = [Text.UTF8Encoding]::new($false)

function Invoke-Checked([string]$Program, [string[]]$Arguments) {
    & $Program @Arguments
    if ($LASTEXITCODE -ne 0) { throw "$Program exited with code $LASTEXITCODE" }
}

function Get-ContainedPath([string]$Target, [string]$Parent) {
    $resolved = [IO.Path]::GetFullPath($Target)
    $root = [IO.Path]::GetFullPath($Parent).TrimEnd([IO.Path]::DirectorySeparatorChar)
    if (-not $resolved.StartsWith($root + [IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase)) {
        throw "Refusing to move outside the intended installer directory: $resolved"
    }
    return $resolved
}

function Get-NodeDirectory {
    $command = Get-Command node.exe -ErrorAction SilentlyContinue
    if ($command) {
        $version = & $command.Source -p 'process.versions.node'
        if ($LASTEXITCODE -eq 0 -and [version]$version -ge [version]'22.12.0') {
            $directory = Split-Path -Parent $command.Source
            if (Test-Path -LiteralPath (Join-Path $directory 'npm.cmd')) { return $directory }
        }
    }
    $version = '24.19.0'
    $hash = '57f71ab3652e797d84acddc79c81cc9ff1c6ddb2a1974cdb83f00fee9bff4c73'
    $archive = Join-Path $cacheDirectory "node-$version.zip"
    $directory = Join-Path $cacheDirectory "node-v$version-win-x64"
    if (-not (Test-Path -LiteralPath (Join-Path $directory 'node.exe'))) {
        Write-Host "Downloading private Node.js $version..."
        if (-not (Test-Path -LiteralPath $archive)) {
            Invoke-WebRequest -UseBasicParsing -Uri "https://nodejs.org/dist/v$version/node-v$version-win-x64.zip" -OutFile $archive
        }
        if ((Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash -ne $hash) { throw 'Node.js archive checksum mismatch' }
        Add-Type -AssemblyName System.IO.Compression.FileSystem
        [IO.Compression.ZipFile]::ExtractToDirectory($archive, $cacheDirectory)
    }
    return $directory
}

function Get-Cargo {
    $cargo = Get-Command cargo.exe -ErrorAction SilentlyContinue
    $rust = Get-Command rustc.exe -ErrorAction SilentlyContinue
    if ($cargo -and $rust) {
        $version = (& $rust.Source --version) -split ' '
        if ($LASTEXITCODE -eq 0 -and [version]($version[1].Split('-')[0]) -ge [version]'1.88.0') { return $cargo.Source }
    }
    Write-Host 'Preparing private Rust 1.93.0 build tools...'
    $env:CARGO_HOME = Join-Path $localRoot 'build-tools\cargo'
    $env:RUSTUP_HOME = Join-Path $localRoot 'build-tools\rustup'
    $bootstrap = Join-Path $cacheDirectory 'rustup-init.exe'
    if (-not (Test-Path -LiteralPath $bootstrap)) {
        Invoke-WebRequest -UseBasicParsing -Uri 'https://static.rust-lang.org/rustup/dist/x86_64-pc-windows-msvc/rustup-init.exe' -OutFile $bootstrap
    }
    $bootstrapHash = (Invoke-WebRequest -UseBasicParsing -Uri 'https://static.rust-lang.org/rustup/dist/x86_64-pc-windows-msvc/rustup-init.exe.sha256').Content.Trim().Split(' ')[0]
    if ((Get-FileHash -LiteralPath $bootstrap -Algorithm SHA256).Hash -ne $bootstrapHash) { throw 'Rust bootstrap checksum mismatch' }
    Invoke-Checked $bootstrap @('-y', '--no-modify-path', '--profile', 'minimal', '--default-toolchain', '1.93.0')
    $env:PATH = (Join-Path $env:CARGO_HOME 'bin') + ';' + $env:PATH
    return (Join-Path $env:CARGO_HOME 'bin\cargo.exe')
}

function Test-BuildPrerequisites {
    if ([Environment]::OSVersion.Version.Build -lt 19041) { throw 'RunLog requires Windows 10 build 19041 or newer' }
    $vswhere = Join-Path ${env:ProgramFiles(x86)} 'Microsoft Visual Studio\Installer\vswhere.exe'
    $compiler = ''
    if (Test-Path -LiteralPath $vswhere) {
        $compiler = & $vswhere -latest -products '*' -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath
    }
    $sdk = Get-ItemProperty -LiteralPath 'HKLM:\SOFTWARE\Microsoft\Windows Kits\Installed Roots' -ErrorAction SilentlyContinue
    $configuredCompiler = Get-Command link.exe -ErrorAction SilentlyContinue
    if (-not $compiler -and -not $configuredCompiler) {
        throw 'The recorder requires Visual Studio Build Tools with Desktop development with C++ and a Windows 10/11 SDK. Install those build prerequisites, then rerun install.bat. Your existing application will remain available.'
    }
    if (-not $sdk.KitsRoot10 -and -not $env:WindowsSdkDir) {
        throw 'A Windows 10/11 SDK was not found. Add it through Visual Studio Build Tools, then rerun install.bat.'
    }
}

function Stop-RunningPackage {
    $running = @(Get-CimInstance Win32_Process -Filter "Name = 'runlog.exe'" | Where-Object {
        $_.ExecutablePath -and [IO.Path]::GetFullPath($_.ExecutablePath) -eq $executable
    })
    if (-not (Test-Path -LiteralPath $executable)) { return }
    Write-Host 'Finalizing capture in the running application...'
    # Let the verified running app finalize with its in-memory credential.
    # The installer never reads or prints the encrypted backend token.
    $request = Start-Process -FilePath $executable -ArgumentList '--quit-for-update' -WindowStyle Hidden -PassThru
    if (-not $request.WaitForExit(55000)) { throw 'RunLog did not complete its owned backend shutdown; the existing release has been preserved.' }
    if ($request.ExitCode -ne 0) { throw 'RunLog could not authenticate/stop its previous backend; the existing release has been preserved.' }
    foreach ($instance in $running) {
        $process = Get-Process -Id $instance.ProcessId -ErrorAction SilentlyContinue
        if ($process) {
            $process.WaitForExit(55000) | Out-Null
            if (-not $process.HasExited) {
                throw 'The running application did not finish shutting down. Close it after capture completes, then rerun install.bat.'
            }
        }
    }
    $pidRecordPath = Join-Path $configurationRoot 'backend.pid'
    if (Test-Path -LiteralPath $pidRecordPath) {
        $pidRecord = Get-Content -LiteralPath $pidRecordPath -Raw | ConvertFrom-Json
        if (($pidRecord.pid -is [int] -or $pidRecord.pid -is [long]) -and $pidRecord.pid -gt 0 -and $pidRecord.pid -le [int]::MaxValue) {
            $remaining = Get-CimInstance Win32_Process -Filter "ProcessId = $($pidRecord.pid)" -ErrorAction SilentlyContinue
            $expectedScript = [IO.Path]::GetFullPath((Join-Path (Split-Path -Parent $executable) 'resources\backend\run.py'))
            if ($remaining.CommandLine -and $remaining.CommandLine.IndexOf($expectedScript, [StringComparison]::OrdinalIgnoreCase) -ge 0) {
                throw 'The owned backend is still running after the update shutdown request. The existing release has been preserved.'
            }
        }
    }
}

if ($DryRun) {
    Write-Host "RunLog installer dry run for $repositoryRoot"
    Write-Host 'Checks Node.js >=22.12 and Rust >=1.88, creates a private CPython/venv, and installs wheel-hash-locked CPU dependencies.'
    Write-Host 'Uses npm ci and cargo build --locked, verifies a staged package, and preserves the previous release before replacement.'
    Write-Host 'Running captures are finalized through the verified RunLog API before closing their application.'
    exit 0
}

$result = 0
$backup = ''
$published = $false
try {
    Write-Host 'runlog.exe installer'
    if (-not [Environment]::Is64BitOperatingSystem) { throw 'The Windows build requires a 64-bit operating system' }
    New-Item -ItemType Directory -Path $cacheDirectory -Force | Out-Null
    Test-BuildPrerequisites
    $nodeDirectory = Get-NodeDirectory
    $env:PATH = "$nodeDirectory;$env:PATH"
    $npm = Join-Path $nodeDirectory 'npm.cmd'
    $node = Join-Path $nodeDirectory 'node.exe'
    $cargo = Get-Cargo
    & (Join-Path $PSScriptRoot 'prepare-python-runtime.ps1')
    & (Join-Path $PSScriptRoot 'prepare-media-tools.ps1')
    & (Join-Path $PSScriptRoot 'prepare-ocr-models.ps1')
    $privatePython = Join-Path $frontendRoot '.runtime\python\python.exe'

    Push-Location (Join-Path $repositoryRoot 'backend\recorder')
    try {
        Write-Host 'Building the recorder from the committed Cargo lockfile...'
        Invoke-Checked $cargo @('build', '--release', '--locked')
        if (-not (Test-Path -LiteralPath 'target\release\runlog-recorder.exe')) { throw 'Cargo succeeded without producing the recorder executable' }
    } finally { Pop-Location }

    $staging = Get-ContainedPath (Join-Path $cacheDirectory ('package-' + [guid]::NewGuid().ToString('N'))) $cacheDirectory
    Push-Location $frontendRoot
    try {
        Invoke-Checked $npm @('ci', '--ignore-scripts', '--loglevel=error')
        Invoke-Checked $node @('node_modules\electron\install.js')
        Invoke-Checked $npm @('run', 'build')
        $env:CSC_IDENTITY_AUTO_DISCOVERY = 'false'
        Invoke-Checked $npm @('exec', '--', 'electron-builder', '--win', '--dir', '--publish', 'never', "--config.directories.output=$staging")
        Invoke-Checked $node @('scripts\verify-packaged-app.js', '--release-dir', (Join-Path $staging 'win-unpacked'))
    } finally { Pop-Location }

    $expectedRelease = [IO.Path]::GetFullPath((Join-Path $repositoryRoot 'release'))
    if ([IO.Path]::GetFullPath($releaseDirectory) -ne $expectedRelease -or -not $staging.StartsWith($cacheDirectory + [IO.Path]::DirectorySeparatorChar)) {
        throw 'Refusing to publish outside the expected release and installer-cache directories'
    }
    Stop-RunningPackage
    if (Test-Path -LiteralPath $releaseDirectory) {
        $backup = Get-ContainedPath (Join-Path $localRoot ('install-backups\release-' + (Get-Date -Format 'yyyyMMdd-HHmmss') + '-' + [guid]::NewGuid().ToString('N'))) $localRoot
        New-Item -ItemType Directory -Path (Split-Path -Parent $backup) -Force | Out-Null
        Move-Item -LiteralPath $releaseDirectory -Destination $backup
        Write-Host "Previous release retained at $backup"
    }
    Move-Item -LiteralPath $staging -Destination $releaseDirectory
    $published = $true
    New-Item -ItemType Directory -Path $configurationRoot -Force | Out-Null
    [IO.File]::WriteAllText((Join-Path $configurationRoot 'python-path'), $privatePython, $utf8)
    $shell = New-Object -ComObject WScript.Shell
    $shortcut = $shell.CreateShortcut((Join-Path $repositoryRoot 'runlog.exe.lnk'))
    $shortcut.TargetPath = $executable
    $shortcut.WorkingDirectory = Split-Path -Parent $executable
    $shortcut.IconLocation = Join-Path $frontendRoot 'electron\icon.ico'
    $shortcut.Save()
    Write-Host 'Install complete. Open runlog.exe.lnk to launch the self-contained application.'
} catch {
    $result = 1
    if ($backup -and (Test-Path -LiteralPath $backup)) {
        try {
            if ($published -and (Test-Path -LiteralPath $releaseDirectory)) {
                $failed = Get-ContainedPath (Join-Path $cacheDirectory ('failed-package-' + [guid]::NewGuid().ToString('N'))) $cacheDirectory
                Move-Item -LiteralPath $releaseDirectory -Destination $failed
            }
            if (-not (Test-Path -LiteralPath $releaseDirectory)) {
                Move-Item -LiteralPath $backup -Destination $releaseDirectory
                Write-Host 'The previous application release was restored.'
            }
        } catch { Write-Warning "Automatic release restore failed; the retained release is at $backup" }
    }
    Write-Error $_ -ErrorAction Continue
    Write-Host 'Installation stopped. Existing media and any retained release remain available.'
} finally {
    if (-not $NoPause) { Read-Host 'Press Enter to close' | Out-Null }
}
exit $result

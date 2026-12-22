param([switch]$Offline, [switch]$SkipSmoke, [switch]$NoInstaller)
$ErrorActionPreference = 'Stop'
if ($PSVersionTable.PSVersion.Major -ge 7) {
    $PSNativeCommandUseErrorActionPreference = $false
}
$root = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $root
$config = Get-Content -LiteralPath "$root\src-tauri\tauri.conf.json" -Encoding UTF8 -Raw | ConvertFrom-Json
if ($config.identifier -ne 'com.spectrumagent.desktop' -or $config.productName -ne 'SpectrumAgent' -or
    $config.bundle.windows.nsis.installMode -ne 'currentUser' -or
    $config.bundle.windows.webviewInstallMode.type -ne 'offlineInstaller') {
    throw 'Unexpected desktop product, install scope or WebView2 mode.'
}
$toolchains = Join-Path $root '.toolchains'
$python = $env:SPECTRUMAGENT_DEV_PYTHON
if (-not $python) {
    $python = @("$toolchains\dev-venv\Scripts\python.exe", "$root\.venv\Scripts\python.exe") |
        Where-Object { Test-Path -LiteralPath $_ -PathType Leaf } | Select-Object -First 1
}
if (-not $python -or -not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw 'Set SPECTRUMAGENT_DEV_PYTHON to a CPython 3.12.13 interpreter with PyInstaller installed.'
}
$python = (Resolve-Path -LiteralPath $python).Path
& $python -c 'import sys; import struct; sys.exit(sys.version) if sys.implementation.name != ''cpython'' or sys.version_info[:3] != (3, 12, 13) or struct.calcsize(''P'') != 8 else None; import PyInstaller'
if ($LASTEXITCODE -ne 0) { throw "CPython 3.12.13 with PyInstaller required: $python" }

$node = @("$toolchains\node24.19.0-npm10.8.2\node.exe", "$toolchains\node-v24.19.0-win-x64\node.exe") |
    Where-Object { Test-Path -LiteralPath $_ -PathType Leaf } | Select-Object -First 1
if (-not $node) { $node = (Get-Command node.exe -CommandType Application | Select-Object -First 1).Source }
$nodeDirectory = Split-Path -Parent $node
$npmCommand = Get-Command npm.cmd -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
$npmCandidates = @(
    "$toolchains\npm-10.8.2\node_modules\npm\bin\npm-cli.js",
    "$nodeDirectory\node_modules\npm\bin\npm-cli.js"
)
if ($nodeDirectory -eq "$toolchains\node24.19.0-npm10.8.2") {
    [array]::Reverse($npmCandidates)
}
if ($npmCommand) {
    $npmCandidates += "$(Split-Path -Parent $npmCommand.Source)\node_modules\npm\bin\npm-cli.js"
}
$npm = $npmCandidates | Where-Object { Test-Path -LiteralPath $_ -PathType Leaf } | Select-Object -First 1
if (-not $npm) { throw "npm-cli.js not found for $node" }
$npmVersion = & $node $npm --version
if ($LASTEXITCODE -ne 0) { throw "npm-cli.js failed: $npm" }
$env:PATH = "$nodeDirectory;$env:PATH"

if (Test-Path -LiteralPath "$root\.cargo-home\registry" -PathType Container) {
    $env:CARGO_HOME = "$root\.cargo-home"
} elseif (-not $env:CARGO_HOME) {
    $env:CARGO_HOME = Join-Path $env:USERPROFILE '.cargo'
}
$env:CARGO_TARGET_DIR = "$root\src-tauri\target"
if (Test-Path -LiteralPath "$toolchains\rustup" -PathType Container) {
    $env:RUSTUP_HOME = "$toolchains\rustup"
    $env:PATH = "$env:CARGO_HOME\bin;$env:PATH"
}
$vcvars = "$toolchains\VSBuildTools\VC\Auxiliary\Build\vcvars64.bat"
if (-not (Test-Path -LiteralPath $vcvars -PathType Leaf)) {
    $vswhere = Join-Path ${env:ProgramFiles(x86)} 'Microsoft Visual Studio\Installer\vswhere.exe'
    if (Test-Path -LiteralPath $vswhere -PathType Leaf) {
        $visualStudio = & $vswhere -latest -products '*' -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath
        if ($visualStudio) { $vcvars = Join-Path $visualStudio 'VC\Auxiliary\Build\vcvars64.bat' }
    }
}
if ((-not (Get-Command cl.exe -ErrorAction SilentlyContinue) -or
     -not (Get-Command link.exe -ErrorAction SilentlyContinue)) -and (Test-Path -LiteralPath $vcvars -PathType Leaf)) {
    $vcEnvironment = & $env:ComSpec /d /c ('call "{0}" >nul && set' -f $vcvars)
    if ($LASTEXITCODE -ne 0) { throw "Failed to initialize x64 MSVC: $vcvars" }
    foreach ($entry in $vcEnvironment) {
        if ($entry -match '^([^=]+)=(.+)$') { [Environment]::SetEnvironmentVariable($Matches[1], $Matches[2]) }
    }
}
foreach ($tool in @('cargo.exe', 'cl.exe', 'link.exe')) {
    if (-not (Get-Command $tool -CommandType Application -ErrorAction SilentlyContinue)) {
        throw "Packaging tool not found: $tool"
    }
}
$tauriTools = "$env:CARGO_TARGET_DIR\.tauri"
$nsis = Join-Path $tauriTools 'NSIS'
$nsisFiles = @(
    'makensis.exe', 'Bin/makensis.exe', 'NSIS.exe', 'Stubs/lzma-x86-unicode', 'Stubs/lzma_solid-x86-unicode',
    'Plugins/x86-unicode/additional/nsis_tauri_utils.dll', 'Include/MUI2.nsh', 'Include/FileFunc.nsh',
    'Include/x64.nsh', 'Include/nsDialogs.nsh', 'Include/WinMessages.nsh', 'Include/Win/COM.nsh',
    'Include/Win/Propkey.nsh', 'Include/Win/RestartManager.nsh'
)
$missing = $nsisFiles | Where-Object { -not (Test-Path -LiteralPath (Join-Path $nsis $_) -PathType Leaf) }
$webview = Get-ChildItem -LiteralPath "$tauriTools\x64" -Filter '*webview2*.exe' -File -Recurse -ErrorAction SilentlyContinue |
    Where-Object Length -GT 10MB | Sort-Object LastWriteTimeUtc -Descending | Select-Object -First 1
$cached = -not $missing -and $webview -and
    ((Get-FileHash -LiteralPath "$nsis\NSIS.exe" -Algorithm SHA1).Hash -eq '6D45D4E8CCF18FE1FDAC9164058F356102A2ECF2') -and
    ((Get-FileHash -LiteralPath "$nsis\Plugins\x86-unicode\additional\nsis_tauri_utils.dll" -Algorithm SHA1).Hash -eq '75197FEE3C6A814FE035788D1C34EAD39349B860')
if ($Offline -and -not $cached) { throw "Offline packaging requires cached NSIS and x64 WebView2 in $tauriTools" }
$cargoArgs = @('--locked')
if ($cached) {
    $env:CARGO_NET_OFFLINE = 'true'
    $cargoArgs += '--offline'
} else {
    Remove-Item Env:CARGO_NET_OFFLINE -ErrorAction SilentlyContinue
}
$env:npm_config_cache = "$root\.npm-cache"
$env:PYTHONIOENCODING = 'utf-8'
$env:PYTHONUTF8 = '1'

$stamp = Get-Date -Format 'yyyyMMdd-HHmmss-fff'
$releaseRoot = Join-Path $root 'artifacts\releases'
foreach ($directory in @((Join-Path $root 'artifacts'), $releaseRoot, "$root\src-tauri", $env:CARGO_TARGET_DIR)) {
    if ((Test-Path -LiteralPath $directory) -and
        ((Get-Item -LiteralPath $directory -Force).Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw "Unexpected linked build directory: $directory"
    }
}
$buildRoot = Join-Path $releaseRoot "$($config.version)-$stamp"
New-Item -ItemType Directory -Path $buildRoot | Out-Null
$env:SPECTRUM_BUILD_ROOT = $buildRoot
# Tauri invokes npm again for beforeBuildCommand. Use the same npm as the
# outer command even when npm-cli.js comes from a standalone npm package.
$shimDirectory = Join-Path $buildRoot 'bin'
New-Item -ItemType Directory -Path $shimDirectory | Out-Null
$env:SPECTRUM_RELEASE_NODE = $node
$env:SPECTRUM_RELEASE_NPM = $npm
Set-Content -LiteralPath "$shimDirectory\npm.cmd" -Encoding ascii -Value @(
    '@echo off', '"%SPECTRUM_RELEASE_NODE%" "%SPECTRUM_RELEASE_NPM%" %*'
)
$env:PATH = "$shimDirectory;$env:PATH"
$env:TEMP = Join-Path $buildRoot 'temp'
$env:TMP = $env:TEMP
New-Item -ItemType Directory -Path $env:TEMP | Out-Null
foreach ($variable in @('RUSTFLAGS', 'CARGO_ENCODED_RUSTFLAGS', 'SPECTRUMAGENT_OPEN_ACCESS',
                         'SPECTRUM_ACCEPTANCE_PROBE', 'SPECTRUM_ENGINE_EXE', 'PYTHONPATH', 'PYTHONHOME')) {
    [Environment]::SetEnvironmentVariable($variable, $null, 'Process')
}
$env:CARGO_PROFILE_RELEASE_DEBUG_ASSERTIONS = 'false'

function Write-Utf8([string]$Path, [string]$Text) {
    [IO.File]::WriteAllText($Path, $Text + [Environment]::NewLine, [Text.UTF8Encoding]::new($false))
}

$tauriConfigArgs = @()
if ($cached) {
    # Tauri 2.12.3 resolves the WebView2 download URL over HTTP even on a cache
    # hit. Suppress that lookup and embed the cached x64 runtime in the same
    # installer branch via a build-local copy of the project's NSIS template.
    $templatePath = Join-Path $buildRoot 'installer-offline.nsi'
    $template = Get-Content -LiteralPath "$root\src-tauri\nsis\installer.nsi" -Encoding UTF8 -Raw
    $webviewPath = $webview.FullName.Replace('$', '$$').Replace('`', '$\`')
    $template = $template.Replace('{{install_webview2_mode}}', 'offlineInstaller').Replace('{{webview2_installer_path}}', $webviewPath)
    if ($config.bundle.windows.webviewInstallMode.silent -eq $false) {
        $template = $template.Replace('{{webview2_installer_args}}', '')
    }
    Write-Utf8 $templatePath $template
    $overrides = @{bundle=@{windows=@{webviewInstallMode=@{type='skip'};nsis=@{template=$templatePath}}}}
    $overridePath = Join-Path $buildRoot 'tauri-offline.json'
    Write-Utf8 $overridePath ($overrides | ConvertTo-Json -Depth 8)
    $tauriConfigArgs = @('--config', $overridePath)
}

function Run-Step([string]$Name, [string]$Executable, [string[]]$Arguments) {
    $script:releaseStep = $Name
    $log = Join-Path $buildRoot "$Name.txt"
    Write-Host "[$Name] $Executable $($Arguments -join ' ')"
    $prevEAP = $ErrorActionPreference
    $stepExit = $null
    $ErrorActionPreference = 'Continue'
    try {
        & $Executable @Arguments > $log 2>&1
        # Only the real exit code decides success. Under Windows PowerShell 5.1
        # any native stderr output (e.g. a Python DeprecationWarning) makes $?
        # false even when the process exited 0.
        $stepExit = $LASTEXITCODE
    } catch {
        $stepExit = -1
    } finally {
        $ErrorActionPreference = $prevEAP
    }
    Get-Content -LiteralPath $log -Tail 12
    if ($null -eq $stepExit -or $stepExit -ne 0) {
        throw "$Name failed (exit $stepExit). Full log: $log"
    }
}

$sourceCommit = git rev-parse HEAD
if ($LASTEXITCODE -ne 0) { throw 'Unable to record the Git source revision.' }
$inputs = [ordered]@{version=$config.version;source_commit=$sourceCommit;build_root=$buildRoot;node=(& $node --version);npm=$npmVersion;python=(& $python --version);cargo=(cargo --version);cargo_offline=($cargoArgs -contains '--offline');features='custom-protocol';freeze_spec='scripts/backend.spec';slim_backend=($env:SPECTRUMAGENT_SLIM_BACKEND -eq '1');signed=$false}
Write-Utf8 "$buildRoot\build-inputs.json" ($inputs | ConvertTo-Json)
# A local release may include authorized, uncommitted work. Record the actual
# bytes, including new source files, rather than identifying it only by HEAD.
$sourceManifestScript = @'
import hashlib, json, subprocess, sys
from pathlib import Path
root, output = map(Path, sys.argv[1:])
names = subprocess.check_output(['git', 'ls-files', '-c', '-o', '--exclude-standard', '-z'], cwd=root).decode('utf-8').split('\0')
entries = []
for name in sorted(set(filter(None, names))):
    path = root / name
    if path.is_file():
        entries.append({'path': name, 'sha256': hashlib.sha256(path.read_bytes()).hexdigest()})
status = subprocess.check_output(['git', 'status', '--porcelain=v1'], cwd=root).decode('utf-8')
output.write_text(json.dumps({'dirty': bool(status), 'status': status, 'files': entries}, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
'@
& $python -c $sourceManifestScript $root "$buildRoot\source-inventory.json"
if ($LASTEXITCODE -ne 0) { throw 'Unable to record the release source inventory.' }
$frozen = "$buildRoot\engine-dist\app"
$bundled = "$env:CARGO_TARGET_DIR\release\resources\backend"
$installerName = "$($config.productName)_$($config.version)_x64-setup.exe"
$resourceHelper = Join-Path $buildRoot 'verify_resources.py'
Copy-Item -LiteralPath "$PSScriptRoot\release_resources.py" -Destination $resourceHelper

function Invoke-ReleaseResource([string]$Operation) {
    Run-Step $Operation $python @('-B',$resourceHelper,$Operation,$root,$frozen,$buildRoot)
}

$releaseStep = 'acquire-release-lock'
$primary = $null
$recovery = [Collections.Generic.List[string]]::new()
$lock = $null
$sourceAttempted = $false
$bundleAttempted = $false
$installerAttempted = $false
try {
    try {
        # All packaging runs share Tauri's staging and output names.
        $lock = [IO.File]::Open((Join-Path $releaseRoot 'packaging.lock'), 'OpenOrCreate', 'ReadWrite', 'None')
        Run-Step 'freeze' $python @('-m','PyInstaller','--noconfirm',"$root\scripts\backend.spec")
        $sourceAttempted = $true
        Invoke-ReleaseResource 'stage'
        $bundleAttempted = $true
        Invoke-ReleaseResource 'prepare-bundled'
        if ($NoInstaller) {
            Run-Step 'tauri-build' $node (@($npm,'run','tauri','--','build','--features','custom-protocol','--no-bundle','--ci','--no-binary-patching') + $tauriConfigArgs + @('--') + $cargoArgs)
            Invoke-ReleaseResource 'portable'
        } else {
            $installerAttempted = $true
            Invoke-ReleaseResource 'prepare-installer'
            Run-Step 'tauri-build' $node (@($npm,'run','tauri','--','build','--features','custom-protocol','--bundles','nsis','--ci','--no-binary-patching') + $tauriConfigArgs + @('--') + $cargoArgs)
            Invoke-ReleaseResource 'capture-installer'
            Invoke-ReleaseResource 'bundled'
        }
        $checks = @{}
        if (-not $SkipSmoke) {
            $smoke = Join-Path $buildRoot 'frozen-smoke'
            New-Item -ItemType Directory -Path $smoke | Out-Null
            Run-Step 'frozen-smoke' $python @('-B',"$PSScriptRoot\verify_frozen_backend.py","$frozen\app.exe","$smoke\frozen")
            Run-Step 'bundled-smoke' $python @('-B',"$PSScriptRoot\verify_frozen_backend.py","$bundled\app.exe","$smoke\bundled")
            $releaseStep = 'read-smoke-records'
            foreach ($kind in @('frozen','bundled')) {
                $checks[$kind] = Get-Content -LiteralPath "$smoke\$kind\checks.json" -Raw -Encoding UTF8 | ConvertFrom-Json
            }
        }
        $freeze = Get-Content -LiteralPath "$buildRoot\freeze-inputs.json" -Raw -Encoding UTF8 | ConvertFrom-Json
    } catch {
        $primary = "[$releaseStep] $($_.Exception.Message)"
    } finally {
        if ($sourceAttempted) {
            try { Invoke-ReleaseResource 'restore' }
            catch { $recovery.Add("[restore] $($_.Exception.Message)") }
        }
    }

    if (-not $primary -and $recovery.Count -eq 0) {
        try {
            if ($NoInstaller) {
                $releaseStep = 'portable-zip'
                $portableDir = Join-Path $buildRoot 'portable'
                New-Item -ItemType Directory -Path $portableDir | Out-Null
                $releaseExe = Join-Path $env:CARGO_TARGET_DIR 'release\spectrum-agent.exe'
                $releaseResources = Join-Path $env:CARGO_TARGET_DIR 'release\resources'
                if (-not (Test-Path -LiteralPath $releaseExe -PathType Leaf) -or
                    -not (Test-Path -LiteralPath $releaseResources -PathType Container)) {
                    throw 'Portable release outputs are missing (spectrum-agent.exe or resources)'
                }
                Copy-Item -LiteralPath $releaseExe -Destination $portableDir
                Copy-Item -LiteralPath $releaseResources -Destination $portableDir -Recurse
                $zipName = "$($config.productName)_$($config.version)_x64_portable.zip"
                $zipPath = Join-Path $buildRoot $zipName
                if (Test-Path -LiteralPath $zipPath) { Remove-Item -LiteralPath $zipPath -Force }
                Compress-Archive -Path (Join-Path $portableDir '*') -DestinationPath $zipPath -CompressionLevel Optimal
                $delivery = Get-Item -LiteralPath $zipPath
                $result = [ordered]@{
                    version=$config.version; identifier=$config.identifier; source_commit=$sourceCommit
                    portable_zip=$delivery.FullName; bytes=$delivery.Length
                    sha256=(Get-FileHash -LiteralPath $delivery.FullName -Algorithm SHA256).Hash
                    installer='not built (NoInstaller)'
                    resource_inventory='passed'; source_resources_restored=$true
                    freeze=$freeze; frozen_smoke=$(if ($SkipSmoke) { 'skipped' } else { $checks.frozen }); bundled_smoke=$(if ($SkipSmoke) { 'skipped' } else { $checks.bundled })
                    manual_installed_ui='not performed'; signed=$false; build_root=$buildRoot
                }
            } else {
                Invoke-ReleaseResource 'deliver'
                $releaseStep = 'release-record'
                $delivery = Get-Item -LiteralPath (Join-Path $buildRoot $installerName)
                $result = [ordered]@{
                    version=$config.version; identifier=$config.identifier; source_commit=$sourceCommit
                    installer=$delivery.FullName; bytes=$delivery.Length
                    sha256=(Get-FileHash -LiteralPath $delivery.FullName -Algorithm SHA256).Hash
                    resource_inventory='passed'; source_resources_restored=$true
                    nsis_includes_catalog=$true; nsis_offline_webview2=$true
                    freeze=$freeze; frozen_smoke=$(if ($SkipSmoke) { 'skipped' } else { $checks.frozen }); bundled_smoke=$(if ($SkipSmoke) { 'skipped' } else { $checks.bundled })
                    manual_installed_ui='not performed'; signed=$false; build_root=$buildRoot
                }
            }
            $releaseStep = 'release-record'
            $json = $result | ConvertTo-Json -Depth 8
            Write-Utf8 "$buildRoot\release-result.tmp" $json
            [IO.File]::Move("$buildRoot\release-result.tmp", "$buildRoot\release-result.json")
        } catch {
            $primary = "[$releaseStep] $($_.Exception.Message)"
        }
    }
    if ($primary -or $recovery.Count) {
        if ($installerAttempted) {
            try { Invoke-ReleaseResource 'restore-installer' }
            catch { $recovery.Add("[restore-installer] $($_.Exception.Message)") }
        }
        if ($bundleAttempted) {
            try { Invoke-ReleaseResource 'restore-bundled' }
            catch { $recovery.Add("[restore-bundled] $($_.Exception.Message)") }
        }
        $failure = [ordered]@{version=$config.version; primary=$primary; recovery=$recovery.ToArray()}
        try { Write-Utf8 "$buildRoot\release-failure.json" ($failure | ConvertTo-Json -Depth 5) }
        catch { $recovery.Add("[failure-record] $($_.Exception.Message)") }
        throw "Release failed in $buildRoot. $primary $($recovery -join ' | ')"
    }
} finally {
    if ($null -ne $lock) { $lock.Dispose() }
}
Write-Host "SUCCESS: $($delivery.FullName)"
$json

param(
    [ValidateSet('cpu', 'cu121')][string]$Device = 'cpu',
    [string]$Python = '',
    [string]$ModelDirectory = ''
)
$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path $PSScriptRoot -Parent
if (-not $Python) { $Python = Join-Path $projectRoot '.venv/Scripts/python.exe' }
if (-not $ModelDirectory) { $ModelDirectory = Join-Path $projectRoot 'models' }
$ModelDirectory = [IO.Path]::GetFullPath($ModelDirectory)
if (-not (Test-Path -LiteralPath $Python)) { throw 'Install the project Python environment first.' }
$env:SAM2_BUILD_CUDA = '0'
& $Python -m pip install "torch==2.5.1+$Device" "torchvision==0.20.1+$Device" --index-url "https://download.pytorch.org/whl/$Device"
if ($LASTEXITCODE -ne 0) { throw 'PyTorch installation failed.' }
& $Python -m pip install --no-build-isolation -r (Join-Path $projectRoot 'requirements-sam.txt')
if ($LASTEXITCODE -ne 0) { throw 'SAM runtime installation failed.' }
New-Item -ItemType Directory -Path $ModelDirectory -Force | Out-Null
$checkpoint = Join-Path $ModelDirectory 'sam2.1_hiera_tiny.pt'
$expected = '7402e0d864fa82708a20fbd15bc84245c2f26dff0eb43a4b5b93452deb34be69'
if (-not (Test-Path -LiteralPath $checkpoint) -or (Get-FileHash -LiteralPath $checkpoint -Algorithm SHA256).Hash.ToLowerInvariant() -ne $expected) {
    $partial = Join-Path $ModelDirectory 'sam2.1_hiera_tiny.pt.download'
    Invoke-WebRequest -Uri 'https://dl.fbaipublicfiles.com/segment_anything_2/092824/sam2.1_hiera_tiny.pt' -OutFile $partial
    if ((Get-FileHash -LiteralPath $partial -Algorithm SHA256).Hash.ToLowerInvariant() -ne $expected) { throw 'Official SAM checkpoint checksum mismatch.' }
    Move-Item -LiteralPath $partial -Destination $checkpoint -Force
}
Write-Output "SAM 2.1 Tiny installed. Checkpoint: $checkpoint"
Write-Output 'Restart the development backend. Existing release EXEs need a new backend build.'

[CmdletBinding()]
param()

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$VenvRoot = Join-Path $ProjectRoot ".venv"
$VenvPython = Join-Path $VenvRoot "Scripts\python.exe"
$ReadyMarker = Join-Path $VenvRoot ".knu-lms-assistant-ready"
$ProjectFile = Join-Path $ProjectRoot "pyproject.toml"
$EntryPoint = Join-Path $ProjectRoot "run.py"

function Invoke-Checked {
    param(
        [Parameter(Mandatory = $true)]
        [string]$Executable,
        [Parameter(Mandatory = $true)]
        [string[]]$CommandArguments,
        [Parameter(Mandatory = $true)]
        [string]$FailureMessage
    )

    & $Executable @CommandArguments
    if ($LASTEXITCODE -ne 0) {
        throw "$FailureMessage (exit code: $LASTEXITCODE)"
    }
}

function Assert-Python311 {
    param(
        [Parameter(Mandatory = $true)]
        [string]$PythonPath
    )

    $Version = & $PythonPath -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')"
    if ($LASTEXITCODE -ne 0 -or $Version.Trim() -ne "3.11") {
        throw "Python 3.11 가상환경이 필요합니다. 기존 .venv가 다른 버전이면 폴더를 이름 변경한 뒤 다시 실행하세요."
    }
}

if (-not (Test-Path -LiteralPath $ProjectFile -PathType Leaf) -or
    -not (Test-Path -LiteralPath $EntryPoint -PathType Leaf)) {
    throw "프로젝트 루트에서 pyproject.toml 또는 run.py를 찾지 못했습니다."
}

if (-not (Test-Path -LiteralPath $VenvPython -PathType Leaf)) {
    $Launcher = Get-Command "py.exe" -ErrorAction SilentlyContinue
    if ($null -eq $Launcher) {
        throw "Python Launcher(py.exe)를 찾지 못했습니다. Python 3.11을 설치한 뒤 다시 실행하세요."
    }

    Write-Host "[준비] Python 3.11 가상환경을 만듭니다..." -ForegroundColor Cyan
    Invoke-Checked `
        -Executable $Launcher.Source `
        -CommandArguments @("-3.11", "-m", "venv", $VenvRoot) `
        -FailureMessage "Python 3.11 가상환경 생성에 실패했습니다."
}

Assert-Python311 -PythonPath $VenvPython

$NeedsInstall = -not (Test-Path -LiteralPath $ReadyMarker -PathType Leaf)
if (-not $NeedsInstall) {
    $NeedsInstall = (Get-Item -LiteralPath $ProjectFile).LastWriteTimeUtc -gt `
        (Get-Item -LiteralPath $ReadyMarker).LastWriteTimeUtc
}

if ($NeedsInstall) {
    Write-Host "[준비] 실행에 필요한 패키지를 설치합니다..." -ForegroundColor Cyan
    Push-Location $ProjectRoot
    try {
        Invoke-Checked `
            -Executable $VenvPython `
            -CommandArguments @("-m", "pip", "install", "--disable-pip-version-check", "--editable", ".") `
            -FailureMessage "패키지 설치에 실패했습니다. 인터넷 연결과 pip 오류를 확인하세요."
        Set-Content -LiteralPath $ReadyMarker -Value (Get-Date).ToUniversalTime().ToString("O") -Encoding Ascii
    }
    finally {
        Pop-Location
    }
}

Write-Host "[실행] KNU 강의 도우미를 시작합니다." -ForegroundColor Green
& $VenvPython $EntryPoint
if ($LASTEXITCODE -ne 0) {
    throw "프로그램이 오류 코드 $LASTEXITCODE 로 종료되었습니다."
}

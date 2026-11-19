[CmdletBinding()]
param()

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$VenvRoot = Join-Path $ProjectRoot ".venv"
$VenvPython = Join-Path $VenvRoot "Scripts\python.exe"
$SpecFile = Join-Path $ProjectRoot "KNU-LMS-Assistant.spec"
$ExpectedExe = Join-Path $ProjectRoot "dist\KNU 강의 도우미\KNU 강의 도우미.exe"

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
        throw "빌드는 Python 3.11 가상환경에서만 지원합니다. 기존 .venv가 다른 버전이면 폴더를 이름 변경한 뒤 다시 실행하세요."
    }
}

if (-not (Test-Path -LiteralPath $SpecFile -PathType Leaf)) {
    throw "PyInstaller 설정 파일을 찾지 못했습니다: $SpecFile"
}

if (-not (Test-Path -LiteralPath $VenvPython -PathType Leaf)) {
    $Launcher = Get-Command "py.exe" -ErrorAction SilentlyContinue
    if ($null -eq $Launcher) {
        throw "Python Launcher(py.exe)를 찾지 못했습니다. Python 3.11을 설치한 뒤 다시 실행하세요."
    }

    Write-Host "[1/3] Python 3.11 가상환경을 만듭니다..." -ForegroundColor Cyan
    Invoke-Checked `
        -Executable $Launcher.Source `
        -CommandArguments @("-3.11", "-m", "venv", $VenvRoot) `
        -FailureMessage "Python 3.11 가상환경 생성에 실패했습니다."
}

Assert-Python311 -PythonPath $VenvPython

Push-Location $ProjectRoot
try {
    Write-Host "[2/3] 애플리케이션과 빌드 패키지를 설치합니다..." -ForegroundColor Cyan
    Invoke-Checked `
        -Executable $VenvPython `
        -CommandArguments @("-m", "pip", "install", "--disable-pip-version-check", "--editable", ".[build]") `
        -FailureMessage "빌드 패키지 설치에 실패했습니다. 인터넷 연결과 pip 오류를 확인하세요."

    Write-Host "[3/3] 폴더형 Windows 배포본을 만듭니다..." -ForegroundColor Cyan
    Invoke-Checked `
        -Executable $VenvPython `
        -CommandArguments @("-m", "PyInstaller", "--noconfirm", "--clean", $SpecFile) `
        -FailureMessage "PyInstaller 빌드에 실패했습니다."
}
finally {
    Pop-Location
}

if (-not (Test-Path -LiteralPath $ExpectedExe -PathType Leaf)) {
    throw "빌드는 끝났지만 예상한 실행 파일을 찾지 못했습니다: $ExpectedExe"
}

Write-Host "빌드 완료: $ExpectedExe" -ForegroundColor Green
Write-Host "배포할 때는 'dist\KNU 강의 도우미' 폴더 전체를 전달하세요."

if ((Split-Path -Leaf $ProjectRoot) -eq "개발자료" -and
    (Split-Path -Leaf (Split-Path -Parent $ProjectRoot)) -eq "_internal") {
    & (Join-Path $ProjectRoot "publish.ps1")
}

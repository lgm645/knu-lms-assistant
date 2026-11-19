[CmdletBinding()]
param(
    [string]$EngineRoot = (Join-Path $env:LOCALAPPDATA 'KnuLmsAssistant\whisper')
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$EngineRoot = [System.IO.Path]::GetFullPath($EngineRoot)
$enginePython = Join-Path $EngineRoot '.venv\Scripts\python.exe'
$cache = Join-Path $EngineRoot 'models'
if (Test-Path -LiteralPath $EngineRoot) {
    $marker = Join-Path $EngineRoot '.knu-whisper-setup'
    if (-not (Test-Path -LiteralPath $marker -PathType Leaf)) {
        throw 'Choose a new folder. This setup does not modify another Whisper installation.'
    }
} else {
    [System.IO.Directory]::CreateDirectory($EngineRoot) | Out-Null
    $marker = Join-Path $EngineRoot '.knu-whisper-setup'
    Set-Content -LiteralPath $marker -Value 'KNU LMS Assistant Whisper environment' -Encoding Ascii
}

function Invoke-Checked([string]$Program, [string[]]$ArgumentList, [string]$Message) {
    & $Program @ArgumentList
    if ($LASTEXITCODE -ne 0) { throw "$Message (exit code $LASTEXITCODE)" }
}

if (-not (Test-Path -LiteralPath $enginePython -PathType Leaf)) {
    $launcher = Get-Command py.exe -ErrorAction Stop
    Invoke-Checked $launcher.Source @('-3.11-64', '-m', 'venv', (Join-Path $EngineRoot '.venv')) 'Install 64-bit Python 3.11 first'
}

Invoke-Checked $enginePython @('-m', 'pip', 'install', '--disable-pip-version-check',
    'faster-whisper==1.2.1', 'ctranslate2==4.8.2', 'av==18.1.0') 'Whisper dependency installation failed'
$downloadCode = @'
from pathlib import Path
import sys
from huggingface_hub import snapshot_download

snapshot = Path(snapshot_download(
    repo_id="Systran/faster-whisper-large-v3",
    revision="edaa852ec7e145841d8ffdb056a99866b5f0a478",
    cache_dir=sys.argv[1],
    allow_patterns=["config.json", "model.bin", "tokenizer.json",
                    "preprocessor_config.json", "vocabulary.json"],
))
for name in ("config.json", "model.bin", "tokenizer.json"):
    if not (snapshot / name).is_file():
        raise RuntimeError("Model snapshot is incomplete: " + name)
ref = snapshot.parent.parent / "refs" / "main"
ref.parent.mkdir(parents=True, exist_ok=True)
ref.write_text(snapshot.name, encoding="utf-8")
'@
$downloadCode | & $enginePython - $cache
if ($LASTEXITCODE -ne 0) { throw "Whisper model download failed (exit code $LASTEXITCODE)" }
Write-Host "Whisper engine folder: $EngineRoot"
Write-Host 'In the app, select this folder and choose cpu. For cuda, follow docs/whisper.md.'
if ((-not (Get-Command ffmpeg -ErrorAction SilentlyContinue)) -or
    (-not (Get-Command ffprobe -ErrorAction SilentlyContinue))) {
    Write-Host 'Install FFmpeg and FFprobe, then restart the app to refresh PATH.'
}

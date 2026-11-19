# 학습자료 만들기 준비

Windows x64에서 처음 한 번 준비합니다. 전사는 컴퓨터에서 실행됩니다. CPU 모드는 NVIDIA GPU 없이 쓸 수 있지만, 강의 길이와 PC 성능에 따라 전사 시간이 길어집니다.

1. **64비트 Python 3.11**과 Python Launcher를 설치합니다. PowerShell에서 `py -3.11-64 --version`이 동작하는지 확인합니다. [Python Windows 다운로드](https://www.python.org/downloads/windows/)
2. FFmpeg를 설치합니다. WinGet을 쓰면 `winget install --id Gyan.FFmpeg -e`입니다. 새 PowerShell에서 `ffmpeg -version`과 `ffprobe -version`이 동작하는지 확인합니다. [FFmpeg 다운로드](https://ffmpeg.org/download.html#build-windows)
3. 압축을 푼 폴더에서 PowerShell을 열고 아래 명령을 실행합니다. 처음에는 약 3.1 GB의 모델과 Python 패키지를 내려받습니다. 작업 중 영상과 음성을 담을 저장 공간도 필요합니다. [모델 파일](https://huggingface.co/Systran/faster-whisper-large-v3/tree/edaa852ec7e145841d8ffdb056a99866b5f0a478)

   ```powershell
   powershell -NoProfile -ExecutionPolicy Bypass -File .\setup-whisper.ps1
   ```

4. 앱을 다시 열고 **학습자료 만들기**에서 스크립트가 출력한 Whisper 경로를 선택합니다. 기본 위치는 `%LOCALAPPDATA%\KnuLmsAssistant\whisper`입니다. **전사 장치는 `cpu`**를 선택합니다. 강의 언어에 따라 `en`, `ko`, `auto`를 선택한 뒤 시작합니다.

## NVIDIA GPU로 사용할 때

호환 NVIDIA 드라이버와 CUDA 12용 cuBLAS 및 cuDNN 9가 필요합니다. 전사 환경 안의 `cuda_libs` 아래에 런타임의 DLL들을 둡니다. 앱은 그 안에서 `cublas64_12.dll`, `cublasLt64_12.dll`, `cudnn64_9.dll`을 찾아 필요한 폴더를 등록합니다. 다른 설치에서 마련해 둔 동일 구조의 Whisper 환경을 선택할 수도 있습니다. GPU 환경 준비가 끝난 뒤 장치에서 `cuda`를 선택합니다. [faster-whisper GPU 요구사항](https://github.com/SYSTRAN/faster-whisper#gpu)

## 문제가 생기면

- **Whisper Python을 찾지 못함**. 환경의 최상위 폴더를 선택했는지 확인합니다. 해당 폴더 안에 `.venv\Scripts\python.exe`가 있어야 합니다.
- **FFmpeg를 찾지 못함**. 설치 뒤 앱을 완전히 닫고 다시 실행합니다. 새 PowerShell에서도 두 명령이 실행되는지 확인합니다.
- **GPU 또는 모델 준비 실패**. GPU를 따로 준비하지 않았다면 `cpu`를 선택합니다. 다운로드를 중단했다면 같은 폴더를 사용해 설정 스크립트를 다시 실행합니다.
- **전사 도중 작업 중지**. 디스크에 남은 작업 파일은 같은 저장 위치에서 이어서 처리할 수 있습니다.

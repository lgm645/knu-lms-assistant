# 빌드와 배포

64비트 Windows와 Python 3.11 환경에서 저장소를 엽니다. 로컬 소스 실행은 `powershell -NoProfile -ExecutionPolicy Bypass -File .\start.ps1`입니다.

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\build.ps1
.\.venv\Scripts\python.exe -m pip install -e ".[test]"
.\.venv\Scripts\python.exe -m pytest
```

일부 브라우저 테스트에는 Chrome이 필요하고 미디어 테스트에는 FFmpeg가 필요합니다. 실제 Whisper 합성 음성 검사는 `KNU_TEST_STUDY_DEVICE=cpu`, `cuda`, 또는 `both`를 지정할 때만 실행합니다. `KNU_TEST_WHISPER_ROOT`로 사용할 기존 전사 환경을 지정할 수 있습니다.

GitHub 릴리스에는 `dist\KNU 강의 도우미`의 EXE와 `_internal` 전체, `setup-whisper.ps1`, 사용 안내를 하나의 ZIP에 담습니다. 모델, CUDA, 개발용 가상환경, 로그인 프로필, 앱 설정, 처리 DB와 학습자료는 릴리스에 넣지 않습니다.

개인 비공개 저장소에서는 **Settings → Collaborators → Add people**에서 친구의 GitHub 계정을 초대합니다. 초대를 수락한 친구에게 릴리스 링크를 공유하면 됩니다. 개인 저장소의 협업 권한은 소스 접근도 포함합니다. [GitHub 협업자 초대](https://docs.github.com/en/repositories/managing-your-repositorys-settings-and-features/repository-access-and-collaboration/inviting-collaborators-to-a-personal-repository)

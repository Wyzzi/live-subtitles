@echo off
cd /d "%~dp0"
.venv\Scripts\python -m PyInstaller --noconfirm --onefile --windowed --name LiveSubtitles --icon live.ico --add-data "live.ico;." --add-binary "ffmpeg.exe;." --collect-data soundcard --collect-data faster_whisper --collect-all ctranslate2 --collect-all av --collect-all onnxruntime --collect-all onnx_asr --copy-metadata onnx-asr --collect-submodules huggingface_hub --hidden-import _cffi_backend --hidden-import grpc._cython.cygrpc --hidden-import win32crypt --copy-metadata huggingface_hub --copy-metadata tokenizers desktop.py

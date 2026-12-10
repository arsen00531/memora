$ErrorActionPreference="Stop"
& .\.venv\Scripts\python.exe -m PyInstaller --noconfirm --clean --onedir --name engine --distpath build --workpath build/tmp --specpath build --paths . --add-data "$PWD\models\small-int8;models/small-int8" --collect-binaries onnxruntime engine.py
if ($LASTEXITCODE) {throw 'Engine packaging failed'}

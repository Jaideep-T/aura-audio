@echo off
REM ==========================================================================
REM  AURA AUDIO build script
REM    1. creates a virtual environment in .\venv
REM    2. installs requirements.txt
REM    3. renders app.ico and app_logo.png (icon_generator.py, no image files needed)
REM    4. builds dist\AuraAudio\AuraAudio.exe with PyInstaller
REM    5. removes the parts of Qt that are never used
REM
REM  --onedir, never --onefile: a single file has to unpack itself into a temporary
REM  folder on every start.  --noupx: packed files start slower and alarm virus scanners.
REM ==========================================================================
setlocal EnableExtensions
cd /d "%~dp0"

set "PY="
where py >nul 2>nul && set "PY=py -3"
if not defined PY (
    where python >nul 2>nul && set "PY=python"
)
if not defined PY (
    echo [ERROR] Python 3.11+ was not found. Install it from https://www.python.org/downloads/
    echo         and tick "Add python.exe to PATH" during setup.
    exit /b 1
)

%PY% -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)"
if errorlevel 1 (
    echo [ERROR] Python 3.11 or newer is required.
    %PY% --version
    exit /b 1
)

if not exist "venv\Scripts\python.exe" (
    echo [1/5] Creating virtual environment...
    %PY% -m venv venv
    if errorlevel 1 goto :fail
) else (
    echo [1/5] Using existing virtual environment.
)

set "VPY=%~dp0venv\Scripts\python.exe"
set "LIB=venv\Lib\site-packages"

echo [2/5] Installing dependencies...
"%VPY%" -m pip install --upgrade pip
if errorlevel 1 goto :fail
"%VPY%" -m pip install -r requirements.txt
if errorlevel 1 goto :fail

echo [3/5] Generating app.ico and app_logo.png...
"%VPY%" icon_generator.py
if errorlevel 1 goto :fail

echo [4/5] Building AURA AUDIO with PyInstaller...
if exist build rmdir /s /q build
if exist dist\AuraAudio rmdir /s /q dist\AuraAudio 2>nul
if exist dist\AuraAudio\AuraAudio.exe (
    echo [ERROR] dist\AuraAudio\AuraAudio.exe is in use. Quit AURA AUDIO ^(tray icon - Quit^) and run build.bat again.
    exit /b 1
)
REM  scipy (67 MB) is left out.  The equalizer needs one compiled filter of it, which
REM  dsp.py loads from the folder dsp_native together with the helper module it imports.
"%VPY%" -m PyInstaller --noconfirm --clean --windowed --onedir --noupx ^
    --name "AuraAudio" ^
    --icon "app.ico" ^
    --version-file "version_info.txt" ^
    --add-data "app.ico;." ^
    --add-data "app_logo.png;." ^
    --add-binary "%LIB%\scipy\signal\_sosfilt*.pyd;dsp_native" ^
    --add-binary "%LIB%\scipy\_cyutility*.pyd;dsp_native" ^
    --collect-all av ^
    --collect-all sounddevice ^
    --collect-all _sounddevice_data ^
    --collect-submodules mutagen ^
    --hidden-import PySide6.QtNetwork ^
    --hidden-import PySide6.QtMultimedia ^
    --hidden-import numpy ^
    --hidden-import requests ^
    --hidden-import PIL.Image ^
    --hidden-import PIL.JpegImagePlugin ^
    --hidden-import PIL.PngImagePlugin ^
    --hidden-import PIL.WebPImagePlugin ^
    --hidden-import PIL.BmpImagePlugin ^
    --hidden-import PIL.GifImagePlugin ^
    --hidden-import audio_devices ^
    --hidden-import automix ^
    --hidden-import brand ^
    --hidden-import color_engine ^
    --hidden-import cover_art ^
    --hidden-import dsp ^
    --hidden-import icon_generator ^
    --hidden-import lazyload ^
    --hidden-import logger ^
    --hidden-import shortcuts ^
    --hidden-import ui_about ^
    --hidden-import ui_album_grid ^
    --hidden-import ui_command_palette ^
    --hidden-import ui_cover_manager ^
    --hidden-import ui_equalizer ^
    --hidden-import ui_insights ^
    --hidden-import ui_logs ^
    --hidden-import ui_miniplayer ^
    --hidden-import ui_settings ^
    --hidden-import ui_shell ^
    --hidden-import ui_shortcuts ^
    --hidden-import ui_smart_playlist ^
    --hidden-import ui_stage ^
    --hidden-import ui_tag_editor ^
    --hidden-import ui_widgets ^
    --exclude-module PySide6.QtWebEngineCore ^
    --exclude-module PySide6.QtWebEngineWidgets ^
    --exclude-module PySide6.QtQuick ^
    --exclude-module PySide6.QtQml ^
    --exclude-module PySide6.Qt3DCore ^
    --exclude-module PySide6.QtPdf ^
    --exclude-module tkinter ^
    --exclude-module matplotlib ^
    --exclude-module scipy ^
    --exclude-module test ^
    --exclude-module unittest ^
    main.py
if errorlevel 1 goto :fail
if not exist dist\AuraAudio\AuraAudio.exe goto :fail
if not exist dist\AuraAudio\_internal\dsp_native\_sosfilt*.pyd (
    echo [ERROR] The equalizer filter of scipy was not found in %LIB%\scipy.
    goto :fail
)

echo [5/5] Removing unused parts of Qt...
REM  Plugins that pull in QtQuick, QtQml and QtPdf, the software OpenGL renderer (the
REM  program paints with QPainter) and Qt's translations (no translator is installed).
set "QT=dist\AuraAudio\_internal\PySide6"
del /q "%QT%\plugins\platforminputcontexts\qtvirtualkeyboardplugin.dll" "%QT%\plugins\imageformats\qpdf.dll" 2>nul
del /q "%QT%\opengl32sw.dll" "%QT%\Qt6Pdf*.dll" "%QT%\Qt6Quick*.dll" "%QT%\Qt6Qml*.dll" 2>nul
del /q "%QT%\Qt6VirtualKeyboard*.dll" "%QT%\Qt6OpenGL*.dll" 2>nul
if exist "%QT%\translations" rmdir /s /q "%QT%\translations"
REM  QtMultimedia only lists the audio outputs, through its "windows" backend
REM  (audio_devices.py).  Its FFmpeg backend and the second FFmpeg that PySide6 brings
REM  along are never loaded: PyAV in av.libs decodes the music.
del /q "%QT%\plugins\multimedia\ffmpegmediaplugin.dll" "%QT%\Qt6MultimediaQuick*.dll" 2>nul
del /q "%QT%\avcodec-*.dll" "%QT%\avformat-*.dll" "%QT%\avutil-*.dll" "%QT%\swresample-*.dll" "%QT%\swscale-*.dll" 2>nul
if not exist "%QT%\plugins\multimedia\windowsmediaplugin.dll" (
    echo [ERROR] Qt's Windows media backend is missing: the program could not see audio outputs come and go.
    goto :fail
)

echo.
echo Build complete:  %~dp0dist\AuraAudio\AuraAudio.exe
echo Next step: open installer.iss in Inno Setup 6 and press Compile, or run
echo            "%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe" installer.iss
exit /b 0

:fail
echo.
echo [ERROR] Build failed. See the messages above.
exit /b 1

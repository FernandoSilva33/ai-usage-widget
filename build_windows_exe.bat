@echo off
REM Gera um .exe unico (sem console) com PyInstaller. Execute no Windows.
cd /d "%~dp0"
python -m pip install --user --upgrade pyinstaller pillow || goto :err
python -m PyInstaller --noconfirm --onefile --windowed --name AIUsageWidget --add-data "assets;assets" ai_usage_widget.py || goto :err
echo.
echo Gerado: dist\AIUsageWidget.exe
echo Para iniciar com o Windows:  dist\AIUsageWidget.exe --install-autostart
goto :eof
:err
echo Falha na geracao do executavel.
exit /b 1

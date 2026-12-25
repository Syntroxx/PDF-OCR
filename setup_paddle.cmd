@echo off
rem Sets up PaddleOCR for the accuracy "Best": a separate Python environment with PaddleOCR in the folder "paddle" next to
rem PDF-OCR.exe. Downloads a good 900 MB from the internet (pypi.org); when it reads for the first time, PaddleOCR also
rem downloads its models (about 130 MB) to %USERPROFILE%\.paddlex.
rem Needed: Python 3.12 (64-bit). If it is missing, this script offers to install it with winget.
rem The environment only works on this computer (it refers to its Python). Copy the program folder to the hard disk
rem first, because setup and start take much longer from a USB stick.
rem To remove it, delete the folder "paddle" and %USERPROFILE%\.paddlex.
setlocal
chcp 65001 >nul
cd /d "%~dp0"
if not exist paddle_requirements.txt (
    echo The file paddle_requirements.txt is missing. Please keep the whole program folder together.
    goto :end
)
rem The packages in paddle_requirements.txt exist for exactly Python 3.12 (64-bit). With another version the installation
rem fails with a misleading message. Check: return code 0 only with 3.12, 64-bit.
set "CHECK=import sys; sys.exit(sys.version_info[:2] != (3, 12) or sys.maxsize.bit_length() != 63)"
set "TRIAL=import paddle, paddleocr"
if exist paddle\Scripts\python.exe goto :present
call :find_python
if not defined PYTHON call :install_python
if not defined PYTHON goto :end
%PYTHON% -m venv paddle
if not exist paddle\Scripts\python.exe (
    echo The Python environment could not be created in the folder "paddle".
    goto :end
)
goto :packages

:present
paddle\Scripts\python -c "%CHECK%" 2>nul || (
    echo The folder "paddle" was created with another version of Python or on another computer.
    echo Please delete the folder "paddle" and start this script again.
    goto :end
)
paddle\Scripts\python -c "%TRIAL%" >nul 2>nul && (
    echo The folder "paddle" is already set up.
    goto :end
)
echo The folder "paddle" is incomplete. The installation continues.

:packages
paddle\Scripts\python -m pip install --upgrade pip
rem Exactly the tested versions of all packages (paddle_requirements.txt), not the latest ones
paddle\Scripts\python -m pip install -r paddle_requirements.txt
if errorlevel 1 (
    echo The installation failed ^(internet connection?^).
    echo Start this script again to continue it.
    goto :end
)
rem Only a start shows whether everything is there: PaddlePaddle needs the Visual C++ runtime by Microsoft (vcomp140.dll),
rem which not every Windows has. Without it the switch would be there, but the program would go on without PaddleOCR.
rem The trial runs silently (it always prints warnings); the error message comes from a second attempt.
paddle\Scripts\python -c "%TRIAL%" >nul 2>nul || (
    paddle\Scripts\python -c "%TRIAL%"
    echo.
    echo PaddleOCR is installed but does not start ^(see the message above^). Usually the Visual C++ runtime is missing.
    echo Please install it from Microsoft and start this script again:
    echo   https://aka.ms/vs/17/release/vc_redist.x64.exe
    goto :end
)
echo.
echo Done. You can now choose the accuracy "Best" in the program.
:end
pause
exit /b

:find_python
rem First the Python launcher "py", then a "python" on the search path, then the default folders of the installer: it is there
rem even without launcher and search path, and this window only finds a Python that has just been installed there.
set "PYTHON="
py -3.12 -c "%CHECK%" >nul 2>nul && (
    set "PYTHON=py -3.12"
    exit /b
)
python -c "%CHECK%" >nul 2>nul && (
    set "PYTHON=python"
    exit /b
)
for %%p in ("%LOCALAPPDATA%\Programs\Python\Python312\python.exe" "%ProgramFiles%\Python312\python.exe") do (
    if exist %%p %%p -c "%CHECK%" >nul 2>nul && (
        set PYTHON=%%p
        exit /b
    )
)
exit /b

:install_python
echo Python 3.12 ^(64-bit^) was not found on this computer.
where winget >nul 2>nul || goto :python_by_hand
choice /c YN /n /m "Install it now with winget (a good 25 MB)? [Y/N] "
if not "%errorlevel%"=="1" goto :python_by_hand
winget install -e --id Python.Python.3.12 --scope user --accept-package-agreements --accept-source-agreements
call :find_python
if defined PYTHON exit /b
echo Python 3.12 cannot be found after the installation.
:python_by_hand
echo.
echo Please install Python 3.12.10 and start this script again:
echo   https://www.python.org/ftp/python/3.12.10/python-3.12.10-amd64.exe
echo python.org no longer offers newer 3.12 versions as a Windows installer.
exit /b

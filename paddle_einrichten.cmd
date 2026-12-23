@echo off
rem Richtet PaddleOCR für die Genauigkeit "Maximal" ein: eine eigene Python-Umgebung mit PaddleOCR im Ordner "paddle" neben
rem PDF-OCR.exe. Lädt gut 900 MB aus dem Internet (pypi.org); beim ersten Lesen holt PaddleOCR zusätzlich
rem seine Modelle (ca. 130 MB) nach %USERPROFILE%\.paddlex.
rem Voraussetzung: Python 3.12 (64 Bit). Fehlt es, bietet das Skript an, es mit winget zu installieren.
rem Die Umgebung gilt nur für diesen Rechner (sie verweist auf dessen Python): Den Programmordner vorher
rem auf die Festplatte kopieren, vom USB-Stick dauern Einrichtung und Start viel länger.
rem Entfernen: den Ordner "paddle" und %USERPROFILE%\.paddlex löschen.
setlocal
chcp 65001 >nul
cd /d "%~dp0"
if not exist paddle_versionen.txt (
    echo Die Datei paddle_versionen.txt fehlt - bitte den ganzen Programmordner zusammen lassen.
    goto :ende
)
rem Die Pakete in paddle_versionen.txt gibt es genau für Python 3.12 (64 Bit) – mit einer anderen Version
rem scheitert die Installation mit einer irreführenden Meldung. Prüfung: Rückgabewert 0 nur bei 3.12, 64 Bit.
set "PRUEFUNG=import sys; sys.exit(sys.version_info[:2] != (3, 12) or sys.maxsize.bit_length() != 63)"
set "STARTPROBE=import paddle, paddleocr"
if exist paddle\Scripts\python.exe goto :vorhanden
call :python_suchen
if not defined PYTHON call :python_installieren
if not defined PYTHON goto :ende
%PYTHON% -m venv paddle
if not exist paddle\Scripts\python.exe (
    echo Die Python-Umgebung ließ sich im Ordner "paddle" nicht anlegen.
    goto :ende
)
goto :pakete

:vorhanden
paddle\Scripts\python -c "%PRUEFUNG%" 2>nul || (
    echo Der Ordner "paddle" wurde mit einer anderen Python-Version oder auf einem anderen Rechner angelegt.
    echo Bitte den Ordner "paddle" löschen und dieses Skript erneut starten.
    goto :ende
)
paddle\Scripts\python -c "%STARTPROBE%" >nul 2>nul && (
    echo Der Ordner "paddle" ist schon eingerichtet.
    goto :ende
)
echo Der Ordner "paddle" ist unvollständig - die Installation wird fortgesetzt.

:pakete
paddle\Scripts\python -m pip install --upgrade pip
rem Genau die getesteten Versionen aller Pakete (paddle_versionen.txt), nicht die jeweils neuesten
paddle\Scripts\python -m pip install -r paddle_versionen.txt
if errorlevel 1 (
    echo Die Installation ist fehlgeschlagen ^(Internetverbindung?^).
    echo Dieses Skript erneut starten - es setzt die Installation fort.
    goto :ende
)
rem Erst ein Start zeigt, ob alles da ist: PaddlePaddle braucht die Visual-C++-Laufzeit von Microsoft (vcomp140.dll),
rem die nicht auf jedem Windows liegt. Ohne sie erschiene der Schalter, aber der Lauf ginge ohne PaddleOCR weiter.
rem Die Probe läuft still (sie gibt immer Warnungen aus), die Fehlermeldung kommt aus einem zweiten Versuch.
paddle\Scripts\python -c "%STARTPROBE%" >nul 2>nul || (
    paddle\Scripts\python -c "%STARTPROBE%"
    echo.
    echo PaddleOCR ist installiert, startet aber nicht ^(Meldung darüber^). Meist fehlt die Visual-C++-Laufzeit.
    echo Bitte von Microsoft installieren und dieses Skript erneut starten:
    echo   https://aka.ms/vs/17/release/vc_redist.x64.exe
    goto :ende
)
echo.
echo Fertig. Im Programm lässt sich jetzt die Genauigkeit "Maximal" wählen.
:ende
pause
exit /b

:python_suchen
rem Erst der Python-Starter "py", dann ein "python" im Suchpfad, dann die Standardordner des Installers: Dort liegt
rem es auch ohne Starter und Suchpfad, und ein eben installiertes Python kennt dieses Fenster nur dort.
set "PYTHON="
py -3.12 -c "%PRUEFUNG%" >nul 2>nul && (
    set "PYTHON=py -3.12"
    exit /b
)
python -c "%PRUEFUNG%" >nul 2>nul && (
    set "PYTHON=python"
    exit /b
)
for %%p in ("%LOCALAPPDATA%\Programs\Python\Python312\python.exe" "%ProgramFiles%\Python312\python.exe") do (
    if exist %%p %%p -c "%PRUEFUNG%" >nul 2>nul && (
        set PYTHON=%%p
        exit /b
    )
)
exit /b

:python_installieren
echo Python 3.12 ^(64 Bit^) wurde auf diesem Rechner nicht gefunden.
where winget >nul 2>nul || goto :python_von_hand
choice /c JN /n /m "Jetzt mit winget installieren (gut 25 MB)? [J/N] "
if not "%errorlevel%"=="1" goto :python_von_hand
winget install -e --id Python.Python.3.12 --scope user --accept-package-agreements --accept-source-agreements
call :python_suchen
if defined PYTHON exit /b
echo Python 3.12 ist nach der Installation nicht auffindbar.
:python_von_hand
echo.
echo Bitte Python 3.12.10 installieren und dieses Skript erneut starten:
echo   https://www.python.org/ftp/python/3.12.10/python-3.12.10-amd64.exe
echo Neuere 3.12-Versionen gibt es auf python.org nicht mehr als Windows-Installer.
exit /b

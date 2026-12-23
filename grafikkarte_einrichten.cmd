@echo off
rem Richtet "Handschrift mit Grafikkarte" ein: eine eigene Python-Umgebung mit PaddlePaddle für NVIDIA-Grafikkarten
rem (CUDA 12.6) und PaddleOCR im Ordner "paddle_gpu" neben PDF-OCR.exe. Lädt gut 4 GB Pakete aus dem Internet
rem (PaddlePaddle vom Paketserver paddlepaddle.org.cn, alles andere von pypi.org), das Modell PP-DocLayoutV4 für die
rem Seitenaufteilung (0,1 GB, nach paddle_gpu\modelle) und Qwen3.5-9B zum Lesen der Handschrift mit llama.cpp (knapp
rem 8 GB von huggingface.co und github.com, nach paddle_gpu\qwen); zum Schluss liest es eine Probe auf der Grafikkarte.
rem Voraussetzungen: eine NVIDIA-Grafikkarte mit mindestens 12 GB Speicher und aktuellem Treiber und Python 3.12
rem (64 Bit). Fehlt Python, bietet das Skript an, es mit winget zu installieren.
rem War "Handschrift mit Grafikkarte" schon vor Version 1.2.0 eingerichtet, lädt es nur nach, was fehlt (Qwen).
rem Die Umgebung gilt nur für diesen Rechner (sie verweist auf dessen Python): Den Programmordner vorher auf die
rem Festplatte kopieren. Eine abgebrochene Installation setzt das Skript beim nächsten Start fort.
rem Entfernen: den Ordner "paddle_gpu" löschen.
setlocal
chcp 65001 >nul
cd /d "%~dp0"
if not exist grafikkarte_versionen.txt (
    echo Die Datei grafikkarte_versionen.txt fehlt - bitte den ganzen Programmordner zusammen lassen.
    goto :ende
)
set "LESER=quellcode\vl_leser.py"
if not exist "%LESER%" set "LESER=vl_leser.py"
if not exist "%LESER%" (
    echo vl_leser.py fehlt - bitte den ganzen Programmordner zusammen lassen.
    goto :ende
)
set "HOLEN=quellcode\qwen_holen.py"
if not exist "%HOLEN%" set "HOLEN=qwen_holen.py"
if not exist "%HOLEN%" (
    echo qwen_holen.py fehlt - bitte den ganzen Programmordner zusammen lassen.
    goto :ende
)
set "NVIDIA="
where nvidia-smi >nul 2>nul && set "NVIDIA=1"
if exist "%SystemRoot%\System32\nvidia-smi.exe" set "NVIDIA=1"
if not defined NVIDIA (
    echo Keine NVIDIA-Grafikkarte gefunden ^(nvidia-smi fehlt^). "Handschrift mit Grafikkarte" braucht eine
    echo NVIDIA-Grafikkarte mit aktuellem Treiber.
    goto :ende
)
rem Die Pakete in grafikkarte_versionen.txt gibt es genau für Python 3.12 (64 Bit) – mit einer anderen Version
rem scheitert die Installation mit einer irreführenden Meldung. Prüfung: Rückgabewert 0 nur bei 3.12, 64 Bit.
set "PRUEFUNG=import sys; sys.exit(sys.version_info[:2] != (3, 12) or sys.maxsize.bit_length() != 63)"
rem Startprobe: Rückgabewert 0 nur, wenn PaddlePaddle mit CUDA startet und eine Grafikkarte sieht.
set "STARTPROBE=import sys, paddle, paddleocr; sys.exit(not paddle.device.is_compiled_with_cuda() or paddle.device.cuda.device_count() < 1)"
if exist paddle_gpu\Scripts\python.exe goto :vorhanden
call :python_suchen
if not defined PYTHON call :python_installieren
if not defined PYTHON goto :ende
%PYTHON% -m venv paddle_gpu
if not exist paddle_gpu\Scripts\python.exe (
    echo Die Python-Umgebung ließ sich im Ordner "paddle_gpu" nicht anlegen.
    goto :ende
)
goto :pakete

:vorhanden
paddle_gpu\Scripts\python -c "%PRUEFUNG%" 2>nul || (
    echo Der Ordner "paddle_gpu" wurde mit einer anderen Python-Version oder auf einem anderen Rechner angelegt.
    echo Bitte den Ordner "paddle_gpu" löschen und dieses Skript erneut starten.
    goto :ende
)
paddle_gpu\Scripts\python -c "%STARTPROBE%" >nul 2>nul && goto :modelle
echo Der Ordner "paddle_gpu" ist unvollständig - die Installation wird fortgesetzt.

:pakete
paddle_gpu\Scripts\python -m pip install --upgrade pip
rem Genau die getesteten Versionen aller Pakete (grafikkarte_versionen.txt), nicht die jeweils neuesten
paddle_gpu\Scripts\python -m pip install -r grafikkarte_versionen.txt
if errorlevel 1 (
    echo Die Installation ist fehlgeschlagen ^(Internetverbindung?^).
    echo Dieses Skript erneut starten - es setzt die Installation fort.
    goto :ende
)
rem Erst ein Start zeigt, ob PaddlePaddle die Grafikkarte nutzen kann. Die Probe läuft still (sie gibt Warnungen aus),
rem die Fehlermeldung kommt aus einem zweiten Versuch.
paddle_gpu\Scripts\python -c "%STARTPROBE%" >nul 2>nul || (
    paddle_gpu\Scripts\python -c "%STARTPROBE%"
    echo.
    echo PaddlePaddle ist installiert, findet aber keine nutzbare NVIDIA-Grafikkarte ^(Meldung darüber^). Meist ist
    echo der Treiber zu alt: den aktuellen Treiber von nvidia.com installieren und dieses Skript erneut starten.
    echo Fehlt die Visual-C++-Laufzeit von Microsoft: https://aka.ms/vs/17/release/vc_redist.x64.exe
    goto :ende
)

:modelle
rem Qwen: feste Versionen, jede Datei mit Prüfsumme (qwen_holen.py); ein abgebrochener Download geht weiter.
echo.
echo Lade Qwen zum Lesen der Handschrift ^(knapp 8 GB, nur beim ersten Mal^) ...
paddle_gpu\Scripts\python -I -X utf8 "%HOLEN%" paddle_gpu\qwen || (
    echo.
    echo Dieses Skript erneut starten - es lädt weiter, wo es aufgehört hat.
    goto :ende
)
rem Das Modell für die Seitenaufteilung kommt nach paddle_gpu\modelle (aufgebaut wie der PaddleX-Speicher); dort findet das
rem Programm es. Die Probe lädt es beim ersten Mal herunter und liest dann ein Probebild auf der Grafikkarte.
echo.
echo Lese eine Probe auf der Grafikkarte ...
set "PADDLE_PDX_CACHE_HOME=%~dp0paddle_gpu\modelle"
set "QWEN=%~dp0paddle_gpu\qwen"
paddle_gpu\Scripts\python -I -X utf8 "%LESER%" --probe --qwen "%QWEN%\llama-server.exe" "%QWEN%\Qwen3.5-9B-UD-Q4_K_XL.gguf" "%QWEN%\mmproj-F16.gguf" || (
    echo.
    echo Die Probe ist gescheitert ^(Meldung darüber^). Läuft gerade ein Spiel oder ein anderes Programm auf der
    echo Grafikkarte, fehlt oft nur ihr Speicher ^(nötig sind 9 GB^): schließen und dieses Skript erneut starten.
    goto :ende
)
echo.
echo Fertig. Im Programm erscheint jetzt der Schalter "Handschrift mit Grafikkarte" ^(im Folienmodus^).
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

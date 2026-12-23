@echo off
rem Richtet "Handschrift mit Grafikkarte" ein – dasselbe macht der Schalter in den Einstellungen des Programms (teile.py), nur ohne
rem Programmfenster: Pakete für NVIDIA-Grafikkarten (2,3 GB, von paddlepaddle.org.cn und pypi.org), Qwen3.5-9B mit llama.cpp (knapp
rem 8 GB, von huggingface.co und github.com) und das Modell PP-DocLayoutV4 in den Ordner "paddle_gpu"; zum Schluss eine Probe.
rem War es schon vor Version 1.2.0 eingerichtet, fehlt nur Qwen. Eine abgebrochene Einrichtung geht beim nächsten Start weiter.
rem Entfernen: den Ordner "paddle_gpu" löschen.
setlocal
chcp 65001 >nul
title Handschrift mit Grafikkarte einrichten
cd /d "%~dp0"
set "TEILE=quellcode\teile.py"
if not exist "%TEILE%" set "TEILE=teile.py"
if not exist "%TEILE%" (
    echo teile.py fehlt - bitte den ganzen Programmordner zusammen lassen.
    goto :ende
)
set "PYTHON="
for %%p in (paddle\python.exe paddle\Scripts\python.exe) do if exist %%p set "PYTHON=%%p"
if not defined PYTHON (
    echo Zuerst wird der Folienmodus gebraucht: im Programm in den Einstellungen einschalten.
    goto :ende
)
%PYTHON% -I -X utf8 "%TEILE%" vl
if not errorlevel 1 (
    echo.
    echo Fertig. Der Schalter "Handschrift mit Grafikkarte" erscheint beim nächsten Start des Programms.
)
:ende
echo.
pause

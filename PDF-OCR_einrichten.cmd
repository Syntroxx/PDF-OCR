@echo off
rem PDF-OCR einrichten oder aktualisieren: lädt das Grundprogramm der neuesten Version von GitHub (rund 120 MB), entpackt es und legt
rem Verknüpfungen im Startmenü und auf dem Desktop an. Danach fragt das Programm, was noch dazugeladen werden soll: Folienmodus,
rem Formeln, Handschrift mit Grafikkarte. Das geht auch später jederzeit, mit den Schaltern in den Einstellungen.
rem Braucht keine Administratorrechte. Noch einmal gestartet aktualisiert das Skript das Programm; Einstellungen, eigene Wörter und
rem dazugeladene Teile bleiben. Entfernen: den Programmordner und die beiden Verknüpfungen löschen.
setlocal
chcp 65001 >nul
title PDF-OCR einrichten
set "ARBEIT=%TEMP%\PDF-OCR_einrichten"
if not exist "%ARBEIT%" mkdir "%ARBEIT%"
rem Aus dem Programmordner gestartet: mit einer Kopie weiterarbeiten, denn dabei wird auch dieses Skript ersetzt
if exist "%~dp0PDF-OCR.exe" if /i not "%~1"=="--ordner" (
    copy /y "%~f0" "%ARBEIT%\einrichten.cmd" >nul
    "%ARBEIT%\einrichten.cmd" --ordner "%~dp0."
)
rem Nur die Programme von Windows benutzen, nichts aus dem Download-Ordner oder dem Suchpfad
set "PATH=%SystemRoot%\System32;%SystemRoot%\System32\WindowsPowerShell\v1.0"
set "NoDefaultCurrentDirectoryInExePath=1"
cd /d "%USERPROFILE%"
set "ADRESSE=https://github.com/Syntroxx/PDF-OCR/releases/latest/download/PDF-OCR_programm.zip"
if defined PDF_OCR_ADRESSE set "ADRESSE=%PDF_OCR_ADRESSE%"
for %%w in (curl.exe tar.exe) do if not exist "%SystemRoot%\System32\%%w" (
    echo Dieses Windows ist zu alt ^(%%w fehlt^). Es gibt auch eine ZIP zum Entpacken:
    echo   https://github.com/Syntroxx/PDF-OCR/releases/latest
    goto :ende
)

set "ZIEL=%LOCALAPPDATA%\Programs\PDF-OCR"
if /i "%~1"=="--ordner" (
    for %%o in ("%~2") do set "ZIEL=%%~fo"
    goto :ordner_fertig
)
echo PDF-OCR kommt in den Ordner
echo   %ZIEL%
set "EINGABE="
set /p "EINGABE=Enter = einverstanden, sonst anderen Ordner eingeben: "
if not defined EINGABE goto :ordner_fertig
set "EINGABE=%EINGABE:"=%"
for %%o in ("%EINGABE%") do set "ZIEL=%%~fo"
for %%o in ("%ZIEL%") do if /i not "%%~nxo"=="PDF-OCR" set "ZIEL=%ZIEL%\PDF-OCR"
:ordner_fertig
set "NEU=1"
if exist "%ZIEL%\PDF-OCR.exe" set "NEU="

:laeuft_noch
rem Ein laufendes Programm lässt sich nicht zum Schreiben öffnen (geschrieben wird hier nichts)
if not defined NEU 2>nul (>>"%ZIEL%\PDF-OCR.exe" (call )) || (
    echo.
    echo PDF-OCR läuft noch, oder der Ordner ist schreibgeschützt. Bitte das Programm schließen, dann eine Taste drücken.
    pause >nul
    goto :laeuft_noch
)

if exist "%ARBEIT%\neu" rd /s /q "%ARBEIT%\neu"
mkdir "%ARBEIT%\neu" 2>nul
if not exist "%ARBEIT%\neu" (
    echo Der Ordner "%ARBEIT%" lässt sich nicht anlegen.
    goto :ende
)
echo.
echo Lade das Grundprogramm ...
curl.exe -L --fail --retry 5 --retry-delay 2 --progress-bar -o "%ARBEIT%\programm.zip" "%ADRESSE%"
if errorlevel 1 (
    echo.
    echo Das Laden hat nicht geklappt. Internetverbindung prüfen und das Skript noch einmal starten.
    goto :ende
)
echo Entpacke ...
tar.exe -xf "%ARBEIT%\programm.zip" -C "%ARBEIT%\neu"
if errorlevel 1 goto :beschaedigt
if not exist "%ARBEIT%\neu\PDF-OCR\PDF-OCR.exe" goto :beschaedigt

rem Bibliotheken und Quellcode genau wie in der neuen Version, alles andere dazu; die eigenen Wörter nur, wenn es noch keine gibt
set "BEHALTEN="
if exist "%ZIEL%\wordlists\eigene_woerter.txt" set "BEHALTEN=/xf eigene_woerter.txt"
robocopy "%ARBEIT%\neu\PDF-OCR\_internal" "%ZIEL%\_internal" /mir /r:3 /w:2 >nul
if errorlevel 8 goto :kein_platz
robocopy "%ARBEIT%\neu\PDF-OCR\quellcode" "%ZIEL%\quellcode" /mir /r:3 /w:2 >nul
if errorlevel 8 goto :kein_platz
robocopy "%ARBEIT%\neu\PDF-OCR" "%ZIEL%" /e /r:3 /w:2 %BEHALTEN% >nul
if errorlevel 8 goto :kein_platz
rd /s /q "%ARBEIT%\neu"
del "%ARBEIT%\programm.zip"

if not defined NEU (
    echo Fertig: PDF-OCR ist aktualisiert.
    start "" "%ZIEL%\PDF-OCR.exe"
    exit /b 0
)
powershell -NoProfile -Command "$w = New-Object -ComObject WScript.Shell; foreach ($o in 'Programs', 'Desktop') { $v = $w.CreateShortcut([Environment]::GetFolderPath($o) + '\PDF-OCR.lnk'); $v.TargetPath = $env:ZIEL + '\PDF-OCR.exe'; $v.WorkingDirectory = $env:ZIEL; $v.Save() }"
if errorlevel 1 echo Die Verknüpfungen ließen sich nicht anlegen. Das Programm liegt in %ZIEL%
echo Fertig. PDF-OCR startet und fragt, was noch dazugeladen werden soll.
start "" "%ZIEL%\PDF-OCR.exe" --einrichten
exit /b 0

:beschaedigt
echo Die geladene Datei ist beschädigt. Bitte das Skript noch einmal starten.
goto :ende
:kein_platz
echo Das Programm ließ sich nicht nach "%ZIEL%" kopieren ^(zu wenig Platz oder schreibgeschützt^).
:ende
echo.
pause
exit /b 1

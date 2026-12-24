; Installer für PDF-OCR (Inno Setup 7). Wird von build_portable.py übersetzt, mit
;   Version, Quelle (fertiger Programmordner), Ziel (Ausgabeordner), Pfad (längster Pfad im Programmordner) und je Teil Url, Groesse, Sha
; Installiert für den angemeldeten Benutzer, ohne Administratorrechte. PaddleOCR und die Formelmodelle lädt der Installer selbst; die Handschrift-
; Erkennung (10 GB) lädt danach das Programm, weil es einen unterbrochenen Download fortsetzen kann (erststart.json, pdf_ocr.py).

#define Name "PDF-OCR"
#define Seite "https://github.com/Syntroxx/PDF-OCR"

[Setup]
AppId={{F58C22F7-E70F-4285-800F-0A16B676EB93}
AppName={#Name}
AppVersion={#Version}
AppVerName={#Name} {#Version}
AppPublisher=Syntroxx
AppPublisherURL={#Seite}
AppSupportURL={#Seite}/issues
AppUpdatesURL={#Seite}/releases/latest
VersionInfoVersion={#Version}
DefaultDirName={autopf}\{#Name}
PrivilegesRequired=lowest
SetupArchitecture=x64
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0.17763
DisableProgramGroupPage=yes
ShowLanguageDialog=yes
AlwaysShowComponentsList=yes
WizardStyle=modern dynamic
SetupIconFile={#Quelle}\pdf-ocr.ico
WizardSmallImageFile={#Bild}
WizardSmallImageFileDynamicDark={#Bild}
UninstallDisplayIcon={app}\{#Name}.exe
OutputDir={#Ziel}
OutputBaseFilename={#Name}_Setup
Compression=lzma2/max
SolidCompression=yes
ArchiveExtraction=full

[Languages]
Name: "en"; MessagesFile: "compiler:Default.isl"
Name: "de"; MessagesFile: "compiler:Languages\German.isl"

[CustomMessages]
en.Programm=PDF-OCR with text recognition by Tesseract
de.Programm=PDF-OCR mit der Texterkennung Tesseract
en.Folien=Best accuracy: PaddleOCR for scans, tables and images (downloads {#FolienMB} MB)
de.Folien=Maximale Genauigkeit: PaddleOCR für Scans, Tabellen und Bilder (lädt {#FolienMB} MB)
en.Formeln=Recognize formulas (downloads {#FormelnMB} MB)
de.Formeln=Formeln erkennen (lädt {#FormelnMB} MB)
en.Handschrift=Handwriting on the NVIDIA graphics card (10 GB, downloaded by the program after setup)
de.Handschrift=Handschrift mit der NVIDIA-Grafikkarte (10 GB, lädt das Programm nach der Installation)
en.HandschriftCpu=Handwriting (1.6 GB, downloaded by the program after setup)
de.HandschriftCpu=Handschrift (1,6 GB, lädt das Programm nach der Installation)
en.PfadZuLang=This folder path is too long. Please choose a shorter one.
de.PfadZuLang=Dieser Ordnerpfad ist zu lang. Bitte einen kürzeren wählen.
en.AuchEinstellungen=Also delete your settings and your own word list?
de.AuchEinstellungen=Auch die Einstellungen und die eigene Wortliste löschen?

[Types]
Name: "auswahl"; Description: "{#Name}"; Flags: iscustom

[Components]
Name: "programm"; Description: "{cm:Programm}"; Types: auswahl; Flags: fixed
Name: "folien"; Description: "{cm:Folien}"; Types: auswahl; Flags: checkablealone
Name: "folien\formeln"; Description: "{cm:Formeln}"; Types: auswahl; Flags: dontinheritcheck
Name: "folien\handschrift"; Description: "{cm:Handschrift}"; Check: HatNvidia; Flags: dontinheritcheck
Name: "folien\handschriftcpu"; Description: "{cm:HandschriftCpu}"; Check: not HatNvidia; Flags: dontinheritcheck

[Tasks]
Name: "desktop"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"

[InstallDelete]
; Aufräumen, was frühere Versionen dort hatten; Einstellungen, eigene Wörter und geladene Teile bleiben
Type: filesandordirs; Name: "{app}\_internal"
Type: filesandordirs; Name: "{app}\quellcode"
Type: files; Name: "{app}\*.cmd"

[Files]
Source: "{#Quelle}\*"; DestDir: "{app}"; Excludes: "\paddle,\wordlists\eigene_woerter.txt"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "{#Quelle}\wordlists\eigene_woerter.txt"; DestDir: "{app}\wordlists"; Flags: onlyifdoesntexist uninsneveruninstall
Source: "{#FolienUrl}"; DestName: "{#Name}_teil_folien.zip"; DestDir: "{app}"; ExternalSize: {#FolienGroesse}; Hash: "{#FolienSha}"; \
  Components: folien; Check: Fehlt('paddle\python.exe'); Flags: external download extractarchive ignoreversion recursesubdirs createallsubdirs
Source: "{#FormelnUrl}"; DestName: "{#Name}_teil_formeln.zip"; DestDir: "{app}"; ExternalSize: {#FormelnGroesse}; Hash: "{#FormelnSha}"; \
  Components: folien\formeln; Check: Fehlt('paddle\modelle\official_models\PP-FormulaNet_plus-L'); \
  Flags: external download extractarchive ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\{#Name}"; Filename: "{app}\{#Name}.exe"
Name: "{autodesktop}\{#Name}"; Filename: "{app}\{#Name}.exe"; Tasks: desktop

[Run]
Filename: "{app}\{#Name}.exe"; Description: "{cm:LaunchProgram,{#Name}}"; Flags: nowait postinstall skipifsilent
; Vom Programm gestartet, um es zu aktualisieren (aktualisieren.py): danach wieder öffnen
Filename: "{app}\{#Name}.exe"; Parameters: "--aktualisiert"; Check: NeuStarten; Flags: nowait

[UninstallDelete]
; Was das Programm selbst angelegt hat
Type: filesandordirs; Name: "{app}\paddle"
Type: filesandordirs; Name: "{app}\paddle_gpu"
Type: filesandordirs; Name: "{app}\paddle_gpu.neu"
Type: filesandordirs; Name: "{app}\handschrift"
Type: filesandordirs; Name: "{app}\handschrift.neu"
Type: filesandordirs; Name: "{app}\laden"
Type: filesandordirs; Name: "{app}\entfernt"
Type: files; Name: "{app}\erststart.json"

[Code]
function OpenProcess(Zugriff: DWORD; Erben: BOOL; Nummer: DWORD): THandle; external 'OpenProcess@kernel32.dll stdcall';
function WaitForSingleObject(Griff: THandle; Ms: DWORD): DWORD; external 'WaitForSingleObject@kernel32.dll stdcall';
function CloseHandle(Griff: THandle): BOOL; external 'CloseHandle@kernel32.dll stdcall';

{ Aus dem Programm heraus aktualisiert (/WARTE=Prozessnummer): erst anfangen, wenn es zu ist }
function InitializeSetup: Boolean;
var
  Griff: THandle;
begin
  Griff := OpenProcess($00100000, False, StrToIntDef(ExpandConstant('{param:WARTE|0}'), 0));      { SYNCHRONIZE }
  if Griff <> 0 then begin
    WaitForSingleObject(Griff, 60000);
    CloseHandle(Griff);
  end;
  Result := True;
end;

function NeuStarten: Boolean;
begin
  Result := ExpandConstant('{param:NEUSTART|0}') = '1';
end;

function RegGetValue(Wurzel: Int64; Schluessel, Name: String; Arten: Integer; var Art: Integer; var Wert: Int64; var Laenge: Integer): Integer;
  external 'RegGetValueW@advapi32.dll stdcall';

{ Eine NVIDIA-Grafikkarte, auf der Qwen Platz hat (9 GB)? Wie nvidia_da in folienmodus.py }
function HatNvidia: Boolean;
var
  I, Art, Laenge: Integer;
  Karte, Hersteller: String;
  Speicher: Int64;
begin
  Result := FileExists(ExpandConstant('{sys}\nvidia-smi.exe'));
  if Result then
    for I := 0 to 31 do begin
      Karte := Format('SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}\%.4d', [I]);
      Laenge := 8;
      if RegQueryStringValue(HKLM, Karte, 'ProviderName', Hersteller) and (Hersteller = 'NVIDIA') and
         (RegGetValue(-2147483646, Karte, 'HardwareInformation.qwMemorySize', $40, Art, Speicher, Laenge) = 0) then begin
        Result := Speicher div 1073741824 >= 9;
        if Result then
          Exit;
      end;
    end;
end;

function Fehlt(Pfad: String): Boolean;
begin
  Pfad := ExpandConstant('{app}\') + Pfad;
  Result := not (FileExists(Pfad) or DirExists(Pfad));
end;

function NextButtonClick(CurPageID: Integer): Boolean;
begin
  Result := True;
  if (CurPageID = wpSelectDir) and (Length(WizardDirValue) + 1 + {#Pfad} > 259) then begin
    SuppressibleMsgBox(CustomMessage('PfadZuLang'), mbError, MB_OK, IDOK);
    Result := False;
  end;
end;

var
  Vorgewaehlt: String;

function Wahl(Bestandteil: String; Da: Boolean): String;
begin
  Result := Bestandteil;
  if not Da then
    Result := '!' + Bestandteil;
end;

{ Beim Aktualisieren ist vorgewählt, was da ist, und nicht, was beim letzten Mal gewählt war: Module lassen sich im Programm laden und entfernen }
procedure CurPageChanged(CurPageID: Integer);
var
  Ordner: String;
  Folien: Boolean;
begin
  Ordner := AddBackslash(WizardDirValue);
  if (CurPageID <> wpSelectComponents) or (Ordner = Vorgewaehlt) or (ExpandConstant('{param:COMPONENTS|}') <> '')
     or not FileExists(Ordner + '{#Name}.exe') then
    Exit;
  Vorgewaehlt := Ordner;
  Folien := FileExists(Ordner + 'paddle\python.exe');
  WizardSelectComponents(Wahl('folien', Folien) + ',' +
    Wahl('folien\formeln', Folien and DirExists(Ordner + 'paddle\modelle\official_models\PP-FormulaNet_plus-L')) + ',' +
    Wahl('folien\handschrift', Folien and DirExists(Ordner + 'paddle_gpu\qwen')) + ',' +
    Wahl('folien\handschriftcpu', Folien and DirExists(Ordner + 'handschrift')));
end;

{ Übersicht vor dem Installieren: ohne den Setup-Typ, es gibt nur einen }
function UpdateReadyMemo(Space, NewLine, MemoUserInfoInfo, MemoDirInfo, MemoTypeInfo, MemoComponentsInfo, MemoGroupInfo, MemoTasksInfo: String): String;
begin
  Result := MemoDirInfo + NewLine + NewLine + MemoComponentsInfo;
  if MemoTasksInfo <> '' then
    Result := Result + NewLine + NewLine + MemoTasksInfo;
end;

{ Übergabe an das Programm: die Sprache, wenn sie nicht die von Windows ist, und die Handschrift-Erkennung, die es noch laden soll }
procedure CurStepChanged(CurStep: TSetupStep);
var
  Sprache, Windows, Nachladen: String;
begin
  if CurStep <> ssPostInstall then
    Exit;
  Windows := 'en';
  if (GetUILanguage and $3FF) = $07 then
    Windows := 'de';
  if Fehlt('einstellungen.json') and (ActiveLanguage <> Windows) then
    Sprache := '"sprache": "' + ActiveLanguage + '"';
  if WizardIsComponentSelected('folien\handschrift') and Fehlt('paddle_gpu\qwen') then
    Nachladen := '"nachladen": ["vl"]';
  if WizardIsComponentSelected('folien\handschriftcpu') and Fehlt('handschrift') then
    Nachladen := '"nachladen": ["hs"]';
  if (Sprache <> '') and (Nachladen <> '') then
    Sprache := Sprache + ', ';
  if Sprache + Nachladen <> '' then
    SaveStringToFile(ExpandConstant('{app}\erststart.json'), '{' + Sprache + Nachladen + '}', False);
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
begin
  if (CurUninstallStep = usUninstall) and
     (SuppressibleMsgBox(CustomMessage('AuchEinstellungen'), mbConfirmation, MB_YESNO or MB_DEFBUTTON2, IDNO) = IDYES) then begin
    DeleteFile(ExpandConstant('{app}\einstellungen.json'));
    DeleteFile(ExpandConstant('{app}\wordlists\eigene_woerter.txt'));
  end;
end;

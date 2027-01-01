; Installer for PDF-OCR (Inno Setup 7). Compiled by build_portable.py with
;   Version, Source (finished program folder), Output (folder), LongestPath (in the program folder) and for each part Url, Size, Sha, MB
; Installs for the current user, without administrator rights. The installer itself downloads PaddleOCR and the formula models; the program
; downloads the handwriting recognition (10 GB) afterwards, because it can continue an interrupted download (first_start.json, pdf_ocr.py).
; The names of the components and of the parameters /WARTE and /NEUSTART stay German: Windows remembers the first for updates, and the program
; up to version 2.6 starts the installer with the others.

#define Name "PDF-OCR"
#define Website "https://github.com/Syntroxx/PDF-OCR"

[Setup]
AppId={{F58C22F7-E70F-4285-800F-0A16B676EB93}
AppName={#Name}
AppVersion={#Version}
AppVerName={#Name} {#Version}
AppPublisher=Syntroxx
AppPublisherURL={#Website}
AppSupportURL={#Website}/issues
AppUpdatesURL={#Website}/releases/latest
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
SetupIconFile={#Source}\pdf-ocr.ico
WizardSmallImageFile={#Image}
WizardSmallImageFileDynamicDark={#Image}
UninstallDisplayIcon={app}\{#Name}.exe
OutputDir={#Output}
OutputBaseFilename={#Name}_Setup
Compression=lzma2/max
SolidCompression=yes
ArchiveExtraction=full

[Languages]
Name: "en"; MessagesFile: "compiler:Default.isl"
Name: "de"; MessagesFile: "compiler:Languages\German.isl"

[CustomMessages]
en.Program=PDF-OCR with text recognition by Tesseract
de.Program=PDF-OCR mit der Texterkennung Tesseract
en.Paddle=Best accuracy: PaddleOCR for scans, tables and images (downloads {#PaddleocrMB} MB, the program another 290 MB after setup)
de.Paddle=Maximale Genauigkeit: PaddleOCR für Scans, Tabellen und Bilder (lädt {#PaddleocrMB} MB, das Programm danach noch 290 MB)
en.Formulas=Recognize formulas (downloads {#FormulasMB} MB)
de.Formulas=Formeln erkennen (lädt {#FormulasMB} MB)
en.Handwriting=Handwriting on the NVIDIA graphics card (10 GB, downloaded by the program after setup)
de.Handwriting=Handschrift mit der NVIDIA-Grafikkarte (10 GB, lädt das Programm nach der Installation)
en.HandwritingCpu=Handwriting and formulas (1.6 GB, downloaded by the program after setup)
de.HandwritingCpu=Handschrift und Formeln (1,6 GB, lädt das Programm nach der Installation)
en.Kurrent=Old German handwriting: Kurrent and Sütterlin (1.1 GB, downloaded by the program after setup)
de.Kurrent=Alte deutsche Schrift: Kurrent und Sütterlin (1,1 GB, lädt das Programm nach der Installation)
en.PathTooLong=This folder path is too long. Please choose a shorter one.
de.PathTooLong=Dieser Ordnerpfad ist zu lang. Bitte einen kürzeren wählen.
en.SettingsToo=Also delete your settings and your own word list?
de.SettingsToo=Auch die Einstellungen und die eigene Wortliste löschen?

[Types]
Name: "auswahl"; Description: "{#Name}"; Flags: iscustom

[Components]
Name: "programm"; Description: "{cm:Program}"; Types: auswahl; Flags: fixed
Name: "folien"; Description: "{cm:Paddle}"; Types: auswahl; Flags: checkablealone
Name: "folien\formeln"; Description: "{cm:Formulas}"; Types: auswahl; Flags: dontinheritcheck
Name: "folien\handschrift"; Description: "{cm:Handwriting}"; Check: HasNvidia; Flags: dontinheritcheck
Name: "folien\handschriftcpu"; Description: "{cm:HandwritingCpu}"; Check: not HasNvidia; Flags: dontinheritcheck
Name: "folien\kurrent"; Description: "{cm:Kurrent}"; Flags: dontinheritcheck

[Tasks]
Name: "desktop"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"

[InstallDelete]
; Clean up what earlier versions had there; settings, own words and downloaded modules stay
Type: filesandordirs; Name: "{app}\_internal"
Type: filesandordirs; Name: "{app}\tesseract"
Type: filesandordirs; Name: "{app}\source"
Type: filesandordirs; Name: "{app}\quellcode"
Type: files; Name: "{app}\*.cmd"
Type: files; Name: "{app}\teile.json"
Type: files; Name: "{app}\grafikkarte_versionen.txt"
Type: files; Name: "{app}\wordlists\fachwoerter.txt"
Type: files; Name: "{app}\erststart.json"

[Files]
Source: "{#Source}\*"; DestDir: "{app}"; Excludes: "\paddle,\wordlists\own_words.txt"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "{#Source}\wordlists\own_words.txt"; DestDir: "{app}\wordlists"; Flags: onlyifdoesntexist uninsneveruninstall
Source: "{#PaddleocrUrl}"; DestName: "{#Name}_teil_folien.zip"; DestDir: "{app}"; ExternalSize: {#PaddleocrSize}; Hash: "{#PaddleocrSha}"; \
  Components: folien; Check: Missing('paddle\python.exe'); Flags: external download extractarchive ignoreversion recursesubdirs createallsubdirs
Source: "{#FormulasUrl}"; DestName: "{#Name}_teil_formeln.zip"; DestDir: "{app}"; ExternalSize: {#FormulasSize}; Hash: "{#FormulasSha}"; \
  Components: folien\formeln; Check: Missing('paddle\modelle\official_models\PP-FormulaNet_plus-L'); \
  Flags: external download extractarchive ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\{#Name}"; Filename: "{app}\{#Name}.exe"
Name: "{autodesktop}\{#Name}"; Filename: "{app}\{#Name}.exe"; Tasks: desktop

[Run]
Filename: "{app}\{#Name}.exe"; Description: "{cm:LaunchProgram,{#Name}}"; Flags: nowait postinstall skipifsilent
; Started by the program to update it (updater.py): open it again afterwards
Filename: "{app}\{#Name}.exe"; Parameters: "--updated"; Check: Restart; Flags: nowait

[UninstallDelete]
; What the program itself has created
Type: filesandordirs; Name: "{app}\source"
Type: filesandordirs; Name: "{app}\paddle"
Type: filesandordirs; Name: "{app}\paddle_gpu"
Type: filesandordirs; Name: "{app}\paddle_gpu.neu"
Type: filesandordirs; Name: "{app}\handschrift"
Type: filesandordirs; Name: "{app}\handschrift.neu"
Type: filesandordirs; Name: "{app}\kurrent"
Type: filesandordirs; Name: "{app}\kurrent.neu"
Type: filesandordirs; Name: "{app}\laden"
Type: filesandordirs; Name: "{app}\entfernt"
Type: files; Name: "{app}\first_start.json"

[Code]
function OpenProcess(Access: DWORD; Inherit: BOOL; Id: DWORD): THandle; external 'OpenProcess@kernel32.dll stdcall';
function WaitForSingleObject(Handle: THandle; Ms: DWORD): DWORD; external 'WaitForSingleObject@kernel32.dll stdcall';
function CloseHandle(Handle: THandle): BOOL; external 'CloseHandle@kernel32.dll stdcall';

{ Updated from within the program (/WARTE=process id): only begin when it is closed }
function InitializeSetup: Boolean;
var
  Handle: THandle;
begin
  Handle := OpenProcess($00100000, False, StrToIntDef(ExpandConstant('{param:WARTE|0}'), 0));      { SYNCHRONIZE }
  if Handle <> 0 then begin
    WaitForSingleObject(Handle, 60000);
    CloseHandle(Handle);
  end;
  Result := True;
end;

function Restart: Boolean;
begin
  Result := ExpandConstant('{param:NEUSTART|0}') = '1';
end;

function RegGetValue(Root: Int64; Key, Name: String; Kinds: Integer; var Kind: Integer; var Value: Int64; var Length: Integer): Integer;
  external 'RegGetValueW@advapi32.dll stdcall';

{ An NVIDIA graphics card with enough memory for Qwen (9 GB)? Like has_nvidia in readers.py }
function HasNvidia: Boolean;
var
  I, Kind, Size: Integer;
  Card, Vendor: String;
  Memory: Int64;
begin
  Result := FileExists(ExpandConstant('{sys}\nvidia-smi.exe'));
  if Result then
    for I := 0 to 31 do begin
      Card := Format('SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}\%.4d', [I]);
      Size := 8;
      if RegQueryStringValue(HKLM, Card, 'ProviderName', Vendor) and (Vendor = 'NVIDIA') and
         (RegGetValue(-2147483646, Card, 'HardwareInformation.qwMemorySize', $40, Kind, Memory, Size) = 0) then begin
        Result := Memory div 1073741824 >= 9;
        if Result then
          Exit;
      end;
    end;
end;

function Missing(Name: String): Boolean;
begin
  Name := ExpandConstant('{app}\') + Name;
  Result := not (FileExists(Name) or DirExists(Name));
end;

function NextButtonClick(CurPageID: Integer): Boolean;
begin
  Result := True;
  if (CurPageID = wpSelectDir) and (Length(WizardDirValue) + 1 + {#LongestPath} > 259) then begin
    SuppressibleMsgBox(CustomMessage('PathTooLong'), mbError, MB_OK, IDOK);
    Result := False;
  end;
end;

var
  Preselected: String;

function Choice(Component: String; Present: Boolean): String;
begin
  Result := Component;
  if not Present then
    Result := '!' + Component;
end;

{ For an update, what is there is preselected and not what was chosen last time: modules can be downloaded and removed in the program }
procedure CurPageChanged(CurPageID: Integer);
var
  Folder: String;
  Paddle: Boolean;
begin
  Folder := AddBackslash(WizardDirValue);
  if (CurPageID <> wpSelectComponents) or (Folder = Preselected) or (ExpandConstant('{param:COMPONENTS|}') <> '')
     or not FileExists(Folder + '{#Name}.exe') then
    Exit;
  Preselected := Folder;
  Paddle := FileExists(Folder + 'paddle\python.exe');
  WizardSelectComponents(Choice('folien', Paddle) + ',' +
    Choice('folien\formeln', Paddle and DirExists(Folder + 'paddle\modelle\official_models\PP-FormulaNet_plus-L')) + ',' +
    Choice('folien\handschrift', Paddle and DirExists(Folder + 'paddle_gpu\qwen')) + ',' +
    Choice('folien\handschriftcpu', Paddle and DirExists(Folder + 'handschrift')) + ',' +
    Choice('folien\kurrent', Paddle and DirExists(Folder + 'kurrent')));
end;

{ Summary before installing: without the setup type, there is only one }
function UpdateReadyMemo(Space, NewLine, MemoUserInfoInfo, MemoDirInfo, MemoTypeInfo, MemoComponentsInfo, MemoGroupInfo, MemoTasksInfo: String): String;
begin
  Result := MemoDirInfo + NewLine + NewLine + MemoComponentsInfo;
  if MemoTasksInfo <> '' then
    Result := Result + NewLine + NewLine + MemoTasksInfo;
end;

{ Own word list from version 2.6 or earlier: it only gets its new name }
procedure KeepOwnWords;
var
  Folder: String;
begin
  Folder := ExpandConstant('{app}\wordlists\');
  if FileExists(Folder + 'eigene_woerter.txt') and not FileExists(Folder + 'own_words.txt') then
    RenameFile(Folder + 'eigene_woerter.txt', Folder + 'own_words.txt');
end;

var
  NewPaddle: Boolean;                                                    { PaddleOCR was not there before }

procedure Add(var List: String; Name: String);
begin
  if List <> '' then
    List := List + ', ';
  List := List + '"' + Name + '"';
end;

{ Handed over to the program: the language if it is not the one of Windows, and what it still has to download }
procedure CurStepChanged(CurStep: TSetupStep);
var
  Language, Windows, ToDownload: String;
begin
  if CurStep = ssInstall then begin
    KeepOwnWords;
    NewPaddle := Missing('paddle\python.exe');
  end;
  if CurStep <> ssPostInstall then
    Exit;
  Windows := 'en';
  if (GetUILanguage and $3FF) = $07 then
    Windows := 'de';
  if Missing('settings.json') and Missing('einstellungen.json') and (ActiveLanguage <> Windows) then      { (the second up to version 2.6) }
    Language := '"language": "' + ActiveLanguage + '"';
  { PaddleOCR for the graphics unit; in an update the program only points it out. Next to Qwen it is not needed }
  if WizardIsComponentSelected('folien') and NewPaddle and not WizardIsComponentSelected('folien\handschrift') then
    Add(ToDownload, 'paddleocr');
  if WizardIsComponentSelected('folien\handschrift') and Missing('paddle_gpu\qwen') then
    Add(ToDownload, 'vl');
  if WizardIsComponentSelected('folien\handschriftcpu') and Missing('handschrift') then
    Add(ToDownload, 'hw');
  if WizardIsComponentSelected('folien\kurrent') and Missing('kurrent') then
    Add(ToDownload, 'kurrent');
  if ToDownload <> '' then
    ToDownload := '"to_download": [' + ToDownload + ']';
  if (Language <> '') and (ToDownload <> '') then
    Language := Language + ', ';
  if Language + ToDownload <> '' then
    SaveStringToFile(ExpandConstant('{app}\first_start.json'), '{' + Language + ToDownload + '}', False);
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
begin
  if (CurUninstallStep = usUninstall) and
     (SuppressibleMsgBox(CustomMessage('SettingsToo'), mbConfirmation, MB_YESNO or MB_DEFBUTTON2, IDNO) = IDYES) then begin
    DeleteFile(ExpandConstant('{app}\settings.json'));
    DeleteFile(ExpandConstant('{app}\einstellungen.json'));
    DeleteFile(ExpandConstant('{app}\wordlists\own_words.txt'));
    DeleteFile(ExpandConstant('{app}\wordlists\eigene_woerter.txt'));
  end;
end;

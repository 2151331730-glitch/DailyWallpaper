; installer.iss -- Mural 每日壁纸 installer.
; The packaged build answers to Mural, the source tree to DailyWallpaper: the
; uninstaller deletes the Run value, the logon task (via --forget) and the
; credential slots *by name*, so a shared name let an install+uninstall wipe the
; source build's autostart and keys (see dailywallpaper/identity.py).
; Build: "C:\Users\win11\AppData\Local\Programs\Inno Setup 6\ISCC.exe" installer.iss

#define MyAppName "Mural 每日壁纸"
#define MyAppVersion "1.2.4"
#define MyAppPublisher "郭欣哈"
#define MyAppExeName "Mural.exe"
; A trial build can package a payload frozen elsewhere without touching the
; release one: ISCC /DPayloadDir=build\trial\dist\Mural /Obuild\trial installer.iss
#ifndef PayloadDir
  #define PayloadDir "dist\Mural"
#endif

[Setup]
AppId={{8F3C9E2A-4B71-4C2D-9E55-1A2B3C4D5E6F}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
DefaultDirName={localappdata}\Programs\Mural
; The folder follows the name; an upgrade must not land in the old one.
UsePreviousAppDir=no
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
OutputDir=dist
OutputBaseFilename=Mural-Setup-{#MyAppVersion}
SetupIconFile=packaging\icon.ico
UninstallDisplayIcon={app}\{#MyAppExeName}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible

[Languages]
Name: "chinese"; MessagesFile: "packaging\ChineseSimplified.isl"
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式"; GroupDescription: "附加图标："
Name: "autostart"; Description: "开机自动启动"; GroupDescription: "启动选项："
Name: "darktaskbar"; Description: "将任务栏和搜索框改成深色（适配深色壁纸）"; GroupDescription: "外观选项："
Name: "likeseed"; Description: "把我已订阅的 Wallpaper Engine 壁纸标记为喜欢（8 分），让推荐一上来就懂我的口味"; GroupDescription: "初始评分："

[InstallDelete]
; An upgrade copies over same-named files and leaves everything else alone, so
; a payload dropped in an older release (an old `dailywallpaper-0.1.0.dist-info`,
; a Qt plugin no longer shipped) stayed in `_internal` forever. The bundled
; metadata is what `--version` and the about box read, and with two of them the
; old one won: an upgrade from 0.1.x to 1.0.1 still reported 0.1.0. The whole
; payload is rebuilt from source on every release, so clear it before copying.
; User data lives in {localappdata}\Mural and is untouched.
Type: filesandordirs; Name: "{app}\_internal"

[Files]
Source: "{#PayloadDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "docs\STEAM_SETUP.md"; DestDir: "{app}\docs"; Flags: ignoreversion

[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "启动 {#MyAppName}"; Flags: nowait postinstall skipifsilent

[Code]
const
  WM_SETTINGCHANGE = $001A;
  SMTO_ABORTIFHUNG = $0002;

function SendMessageTimeoutW(hWnd: HWND; Msg: UINT; wParam: Longint;
  lParam: Longint; fuFlags: UINT; uTimeout: UINT;
  var lpdwResult: DWORD): Longint;
  external 'SendMessageTimeoutW@user32.dll stdcall';

procedure ApplyDarkTaskbar();
var
  ignored: DWORD;
  original: Cardinal;
begin
  { Remember the old value so uninstall can put the user's theme back.
    A missing value means Windows' default (light); nothing to save. }
  if RegQueryDWordValue(HKCU,
       'Software\Microsoft\Windows\CurrentVersion\Themes\Personalize',
       'SystemUsesLightTheme', original) then
    RegWriteDWordValue(HKCU, 'Software\Mural',
      'OrigSystemUsesLightTheme', original);
  { Both writes can be refused (the Search key is owned by SYSTEM on some
    machines). Inno raises on a refused RegWrite*, so each one is guarded:
    an install must never stop with an error dialog because of a theme. }
  try
    RegWriteDWordValue(HKCU,
      'Software\Microsoft\Windows\CurrentVersion\Themes\Personalize',
      'SystemUsesLightTheme', 0);
  except
  end;
  try
    RegWriteDWordValue(HKCU,
      'Software\Microsoft\Windows\CurrentVersion\Search',
      'SearchboxTaskbarMode', 1);
  except
  end;
  { Broadcast a settings change so the shell re-reads the theme. }
  SendMessageTimeoutW(HWND_BROADCAST, WM_SETTINGCHANGE, 0, 0,
    SMTO_ABORTIFHUNG, 1000, ignored);
end;

var
  SeedPage: TInputOptionWizardPage;
  WePage: TInputOptionWizardPage;
  SteamPage: TWizardPage;
  SteamStatus: TNewStaticText;
  SteamKeyEdit: TNewEdit;
  SteamStoreButton: TNewButton;
  SteamStoreUrl: String;

const
  WeAppId = '431960';
  SteamKeyUrl = 'https://steamcommunity.com/dev/apikey';

{ ---- 关联 Steam -------------------------------------------------------
  The app finds Steam on its own at first launch; this page only shows the
  user what it will find, sends them to the right Steam page when Wallpaper
  Engine is missing, and takes the optional Web API key up front instead of
  in a dialog after the first wallpaper. Nothing here is required. }

function SteamRoot(): String;
var
  Path: String;
begin
  Result := '';
  if not RegQueryStringValue(HKCU, 'Software\Valve\Steam', 'SteamPath', Path) then
    if not RegQueryStringValue(HKLM32, 'SOFTWARE\Valve\Steam', 'InstallPath', Path) then
      Path := '';
  StringChangeEx(Path, '/', '\', True);
  if (Path <> '') and DirExists(Path) then
    Result := RemoveBackslashUnlessRoot(Path);
end;

function SteamAccount(): String;
var
  Name: String;
begin
  { The login name Steam signs in with automatically: what "linked" means to
    the user. Empty when nobody chose "remember me". }
  if not RegQueryStringValue(HKCU, 'Software\Valve\Steam', 'AutoLoginUser',
       Name) then
    Name := '';
  Result := Name;
end;

function WeDirIn(Library: String): String;
var
  Dir: String;
begin
  Result := '';
  Dir := AddBackslash(Library) + 'steamapps\common\wallpaper_engine';
  if FileExists(Dir + '\wallpaper32.exe') or FileExists(Dir + '\wallpaper64.exe') then
    Result := Dir;
end;

function FindWallpaperEngine(Root: String): String;
var
  Lines: TArrayOfString;
  I, Q: Integer;
  Line, Value: String;
begin
  { Same search as steam_env.library_folders: the main library first, then
    every "path" listed in libraryfolders.vdf. }
  Result := '';
  if Root = '' then
    Exit;
  Result := WeDirIn(Root);
  if Result <> '' then
    Exit;
  if not LoadStringsFromFile(Root + '\steamapps\libraryfolders.vdf', Lines) then
    Exit;
  for I := 0 to GetArrayLength(Lines) - 1 do
  begin
    Line := Trim(Lines[I]);
    if Pos('"path"', Line) <> 1 then
      Continue;
    Value := Trim(Copy(Line, 7, Length(Line)));
    if (Length(Value) < 2) or (Value[1] <> '"') then
      Continue;
    Value := Copy(Value, 2, Length(Value) - 1);
    Q := Pos('"', Value);
    if Q > 0 then
      Value := Copy(Value, 1, Q - 1);
    StringChangeEx(Value, '\\', '\', True);
    Result := WeDirIn(Value);
    if Result <> '' then
      Exit;
  end;
end;

procedure RefreshSteamStatus();
var
  Root, Account, WeDir, Text: String;
begin
  Root := SteamRoot();
  Account := SteamAccount();
  WeDir := FindWallpaperEngine(Root);
  if Root = '' then
  begin
    Text := 'Steam：没有找到。' + #13#10 +
      '动态壁纸和创意工坊需要 Steam 上的 Wallpaper Engine（约 ¥19）；' +
      '不装也能用，只换静态图。';
    SteamStoreButton.Caption := '打开 Wallpaper Engine 商店页';
    SteamStoreUrl := 'https://store.steampowered.com/app/' + WeAppId + '/';
  end
  else
  begin
    Text := 'Steam：已找到（' + Root + '）';
    if Account <> '' then
      Text := Text + #13#10 + '登录账号：' + Account
    else
      Text := Text + #13#10 + '登录账号：没有记住登录，打开 Steam 登录一次即可';
    { steam:// opens the page inside the client the user is signed in to,
      which is where buying and subscribing happen anyway. }
    if WeDir <> '' then
    begin
      Text := Text + #13#10 +
        'Wallpaper Engine：已安装，已订阅的创意工坊壁纸会自动加入候选。';
      SteamStoreButton.Caption := '去创意工坊订阅更多壁纸';
      SteamStoreUrl := 'steam://url/SteamWorkshopPage/' + WeAppId;
    end
    else
    begin
      Text := Text + #13#10 + 'Wallpaper Engine：没有安装（Steam 商店约 ¥19）；' +
        '装好后程序下次启动会自动找到它。';
      SteamStoreButton.Caption := '在 Steam 打开 Wallpaper Engine';
      SteamStoreUrl := 'steam://store/' + WeAppId;
    end;
  end;
  SteamStatus.Caption := Text;
end;

procedure OpenUrl(Url: String);
var
  ErrorCode: Integer;
begin
  if not ShellExec('open', Url, '', '', SW_SHOWNORMAL, ewNoWait, ErrorCode) then
    MsgBox('没能打开：' + Url, mbInformation, MB_OK);
end;

procedure SteamStoreClick(Sender: TObject);
begin
  OpenUrl(SteamStoreUrl);
end;

procedure SteamKeyClick(Sender: TObject);
begin
  OpenUrl(SteamKeyUrl);
end;

procedure SteamRefreshClick(Sender: TObject);
begin
  RefreshSteamStatus();
end;

function IsHexKey(Key: String): Boolean;
var
  I: Integer;
begin
  { steam_key.looks_valid: 32 hexadecimal characters. }
  Result := Length(Key) = 32;
  if not Result then
    Exit;
  for I := 1 to Length(Key) do
    if Pos(Key[I], '0123456789abcdefABCDEF') = 0 then
    begin
      Result := False;
      Exit;
    end;
end;

function SteamKey(): String;
begin
  if (SteamKeyEdit = nil) or WizardSilent then
    Result := ''
  else
    Result := Trim(SteamKeyEdit.Text);
end;

procedure CreateSteamPage(AfterID: Integer);
var
  KeyButton, RefreshButton: TNewButton;
  KeyLabel, KeyNote: TNewStaticText;
  Top: Integer;
begin
  SteamPage := CreateCustomPage(AfterID,
    '关联 Steam（可选）',
    '用上你在 Steam 上的 Wallpaper Engine 和创意工坊订阅。不关联也能正常使用。');

  SteamStatus := TNewStaticText.Create(SteamPage);
  SteamStatus.Parent := SteamPage.Surface;
  SteamStatus.AutoSize := False;
  SteamStatus.WordWrap := True;
  SteamStatus.Left := 0;
  SteamStatus.Top := 0;
  SteamStatus.Width := SteamPage.SurfaceWidth;
  SteamStatus.Height := ScaleY(68);

  Top := SteamStatus.Top + SteamStatus.Height + ScaleY(6);
  { The caption follows what was found (RefreshSteamStatus sets it). }
  SteamStoreButton := TNewButton.Create(SteamPage);
  SteamStoreButton.Parent := SteamPage.Surface;
  SteamStoreButton.Left := 0;
  SteamStoreButton.Top := Top;
  SteamStoreButton.Width := ScaleX(210);
  SteamStoreButton.Height := ScaleY(25);
  SteamStoreButton.OnClick := @SteamStoreClick;

  RefreshButton := TNewButton.Create(SteamPage);
  RefreshButton.Parent := SteamPage.Surface;
  RefreshButton.Caption := '重新检测';
  RefreshButton.Left := SteamStoreButton.Left + SteamStoreButton.Width + ScaleX(8);
  RefreshButton.Top := Top;
  RefreshButton.Width := ScaleX(90);
  RefreshButton.Height := ScaleY(25);
  RefreshButton.OnClick := @SteamRefreshClick;

  Top := Top + SteamStoreButton.Height + ScaleY(12);
  KeyLabel := TNewStaticText.Create(SteamPage);
  KeyLabel.Parent := SteamPage.Surface;
  KeyLabel.Caption := 'Steam Web API key（可选，留空跳过）：';
  KeyLabel.Left := 0;
  KeyLabel.Top := Top;

  Top := Top + KeyLabel.Height + ScaleY(4);
  SteamKeyEdit := TNewEdit.Create(SteamPage);
  SteamKeyEdit.Parent := SteamPage.Surface;
  SteamKeyEdit.PasswordChar := '*';
  SteamKeyEdit.Left := 0;
  SteamKeyEdit.Top := Top;
  SteamKeyEdit.Width := SteamPage.SurfaceWidth - ScaleX(128);

  KeyButton := TNewButton.Create(SteamPage);
  KeyButton.Parent := SteamPage.Surface;
  KeyButton.Caption := '申请 key…';
  KeyButton.Left := SteamKeyEdit.Left + SteamKeyEdit.Width + ScaleX(8);
  KeyButton.Top := Top - ScaleY(1);
  KeyButton.Width := ScaleX(120);
  KeyButton.Height := ScaleY(25);
  KeyButton.OnClick := @SteamKeyClick;

  Top := Top + SteamKeyEdit.Height + ScaleY(6);
  KeyNote := TNewStaticText.Create(SteamPage);
  KeyNote.Parent := SteamPage.Surface;
  KeyNote.AutoSize := False;
  KeyNote.WordWrap := True;
  KeyNote.Left := 0;
  KeyNote.Top := Top;
  KeyNote.Width := SteamPage.SurfaceWidth;
  KeyNote.Height := ScaleY(64);
  { Three short lines: at 100% scaling the surface is ~500 px wide, and a
    longer sentence wrapped with a lone closing bracket on its own line. }
  KeyNote.Caption :=
    '申请页的「域名」填 localhost。key 只存进 Windows 凭据管理器。' + #13#10 +
    '已保存过的 key 留空即不改动，以后也能在「设置」里更换。' + #13#10 +
    '只用已订阅的壁纸用不到它；线上创意工坊另需 SteamCMD。';

  RefreshSteamStatus();
end;

procedure StoreSteamKey(Key: String);
var
  Path: String;
  ResultCode: Integer;
  Stored: Boolean;
begin
  { The key goes through a file in Setup's private temp folder, not the
    command line, which any process on the machine can read. The app only
    reads the file; it is removed here whatever happens. }
  Path := ExpandConstant('{tmp}\steam_key.txt');
  Stored := False;
  try
    if SaveStringToFile(Path, Key, False) then
      Stored := Exec(ExpandConstant('{app}\{#MyAppExeName}'),
        '--import-steam-key "' + Path + '"', ExpandConstant('{app}'),
        SW_HIDE, ewWaitUntilTerminated, ResultCode) and (ResultCode = 0);
  finally
    DeleteFile(Path);
  end;
  if not Stored then
    MsgBox('Steam Web API key 没能保存到 Windows 凭据管理器。' + #13#10 +
      '可以稍后在程序的「设置 → Steam Web API key」里再填。',
      mbInformation, MB_OK);
end;

function NextButtonClick(CurPageID: Integer): Boolean;
begin
  Result := True;
  if (SteamPage <> nil) and (CurPageID = SteamPage.ID) and (SteamKey() <> '')
     and not IsHexKey(SteamKey()) then
  begin
    MsgBox('这不像 Steam Web API key。' + #13#10 +
      '正确的 key 是 32 位，只含数字 0-9 和字母 A-F。' + #13#10 +
      '可以重新复制一次，或者留空跳过。', mbError, MB_OK);
    Result := False;
  end;
end;

procedure InitializeWizard;
var
  Existing: String;
  Raw: AnsiString;
begin
  SeedPage := CreateInputOptionPage(wpSelectDir,
    '初始审美筛选',
    '是否使用作者的默认偏好作为起点？',
    '这份筛选来自作者自己的使用记录：偏好暗色、神秘、超现实、抽象、极简的画面；' +
    '回避明亮拥挤、普通风景和常见游戏/动漫场景。' +
    '选择“不使用”则完全从你自己的评分学习，前几天推荐会比较随机。',
    True, False);
  SeedPage.Add('使用这份初始筛选（推荐）');
  SeedPage.Add('不使用，从零开始');
  SeedPage.Values[0] := True;
  { An upgrade should show the choice made last time, not quietly reset it. }
  Existing := '';
  if LoadStringFromFile(
       ExpandConstant('{localappdata}\Mural\install_prefs.json'),
       Raw) then
    Existing := Raw;
  if Pos('"use_seed": false', Existing) > 0 then
    SeedPage.Values[0] := False;

  { Link Steam first: whether Wallpaper Engine is there at all is what the
    autostart question on the next page is about. }
  CreateSteamPage(SeedPage.ID);

  { Wallpaper Engine starts through an auto-start Windows service, before
    Explorer is up, and puts its own live wallpaper back at every login: that
    is the old image a new user sees for the first half minute. Turning it off
    is the only way to make the boot show this app's wallpaper from the start.
    The choice is remembered so an upgrade does not silently undo it. }
  WePage := CreateInputOptionPage(SteamPage.ID,
    'Wallpaper Engine 的开机自启动',
    '要不要关闭 Wallpaper Engine 的开机自启动？',
    'Wallpaper Engine 会在登录时（比桌面出现还早）恢复它自己的动态壁纸，' +
    '所以开机会先看到一张旧壁纸，过一会儿才被本程序换掉。' +
    '关闭它不会影响动态壁纸：需要动态壁纸时，本程序会自己把 WE 启动起来。' +
    '关闭会结束正在运行的 Wallpaper Engine，并需要管理员权限（安装过程中弹一次 UAC）。' +
    '卸载本程序时，这些开关会自动还原。',
    True, False);
  WePage.Add('关闭 Wallpaper Engine 的开机自启动（推荐）');
  WePage.Add('保留，我不介意开机先看到旧壁纸');
  WePage.Values[0] := True;
  if Pos('"disable_we_autostart": false', Existing) > 0 then
    WePage.Values[0] := False;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  DirName: String;
  ResultCode: Integer;
  ignored: DWORD;
  original: Cardinal;
begin
  if CurUninstallStep = usUninstall then
  begin
    { A tray process left running keeps the exe locked, so the uninstaller
      cannot remove it cleanly. Stop it, then let the app delete the keys it
      stored in the Windows credential manager. }
    Exec(ExpandConstant('{sys}\taskkill.exe'),
      '/F /IM Mural.exe', '', SW_HIDE, ewWaitUntilTerminated,
      ResultCode);
    Exec(ExpandConstant('{app}\{#MyAppExeName}'), '--forget', '',
      SW_HIDE, ewWaitUntilTerminated, ResultCode);
    { Put back the taskbar/theme choice the installer changed. }
    if RegQueryDWordValue(HKCU, 'Software\Mural',
         'OrigSystemUsesLightTheme', original) then
    begin
      try
        RegWriteDWordValue(HKCU,
          'Software\Microsoft\Windows\CurrentVersion\Themes\Personalize',
          'SystemUsesLightTheme', original);
      except
      end;
      RegDeleteValue(HKCU, 'Software\Mural',
        'OrigSystemUsesLightTheme');
      SendMessageTimeoutW(HWND_BROADCAST, WM_SETTINGCHANGE, 0, 0,
        SMTO_ABORTIFHUNG, 1000, ignored);
    end;
  end;
  if CurUninstallStep = usPostUninstall then
  begin
    { The Run value is written by the app at first launch, not declared in
      the Registry section, so Setup must remove it explicitly -- otherwise
      Windows keeps trying to start an executable that no longer exists. }
    RegDeleteValue(HKCU, 'Software\Microsoft\Windows\CurrentVersion\Run',
      'Mural');
    DirName := ExpandConstant('{localappdata}\Mural');
    if DirExists(DirName) and not WizardSilent then
    begin
      if MsgBox('是否同时删除配置、壁纸缓存和评分数据？' + #13#10 + DirName,
                mbConfirmation, MB_YESNO) = IDYES then
        DelTree(DirName, True, True, True);
    end;
  end;
end;

function WantDisableWe(): Boolean;
begin
  { A silent install has no page to agree on this: taking another program's
    autostart away (and prompting for UAC) without being asked would be wrong,
    so only an interactive install can turn it off. }
  if WizardSilent then
    Result := False
  else
    Result := WePage.Values[0];
end;

procedure DisableWeAutostart();
var
  ResultCode: Integer;
begin
  { The app owns this logic (it also knows where WE is installed and which of
    the service / Run-key mechanisms that install uses), so Setup only calls
    it. A declined UAC prompt comes back as a non-zero exit code. }
  if not Exec(ExpandConstant('{app}\{#MyAppExeName}'), '--disable-we-autostart',
              ExpandConstant('{app}'), SW_HIDE, ewWaitUntilTerminated,
              ResultCode) then
  begin
    MsgBox('没能运行 {#MyAppExeName} 来关闭 Wallpaper Engine 的开机自启动。',
           mbInformation, MB_OK);
    Exit;
  end;
  if ResultCode <> 0 then
    MsgBox('没能关闭 Wallpaper Engine 的开机自启动（可能拒绝了管理员权限请求）。'
           + #13#10 +
           '可以稍后在 Wallpaper Engine 的「设置 → 常规」里手动取消勾选'
           + '「随 Windows 启动」。', mbInformation, MB_OK);
end;

function BoolWord(B: Boolean): String;
begin
  if B then
    Result := 'true'
  else
    Result := 'false';
end;

procedure EnsurePref(var Json: String; Name, Value: String);
begin
  { An install over an existing data directory meets a prefs file the app
    wrote years of choices into; it holds no key this page owns, so the
    StringChangeEx above has nothing to replace and the choice would be
    forgotten on the next upgrade. Insert the missing key instead. }
  if Pos('"' + Name + '"', Json) > 0 then
    Exit;
  if Pos('{}', Json) > 0 then
    StringChangeEx(Json, '{}', '{"' + Name + '": ' + Value + '}', False)
  else
    StringChangeEx(Json, '}', ', "' + Name + '": ' + Value + '}', False);
end;

procedure WriteInstallPrefs(DirName: String);
var
  Path, Fresh, Existing: String;
  Raw: AnsiString;
begin
  Path := DirName + '\install_prefs.json';
  if SeedPage.Values[0] then
    Fresh := '{"use_seed": true'
  else
    Fresh := '{"use_seed": false';
  if WizardIsTaskSelected('autostart') then
    Fresh := Fresh + ', "autostart": true'
  else
    Fresh := Fresh + ', "autostart": false';
  if WantDisableWe() then
    Fresh := Fresh + ', "disable_we_autostart": true'
  else
    Fresh := Fresh + ', "disable_we_autostart": false';
  if WizardIsTaskSelected('likeseed') then
    Fresh := Fresh + ', "seed_subscribed_likes": true}'
  else
    Fresh := Fresh + ', "seed_subscribed_likes": false}';

  Existing := '';
  if FileExists(Path) then
    if LoadStringFromFile(Path, Raw) then
      Existing := Raw;

  if Existing <> '' then
  begin
    { Keep keys this page does not own (first_run_done) and apply the
      choices made in this run. A silent upgrade has no page to read a
      choice from, so it leaves the recorded choices untouched instead of
      resetting them to the defaults. }
    if not WizardSilent then
    begin
      if SeedPage.Values[0] then
        StringChangeEx(Existing, '"use_seed": false', '"use_seed": true', True)
      else
        StringChangeEx(Existing, '"use_seed": true', '"use_seed": false', True);
      if WizardIsTaskSelected('autostart') then
        StringChangeEx(Existing, '"autostart": false', '"autostart": true', True)
      else
        StringChangeEx(Existing, '"autostart": true', '"autostart": false', True);
      if WantDisableWe() then
        StringChangeEx(Existing, '"disable_we_autostart": false',
                       '"disable_we_autostart": true', True)
      else
        StringChangeEx(Existing, '"disable_we_autostart": true',
                       '"disable_we_autostart": false', True);
      if WizardIsTaskSelected('likeseed') then
        StringChangeEx(Existing, '"seed_subscribed_likes": false',
                       '"seed_subscribed_likes": true', True)
      else
        StringChangeEx(Existing, '"seed_subscribed_likes": true',
                       '"seed_subscribed_likes": false', True);
      EnsurePref(Existing, 'use_seed', BoolWord(SeedPage.Values[0]));
      EnsurePref(Existing, 'autostart',
                 BoolWord(WizardIsTaskSelected('autostart')));
      EnsurePref(Existing, 'disable_we_autostart', BoolWord(WantDisableWe()));
      EnsurePref(Existing, 'seed_subscribed_likes',
                 BoolWord(WizardIsTaskSelected('likeseed')));
    end;
    SaveStringToFile(Path, Existing, False);
  end
  else
    SaveStringToFile(Path, Fresh, False);
end;

procedure CurStepChanged(CurStep: TSetupStep);
var
  DirName: String;
begin
  if CurStep = ssPostInstall then
  begin
    DirName := ExpandConstant('{localappdata}\Mural');
    ForceDirectories(DirName);
    WriteInstallPrefs(DirName);
    if SteamKey() <> '' then
      StoreSteamKey(SteamKey());
    if WantDisableWe() then
      DisableWeAutostart();
    if WizardIsTaskSelected('darktaskbar') then
      ApplyDarkTaskbar();
  end;
end;

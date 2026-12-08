"""Create ZIP and per-user Inno installer from one verified standalone inventory."""
import argparse
import json
import shutil
from pathlib import Path
import subprocess
import sys
import zipfile
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from services.update_protocol import MANIFEST, atomic_json, read_manifest, sha256
from services.update_feed import build_latest
from scripts.release_layout import validate_layout

def installation_guards(names):
    binaries = {name for name in names if Path(name).suffix.lower() in {'.exe', '.dll', '.pyd'}}
    ordered = sorted(names, key=lambda name: (name != 'bin/NekoriEmojy.exe', name not in binaries, name))
    entries = []
    for name in ordered:
        path = name.replace('/', chr(92)).replace("'", "''")
        prefix = "" if name in binaries else "if Installing then "
        entries.append(f"    {prefix}Files.Add('{path}');")
    checks = '\n'.join(entries)
    return r'''
[CustomMessages]
english.UninstallFilesInUse=Close NekoriEmojy, including from the system tray, and wait for any update to finish before uninstalling. If the files remain inaccessible, check the uninstall log.
chinesesimp.UninstallFilesInUse=请从系统托盘完全退出 NekoriEmojy，并等待更新完成后再卸载。如果仍无法访问程序文件，请查看卸载日志。
chinesetrad.UninstallFilesInUse=請從系統匣完全關閉 NekoriEmojy，並等待更新完成後再解除安裝。如果仍無法存取程式檔案，請查看解除安裝記錄。
japanese.UninstallFilesInUse=システムトレイから NekoriEmojy を終了し、更新が終わってからアンインストールしてください。ファイルにアクセスできない場合は、アンインストールログを確認してください。

english.InstallFilesInUse=Exit NekoriEmojy from the system tray and wait for any update to finish. Then close this installer and run it again. If files remain inaccessible, check the setup log.
chinesesimp.InstallFilesInUse=请从系统托盘完全退出 NekoriEmojy，并等待更新完成，然后关闭并重新运行安装程序。如果仍无法访问文件，请查看安装日志。
chinesetrad.InstallFilesInUse=請從系統匣完全關閉 NekoriEmojy，並等待更新完成，再關閉並重新執行安裝程式。如果仍無法存取檔案，請查看安裝記錄。
japanese.InstallFilesInUse=システムトレイから NekoriEmojy を終了し、更新が終わるまでお待ちください。その後、セットアップを閉じて再実行してください。ファイルにアクセスできない場合は、セットアップログを確認してください。

[Code]
const
  WriteAndDelete = $40010000; { GENERIC_WRITE or DELETE }
  ShareReadWriteDelete = 7;
  OpenExisting = 3;

function OpenForReplacementCheck(const FileName: String; Access, ShareMode: Cardinal;
  Security: Cardinal; Disposition, Flags: Cardinal; Template: Cardinal): Cardinal;
  external 'CreateFileW@kernel32.dll stdcall';
function CloseReplacementCheckHandle(Handle: Cardinal): Boolean;
  external 'CloseHandle@kernel32.dll stdcall';

function ReplacementError(const FileName: String): Integer;
var
  Handle: Cardinal;
begin
  { Request access only. Never write, rename or delete a probed file. }
  Handle := OpenForReplacementCheck(FileName, WriteAndDelete,
    ShareReadWriteDelete, 0, OpenExisting, 0, 0);
  if Handle <> $FFFFFFFF then begin
    if CloseReplacementCheckHandle(Handle) then
      Result := 0
    else
      Result := DLLGetLastError;
    Exit;
  end;
  Result := DLLGetLastError;
  { Missing files and directories require no replacement. }
  if (Result = 2) or (Result = 3) then Result := 0;
end;

function BlockedReleaseFile(const Operation: String; Installing: Boolean): Boolean;
var
  AppDir: String;
  Files: TStringList;
  I, ErrorCode: Integer;
begin
  Result := False;
  AppDir := AddBackslash(ExpandConstant('{app}'));
  Files := TStringList.Create;
  try
''' + checks + r'''
    if not Installing then Files.Add('.update\NekoriEmojyUpdater.exe');
    for I := 0 to Files.Count - 1 do begin
      ErrorCode := ReplacementError(AppDir + Files[I]);
      if ErrorCode <> 0 then begin
        Log(Operation + ' blocked: ' + Files[I] + ' (Win32 ' + IntToStr(ErrorCode) + ').');
        Result := True;
        Exit;
      end;
    end;
  finally
    Files.Free;
  end;
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  Result := '';
  if BlockedReleaseFile('Install', True) then
    Result := CustomMessage('InstallFilesInUse');
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
begin
  if CurUninstallStep <> usUninstall then Exit;
  if not BlockedReleaseFile('Uninstall', False) then Exit;
  if not UninstallSilent then
    MsgBox(CustomMessage('UninstallFilesInUse'), mbError, MB_OK);
  Abort;
end;
'''


def write_release_assets(output, stage, archive, *, notes, release_date, source_commit, source_tree):
    """Generate both public descriptors from this distribution's verified ZIP."""
    if not isinstance(notes, str) or not notes.strip():
        raise ValueError("Public release notes are required")
    version_info = json.loads((stage / "version.json").read_text(encoding="utf-8"))
    version = version_info["version"]
    if version_info["channel"] != "stable":
        raise ValueError("Only a stable build can publish an update descriptor")
    expected = f"NekoriEmojy-{version}-Windows-Portable.zip"
    if archive.name != expected or version_info["update_asset"].format(version=version) != expected:
        raise ValueError("Portable asset name must remain compatible with older clients")
    summary = {"bytes": archive.stat().st_size, "sha256": sha256(archive)}
    latest = build_latest(repository=version_info["update_repository"], version=version,
                          filename=archive.name, size=summary["bytes"], sha256=summary["sha256"],
                          notes=notes, release_date=release_date)
    shutil.copyfile(stage / "BUILD_INFO.json", output / "BUILD_INFO.json")
    atomic_json(output / "latest.json", latest)
    original = [output / "BUILD_INFO.json", output / f"NekoriEmojy-{version}-Source.zip",
                archive, output / f"NekoriEmojy-Setup-{version}.exe", output / "latest.json"]
    file_info = {f.name: summary if f == archive else {"bytes": f.stat().st_size, "sha256": sha256(f)}
                 for f in original}
    # Preserve the public format used by existing versions and verification tools.
    component = json.loads((ROOT / "ocr-component.json").read_text(encoding="utf-8"))
    atomic_json(output / "RELEASE_INFO.json", {
        "version": version, "channel": "stable",
        "release_source_commit": source_commit, "release_source_tree": source_tree,
        "application_binary_source_commit": source_commit, "installer_packaging_source_commit": source_commit,
        "binaries_rebuilt": True, "ocr_asset_rebuilt": False,
        "optional_ocr": {key: component[key] for key in ("filename", "sha256", "url")},
        "files": file_info,
    })
    info = output / "RELEASE_INFO.json"
    file_info[info.name] = {"bytes": info.stat().st_size, "sha256": sha256(info)}
    sums = output / "SHA256SUMS.txt"
    sums.write_text("".join(f"{v['sha256']}  {name}\n" for name, v in sorted(file_info.items())),
                    encoding="ascii", newline="\n")
    file_info[sums.name] = {"bytes": sums.stat().st_size, "sha256": sha256(sums)}
    return file_info


def build(stage, compiler, iscc, output, *, notes, release_date=None):
    stage=Path(stage).resolve();output=Path(output).resolve()
    manifest=read_manifest(stage,verify=True)
    if manifest['flavor']!='standalone':raise ValueError('Distribution requires standalone output')
    inventory=json.loads(Path(compiler).read_text('utf-8'))
    actual=set(validate_layout(stage,'standalone',inventory))
    if actual!=set(manifest['files']):raise ValueError('Manifest and positive inventory differ')
    if not isinstance(notes, str) or not notes.strip():
        raise ValueError("Public release notes are required")
    commit = subprocess.check_output(['git', '-C', str(ROOT), 'rev-parse', 'HEAD'], text=True).strip()
    tree = subprocess.check_output(['git', '-C', str(ROOT), 'rev-parse', 'HEAD^{tree}'], text=True).strip()
    provenance = json.loads((stage / "BUILD_INFO.json").read_text(encoding="utf-8"))
    if any(provenance.get(key) != value for key, value in {
        "source_commit": commit, "source_tree": tree, "version": manifest["version"], "flavor": "standalone"
    }.items()):
        raise ValueError("Verified stage must match the source commit, tree and release version")
    output.mkdir(parents=True,exist_ok=False)
    version=manifest['version'];names=sorted(actual|{MANIFEST})
    archive=output/f'NekoriEmojy-{version}-Windows-Portable.zip'
    with zipfile.ZipFile(archive,'w',zipfile.ZIP_DEFLATED,compresslevel=6) as package:
        for name in names:package.write(stage/name,name)
    source=output/f'NekoriEmojy-{version}-Source.zip'
    snapshot=ROOT/'rc-source-manifest.json'
    if snapshot.is_file():
        records=json.loads(snapshot.read_text('utf-8'))['files']
        with zipfile.ZipFile(source,'x',zipfile.ZIP_DEFLATED) as package:
            for name,digest in sorted(records.items()):
                path=ROOT/name
                if not path.is_relative_to(ROOT) or sha256(path)!=digest:raise ValueError('RC source snapshot changed: '+name)
                package.write(path,name)
            package.write(snapshot,snapshot.name)
    else:
        subprocess.run(['git','-C',str(ROOT),'archive','--format=zip','--output='+str(source),'HEAD'],check=True)
    def quoted(path):return str(path).replace('"','""')
    files=[]
    for name in names:
        target=Path(name)
        directory='{app}' if str(target.parent)=='.' else '{app}'+chr(92)+str(target.parent)
        files.append(f'Source: "{quoted(stage/target)}"; DestDir: "{directory}"; Flags: ignoreversion')
    script=stage.parent/'NekoriEmojy.iss'
    script.write_text(f'''[Setup]
AppId={{{{CF92A7A8-2028-40BD-9EAA-8DD896C73407}}
AppName=NekoriEmojy
AppVersion={version}
VersionInfoVersion={version}.0
VersionInfoProductVersion={version}
AppPublisher=Nekori_Net
DefaultDirName={{localappdata}}\\Programs\\NekoriEmojy
AppendDefaultDirName=no
DefaultGroupName=NekoriEmojy
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
DisableDirPage=no
DisableProgramGroupPage=yes
DisableWelcomePage=no
SetupIconFile={quoted(stage/'ico.ico')}
UninstallDisplayIcon={{app}}\\NekoriEmojy.exe
LicenseFile={quoted(stage/'LICENSE')}
OutputDir={quoted(output)}
OutputBaseFilename=NekoriEmojy-Setup-{version}
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
CloseApplications=yes
CloseApplicationsFilter=*.exe,*.dll
RestartApplications=no
LanguageDetectionMethod=uilanguage
ShowLanguageDialog=auto
[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"
Name: "chinesesimp"; MessagesFile: "{quoted(ROOT/'scripts/installer_languages/ChineseSimplified.isl')}"
Name: "chinesetrad"; MessagesFile: "{quoted(ROOT/'scripts/installer_languages/ChineseTraditional.isl')}"
Name: "japanese"; MessagesFile: "{quoted(ROOT/'scripts/installer_languages/Japanese.isl')}"
[Tasks]
Name: "desktopicon"; Description: "{{cm:CreateDesktopIcon}}"; GroupDescription: "{{cm:AdditionalIcons}}"; Flags: unchecked
[Files]
'''+ '\n'.join(files)+'''
[Icons]
Name: "{group}\\NekoriEmojy"; Filename: "{app}\\NekoriEmojy.exe"; WorkingDir: "{app}"; AppUserModelID: "Nekori.NekoriEmojy"
Name: "{autodesktop}\\NekoriEmojy"; Filename: "{app}\\NekoriEmojy.exe"; WorkingDir: "{app}"; Tasks: desktopicon; AppUserModelID: "Nekori.NekoriEmojy"
[Run]
Filename: "{app}\\NekoriEmojy.exe"; Description: "{cm:LaunchProgram,NekoriEmojy}"; Flags: nowait postinstall skipifsilent
'''+installation_guards(names),encoding='utf-8-sig')
    subprocess.run([str(Path(iscc).resolve()),str(script)],check=True)
    # Verify both packaging operations left the source application set unchanged.
    read_manifest(stage,verify=True)
    checks = write_release_assets(output, stage, archive, notes=notes, release_date=release_date,
                                  source_commit=commit, source_tree=tree)
    version_info = json.loads((stage / "version.json").read_text(encoding="utf-8"))
    # Local receipt. Not a public asset (it includes the local stage path).
    atomic_json(output / 'artifacts.json', {'stage': str(stage), 'source_commit': commit,
                'source_tree': tree, 'repository': version_info['update_repository'],
                'version': version, 'tag': f'v{version}', 'files': checks})
    print(json.dumps(checks,indent=2))

if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('stage');p.add_argument('--compiler-files',required=True);p.add_argument('--iscc',required=True);p.add_argument('--output',required=True)
    p.add_argument('--release-notes', type=Path, required=True, help='Reviewed public Markdown')
    p.add_argument('--release-date', help='Optional scheduled release calendar date, YYYY-MM-DD; not GitHub published_at')
    a=p.parse_args()
    build(a.stage, a.compiler_files, a.iscc, a.output,
          notes=a.release_notes.read_text(encoding="utf-8-sig"), release_date=a.release_date)

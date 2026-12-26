Unicode true
Name "AURELIS 接入助手"
OutFile "AURELIS-Setup.exe"
Icon "aurelis.ico"
RequestExecutionLevel user
SilentInstall silent
SetCompressor /SOLID lzma
ManifestSupportedOS all

!include "FileFunc.nsh"
!include "x64.nsh"

Var Scratch
Var Runtime
Var SelfTest
Var Failure
Var CliMode

Section
  SetShellVarContext current
  ${GetParameters} $SelfTest
  StrCpy $CliMode "0"
  StrCmp $SelfTest "--cli" 0 +2
    StrCpy $CliMode "1"
  StrCpy $1 $SelfTest 6
  StrCmp $1 "--cli " 0 +2
    StrCpy $CliMode "1"
  StrCpy $Failure "PLATFORM_UNSUPPORTED"
  ${IfNot} ${RunningX64}
    Goto failure
  ${EndIf}

  StrCpy $Runtime "$LOCALAPPDATA\AURELIS\Runtime\@RUNTIME_NAME@"
  StrCpy $Failure "RUNTIME_EXTRACT_FAILED"
  IfFileExists "$Runtime\completed.txt" launch
  ClearErrors
  CreateDirectory "$LOCALAPPDATA\AURELIS\Runtime"
  IfErrors failure
  GetTempFileName $Scratch "$LOCALAPPDATA\AURELIS\Runtime"
  IfErrors failure
  Delete "$Scratch"
  CreateDirectory "$Scratch"
  IfErrors failure
  SetOutPath "$Scratch"
  IfErrors failure
  File /r "runtime\*.*"
  IfErrors failure
  SetOutPath "$LOCALAPPDATA\AURELIS\Runtime"
  ClearErrors
  Rename "$Scratch" "$Runtime"
  IfErrors 0 launch
  # Another launch may have completed the same pinned runtime first.
  IfFileExists "$Runtime\completed.txt" launch failure

launch:
  Call removeScratch
  ClearErrors
  InitPluginsDir
  SetOutPath "$PLUGINSDIR"
  File "setup.pyz"
  IfErrors failure
  StrCpy $Failure "STARTUP_FAILED"
  ClearErrors
  StrCmp $SelfTest "/SELFTEST" smoke
  StrCmp $SelfTest "/DOWNLOADS" downloads
  StrCmp $CliMode "1" cli
  StrCpy $1 $SelfTest 17
  StrCmp $1 "--egress-browser " egressBrowser
  ExecWait '"$Runtime\pythonw.exe" -I "$PLUGINSDIR\setup.pyz"' $0
  Goto result
cli:
  System::Call 'kernel32::AttachConsole(i -1)i'
  ExecWait '"$Runtime\python.exe" -I "$PLUGINSDIR\setup.pyz" $SelfTest' $0
  IfErrors failure
  Call removeScratch
  SetErrorLevel $0
  Goto finish
egressBrowser:
  ExecWait '"$Runtime\pythonw.exe" -I "$PLUGINSDIR\setup.pyz" $SelfTest' $0
  Goto result
downloads:
  ExecWait '"$Runtime\pythonw.exe" -I "$PLUGINSDIR\setup.pyz" --downloads' $0
  Goto result
smoke:
  ExecWait '"$Runtime\pythonw.exe" -I "$PLUGINSDIR\setup.pyz" --self-test' $0
result:
  IfErrors failure
  IntCmp $0 0 success failure failure
success:
  SetErrorLevel 0
  Goto finish

failure:
  Call removeScratch
  SetErrorLevel 2
  StrCmp $SelfTest "/SELFTEST" finish
  StrCmp $CliMode "1" finish
  ClearErrors
  CreateDirectory "$LOCALAPPDATA\AURELIS\Reports"
  GetTempFileName $1 "$LOCALAPPDATA\AURELIS\Reports"
  IfErrors reportMissing
  StrCpy $2 "$1-AURELIS-Repair.md"
  Rename "$1" "$2"
  IfErrors reportMissing
  FileOpen $3 "$2" w
  IfErrors reportMissing
  FileWriteUTF16LE /BOM $3 "# AURELIS 启动失败$\r$\n$\r$\n错误代码 $Failure。$\r$\n请核对 Windows x64 版本、当前用户目录可写性及磁盘空间，再从 AURELIS 官网重新下载并重试。$\r$\n可将本文交给自己的 Agent。无需提供 Key 或修改安全设置。$\r$\n"
  FileClose $3
  MessageBox MB_ICONSTOP|MB_OK "无法启动接入助手（$Failure）。$\r$\n修复文档已保存到 $2"
  Goto finish
reportMissing:
  MessageBox MB_ICONSTOP|MB_OK "无法启动接入助手（$Failure）。请检查系统版本、用户目录和存储空间，从 AURELIS 官网重新下载安装包。"
finish:
SectionEnd

Function removeScratch
  StrCmp $Scratch "" done
  SetOutPath "$LOCALAPPDATA\AURELIS\Runtime"
  RMDir /r "$Scratch"
  StrCpy $Scratch ""
done:
FunctionEnd

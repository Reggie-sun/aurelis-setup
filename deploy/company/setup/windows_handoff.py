"""Build the Windows acceptance ZIP from a checked universal installer."""
from hashlib import sha256
from pathlib import Path
import sys
from zipfile import ZipFile, ZIP_DEFLATED

from windows_downloads import entries


def text(value):
    return value.replace('\r\n', '\n').replace('\n', '\r\n').encode('utf-8-sig')


def download_script(digest):
    # Pass the path via the environment, never by interpolating it as PowerShell code.
    command = (
        "$ErrorActionPreference='Stop'; $file=Join-Path $env:AURELIS_ZIP_DIR 'AURELIS-Setup.exe'; "
        f"$expected='{digest}'; "
        "if (!(Test-Path -LiteralPath $file)) { "
        "$tmp=Join-Path $env:AURELIS_ZIP_DIR ([IO.Path]::GetRandomFileName()); "
        "try { Invoke-WebRequest -UseBasicParsing -MaximumRedirection 0 -TimeoutSec 90 "
        "-Uri 'https://aurelisapi.com/downloads/universal/AURELIS-Setup.exe' -OutFile $tmp; "
        "if ((Get-FileHash -LiteralPath $tmp -Algorithm SHA256).Hash -ne $expected) { throw 'Wrong release' }; "
        "[IO.File]::Move($tmp,$file) } finally { Remove-Item -LiteralPath $tmp -ErrorAction SilentlyContinue } }; "
        "if ((Get-FileHash -LiteralPath $file -Algorithm SHA256).Hash -ne $expected) { throw 'Installer mismatch' }; "
        "$app=Start-Process -FilePath $file -ArgumentList '/DOWNLOADS' -Wait -PassThru; exit $app.ExitCode"
    )
    return ('@echo off\r\nsetlocal DisableDelayedExpansion\r\nset "AURELIS_ZIP_DIR=%~dp0"\r\n'
            '"%SystemRoot%\\System32\\WindowsPowerShell\\v1.0\\powershell.exe" -NoProfile -NonInteractive '
            '-Command "' + command + '"\r\nif errorlevel 1 (\r\n'
            '  echo Setup could not start. Extract the full ZIP again or check SHA256SUMS.txt.\r\n'
            '  pause\r\n  exit /b 1\r\n)\r\nexit /b 0\r\n').encode('ascii')


def build(exe, prompt, output):
    binary = exe.read_bytes()
    if not binary.startswith(b'MZ'):
        raise ValueError('Expected the Windows installer')
    lines = ['AURELIS Windows · GPT 客户端兼容清单', '',
             '共 13 个已适配客户端。安装方式不代表 Windows 真机已通过。',
             '统一接入入口为 https://aurelisapi.com/v1（个人与企业 Key 共用统一入口，资源隔离与计费由服务端完成）。',
             '实际可用模型和协议取决于当前 Key 授权，不要把 Key 放在链接、命令行或截图中。', '']
    for _, label, method, url, note in entries():
        source = {'winget':'WinGet', 'msstore':'WinGet（微软商店）', 'npm':'npm', 'browser':'官网手动安装'}[method]
        lines += [f'{label}  /  {source}', note, url, '']
    files = {
        'AURELIS-Setup.exe': binary,
        '01-Download-Clients.cmd': download_script(sha256(binary).hexdigest()),
        'START-HERE.txt': text('''AURELIS Windows 通用接入

解压整个 ZIP 后使用。适用 Windows 10/11 x64。测试安装器尚未签名，请保留系统安全设置。

1. 需要下载客户端时双击 01-Download-Clients.cmd。勾选所需客户端，点「一键下载所选客户端」。WinGet 和 npm 逐项安装。标为官网的项目会打开下载页，请按厂商提示完成安装。npm 项目需要兼容的 Node.js 和 npm。
2. 点击「进入接入配置」。已有客户端可直接打开 AURELIS-Setup.exe。输入任意个人或企业 AURELIS Key，助手通过统一入口 https://aurelisapi.com/v1 自动识别可用模型并配置客户端，保留已有旧版配置。
3. 查看 Harness-Compatibility.txt 核对各客户端支持范围。公开模型目录只供查询。实际可用模型和协议能力以鉴权后的 /v1/models 为准。
4. 交给 Windows Agent 时发送整个 ZIP，让它从 agent-prompt.txt 开始。不要随包发送真实 Key。

脚本校验同目录的 EXE。若缺失会尝试从 AURELIS 官网下载同摘要版本，测试版尚未上线，建议使用原包内 EXE。任何版本不一致都会停止。若脚本被策略阻止，请保留策略，由管理员核实。
'''),
        'Harness-Compatibility.txt': text('\n'.join(lines)),
        'agent-prompt.txt': text(prompt.read_text(encoding='utf-8-sig')),
    }
    files['SHA256SUMS.txt'] = ''.join(f'{sha256(data).hexdigest()}  {name}\r\n' for name, data in files.items()).encode('ascii')
    with ZipFile(output, 'x', ZIP_DEFLATED) as archive:
        for name, data in files.items():
            archive.writestr(name, data)


if __name__ == '__main__':
    build(*map(Path, sys.argv[1:]))

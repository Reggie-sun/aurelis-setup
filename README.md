# AURELIS-Setup（客户端一键安装器开源仓库）

本仓库公开 **[AURELIS](https://aurelisapi.com)** Windows（`AURELIS-Setup.msi` / `AURELIS-Setup.exe` / `/win` 启动脚本）与 Linux（`AURELIS-Setup.deb`）一键接入助手的**完整开源客户端源码与构建脚本**，供关注安全与隐私的用户逐行审计代码、核验官方安装包 `SHA-256`，或自行本地编译。

> **Open Source Project & Maintainer**
> - **Project**: `AURELIS-Setup` — Free & open-source cross-platform installer and client configuration utility (MIT License)
> - **Maintainer / Author**: **Ruijie Sun** (GitHub: [`@Reggie-sun`](https://github.com/Reggie-sun))
> - **Maintainer Contact**: `sunruijie42@gmail.com`
> - **Source Repository**: `https://github.com/Reggie-sun/aurelis-setup`

---

## 安全与隐私承诺（可逐行审计）

1. **纯 Python 标准库编写，零混淆、零闭源二进制私货**：
   - 安装器主体全部为明文 Python 脚本（位于 [`deploy/company/setup/`](deploy/company/setup/)）；Windows 版嵌入官方校验过 SHA-256 的 Python `3.13.17` 嵌入式运行环境（参见 [`build_windows.py`](deploy/company/setup/build_windows.py) 中硬编码的官方 SHA-256）。
2. **绝不窃取本地文件、密码或聊天记录**：
   - 你的 **授权码（AURELIS Key）** 仅保存在本机当前用户目录/用户环境变量下，用于连接 `https://aurelisapi.com` 验证授权、获取可用模型目录、配置固定出口和转发你发起的模型请求。
   - 不读取、不上传你的代码仓库、浏览记录、原有 API Key 或聊天记录。
3. **静默保护原有客户端配置，随时一键无损还原**：
   - 写入任何配置前均先原子备份；检测到已有 Codex / Pi / OpenCode / DeepSeek Harness / Claude 配置时默认采用独立隔离目录运行，原有工具与账号互不干扰，并支持「一键清理」无损恢复。

---

## Assistant Updates

在接入首页点击「检查并更新」，完成后重新打开助手。兼容的更新可单独签发，无需重新安装 DEB 或 MSI。详见[更新与发布说明](deploy/company/setup/UPDATE.md)。

## Claude Local Tools

在 Windows MSI、Linux DEB 或 macOS `.app` 的接入首页点击「Claude 本地环境」→「安装 / 更新到最新版」。无需 AURELIS 授权码。工具会优先在线核对并 SHA-256 校验 GitHub 上游最新版本，离线或已是最新时使用随安装器提供的最新内置版本，不会替换系统的 `ccam` 命令。Claude Code 需另行安装，首次添加账号需本人通过官方登录。原有 Claude 设置仍可能影响请求去向，本功能不会改写已有服务配置。

- 「打开 ccam 终端看板」直接启动 `ccam` 内置交互式终端看板；「打开网页额度看板」通过本机 `127.0.0.1:47321` 显示账号，关闭本地环境窗口后停止服务。
- Linux 切换器已升级为上游 `monitor.py` 监测与桌面切换界面（依赖 GTK 3 和 Python GI）；Windows 已安装切换器时优先启动本机已安装 UI 并提示是否需升级，首次使用会打开最新安装目录；macOS 已安装 `/Applications/Claude切换器.app` 时直接拉起，首次使用会打开包含 `installer/安装.command` 的完整官方安装套件。独立安装切换器涉及管理员权限、网络和时区调整。
- 「移除本地工具」仅移除当前版本文件。账号、登录、单独安装的切换器与其他版本保留。卸载接入助手前可先执行此操作。

通用包内置 [ccam v0.28.2](https://github.com/jhyunwoo/ccam/releases/tag/v0.28.2) 官方二进制（Windows / Linux / macOS 的 x64 与 ARM64，MIT License）、[YOURSJEYO/claude-switcher](https://github.com/YOURSJEYO/claude-switcher/tree/ad0d2da19d1d48043c1c9c0f4f4a27a946d342bd) 最新跨平台源码（`v1.10.0+ad0d2da`，**AGPL-3.0-only**，未修改原文随附完整 `LICENSE` / `README.md` / `SECURITY.md` 与对应源码），以及[套装固定提交](https://github.com/Reggie-sun/ccam-agent-setup-bundle/tree/c2b77f1075ca948cea1f39adc58365260fb8aa9c)中的额度看板和许可证。无 VPS 管理端或转发客户端。普通构建直接使用 `assets/` 下三个平台的 ZIP。更新内置离线基线时，在 `deploy/company/setup` 运行：

```sh
python3 build_claude_local.py /path/to/ccam-agent-setup-bundle /path/to/ccam-downloads /path/to/claude-switcher
python3 -B -m unittest test_claude_local
```

脚本核验所有下载文件 SHA-256 及 `claude-switcher` 的 `SHA256SUMS`，按清单从 Git 读取文件并写入 `manifest.json`。升级时同步审查版本、校验值和许可。

## NewMax

Windows 和 Linux 统一安装助手会为已安装的 NewMax 创建独立入口。使用授权码完成配置后，从 AURELIS 的 NewMax 入口打开。首次启动时可以选择「免登录使用」。点聊天框下方的模型名，展开 AURELIS 即可切换已授权的 Responses 模型。初次使用优先选择 GPT‑6.3 Astra，授权目录没有该项时选择首个兼容模型。

NewMax 会缓存服务商设置。助手只给它本次运行有效的随机凭据，通过本机回环地址把请求发送到固定的 AURELIS HTTPS 入口。原有 NewMax 配置和对话保留。需要清理时，先完全退出此独立入口，再使用助手的清理功能。

## 关于 Windows 首次打开蓝色安全提示（SmartScreen）

- 在正式完成微软商业代码签名认证前，未签名的独立 Windows `.exe` 首次双击时，系统会弹出「Windows 已保护你的电脑 / 未知发布者」蓝色提示，属于正常现象。
- **放行方式**：点击 **「更多信息」→「仍要运行」** 即可。
- 本仓库已内置 **Microsoft Azure Artifact Signing（原 Trusted Signing）** 与 `PKCS#12` Authenticode 自动签名流水线（参见 [`sign_windows.py`](deploy/company/setup/sign_windows.py) 与 [`.github/workflows/build-release.yml`](.github/workflows/build-release.yml)）；正式证书完成审核后，所有新发版包将自动携带微软信任数字签名。

---

## 自行核验与本地编译

### 1. 核验官方下载包 SHA-256
从官网下载后，可核对官网与本仓库 Release 公布的 `SHA-256`：

```powershell
# Windows PowerShell
Get-FileHash -Algorithm SHA256 .\AURELIS-Setup.exe
```

```bash
# Linux
sha256sum AURELIS-Setup.deb
```

### 2. 自行构建 Linux `.deb`（Ubuntu / Debian，需 Python 3.11+ 与 `dpkg-deb`）

```bash
python3 deploy/company/setup/build_linux.py --universal --out ./dist
```

### 3. 自行构建 Windows `.msi`（推荐 · 仅含 PSF 官方签名 Python 3.13.17 与纯 Python `setup.pyz`，需 `wixl` / `msitools`）

```bash
python3 deploy/company/setup/build_windows_msi.py --out ./dist
```

如需对自行编译的 `.msi` 或 `.exe` 启用 Authenticode 代码签名（`--sign-mode auto`）：

```bash
python3 deploy/company/setup/build_windows_msi.py --out ./dist --sign-mode auto
```

### 4. 自行构建 Windows `.exe`（旧版 NSIS 壳，需 `makensis` 与 `msiextract` / `msiexec`）

```bash
python3 deploy/company/setup/build_windows.py --universal --out ./dist
```

### 5. 运行自动化测试

```bash
cd deploy/company/setup
python3 -m unittest test_sign_windows test_ui_theme test_existing_clients test_unified_access test_build_windows
```

---

## License & Maintainer

- License: [MIT](LICENSE) — Copyright (c) 2026 **Ruijie Sun** (`@Reggie-sun`)
- Contact: `sunruijie42@gmail.com`

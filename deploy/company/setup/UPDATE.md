# Assistant Updates

安装包含更新入口的通用 DEB 或 MSI 后，在接入首页点击「检查并更新」。更新在后台下载，签名、平台、版本、文件校验和启动预检通过后，重新打开助手即可生效。不会自动关闭当前窗口。用户数据、官方登录和系统安装记录保持原样。系统显示安装包版本，助手按钮显示运行版本。

## Release

兼容现有启动程序和 Python 运行环境时，直接从此目录生成两端更新文件，无需重打 MSI 和 DEB。每次选择高于已发布版本的新三段式版本号。更新包包含助手程序以及相应的 Claude 本地工具资源，已安装的旧工具目录不会被原地覆盖。工具资源发生变化时，用户可在 Claude 本地环境中安装新版工具。

```sh
python3 -B build_update.py --version 2.0.21 --out /path/to/new-empty-directory
```

此命令在本机构建并签名，不上传。仅发布审核通过的输出。构建机通过 --key 指定与内置公钥对应的私钥文件，私钥不进入源码、输出和服务器。签名依赖构建机的 OpenSSL。客户端复用 Linux /usr/bin/openssl 或 Windows PowerShell 的 .NET 验签。

- 固定地址为 https://aurelisapi.com/downloads/updates/ 。先放行两个以 SHA-256 命名的 .pyz 文件，再原子替换 linux.json 和 windows.json。静态服务需允许匿名 GET，清单不缓存，版本文件可按文件名长期缓存。清单和更新包均不接受重定向。
- 两端 JSON 独立签名并绑定平台、协议、运行版本、内容大小和 SHA-256。更新包最大 64 MiB。旧更新包保留供正在下载的客户端使用。故障回退需以更高版本重新签发经过验证的旧代码。
- 未部署清单时仅核对官网安装包版本。官网入口不提供签名更新时，不会把网页上的安装包直接当作可执行更新。
- 更新仅覆盖 Python 模块和资源。安装器、引导代码、系统依赖、验签公钥或运行环境发生变化时，需要重新发布基础安装包。清理已下载的用户级版本前先退出助手，用户目录为 Linux ~/.local/share/AURELIS/AssistantUpdates 或 Windows %LOCALAPPDATA%\\AURELIS\\AssistantUpdates。移走该目录会恢复安装器自带版本。

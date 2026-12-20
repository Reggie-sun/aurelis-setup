"""Terminal commands for the Linux access assistant."""
import argparse
from getpass import getpass, GetPassWarning
import sys
import warnings

from engine import SetupError
import linux_apps
import linux_sandbox
from linux_setup import (
    GUI, LABELS, MODEL_CATALOG_HINT, ProjectLaunchError, compatible_clients,
    claude_desktop_policy_blocked,
    configured_model_groups, detect, effort_notice, install_selected_clients,
)
from repair import expire_reports, guidance, saved_notice, write_report


class Arguments(argparse.ArgumentParser):
    def error(self, message):
        # argparse normally repeats rejected arguments, including a pasted Key.
        super().error('参数无效。请使用 --help 查看命令，需要 Key 时助手会在终端询问。')


def report(app, code, skipped=()):
    is_unified = getattr(app, 'unified', False)
    kwargs = {'unified': True} if is_unified else {}
    path, _, summary = write_report(app.state.parent / 'reports', app.line, code,
                                    version='1.2', linux=True, personal=app.personal,
                                    skipped=skipped, **kwargs)
    print(guidance(code, app.personal, **kwargs)[1], file=sys.stderr)
    print(f'修复文档 {path}' if path else summary, file=sys.stderr)
    return 1


def available_apps(personal, features=(), *, unified=False):
    allowed = (compatible_clients(linux_apps.APPS, personal, features, unified=True)
               if unified else compatible_clients(linux_apps.APPS, personal, features))
    return {name: item for name, item in linux_apps.APPS.items() if name in allowed}


def list_apps(app, apps):
    found = detect(app.home)
    for section, is_desktop in (('CLI', False), ('桌面 App', True)):
        print(section)
        for name, item in apps.items():
            if (name in GUI) == is_desktop:
                status = ('已安装' if name in found else
                          '可安装' if linux_apps.can_install(name) else
                          f'官方命令见 official {name}' if item.command else f'官方安装说明见 official {name}')
                print(f'  {name:<16} {item.label} · {status}')
    return 0


def check_codex():
    """Print the sandbox result and the steps to copy. Never request administrator access here."""
    problem = linux_sandbox.problem()
    if not problem:
        print('Codex 命令环境检查通过。')
        return 0
    print(problem)
    if commands := linux_sandbox.commands():
        print('可在终端运行以下官方步骤，或在图形助手中点击修复：')
        print(commands)
    print(f'官方说明 {linux_sandbox.DOCS}')
    return 1


def configure(app, merge, restore=None, *, initial_key=None):
    options = {'restore': restore} if restore else {}
    try:
        args = () if initial_key is None else (initial_key,)
        ready, skipped = app.setup(merge, *args, **options)
    except SetupError as exc:
        if exc.code != 'AUTH_REQUIRED':
            raise
        is_unified = getattr(app, 'unified', False)
        print(app.key_source)
        if is_unified:
            print('API Key 页面 ' + app.key_url)
            prompt = 'AURELIS Key（输入不会显示） '
        else:
            print('API Key 页面 ' + app.key_url if app.personal else '企业专线页面 ' + app.key_url)
            prompt = '个人 API Key（输入不会显示） ' if app.personal else '企业设备 Key（输入不会显示） '
        try:
            with warnings.catch_warnings():
                warnings.simplefilter('error', GetPassWarning)
                supplied = getpass(prompt).strip()
        except (EOFError, GetPassWarning, KeyboardInterrupt):
            print('请在交互终端输入 Key。', file=sys.stderr)
            return 2
        if not supplied:
            print('未接入。')
            return 2
        ready, skipped = app.setup(merge, supplied, **options)
    if ready:
        clients = [name for name in ready if name != 'AURELIS']
        if LABELS['claude-desktop'] in clients and claude_desktop_policy_blocked():
            clients.remove(LABELS['claude-desktop'])
            print('Claude Desktop 受本机系统设置限制，暂不可用。配置已保留，请联系管理员核对设置后重新打开助手。')
        if clients:
            print('配置已完成，可以打开客户端使用：' + '、'.join(clients))
            print('发送一条消息并收到回复即可确认可用。')
        if notice := effort_notice(app):
            print(notice)
        if getattr(app, 'unified', False):
            import coexist
            coexist_note = coexist.describe_coexist_summary(
                getattr(app, 'native_coexist_modes', {}) or {},
                claude_isolated=bool(getattr(app, 'claude_desktop_isolated', False)),
            )
            if coexist_note:
                print(coexist_note)
        if clients:
            print('使用 launch <id> 或桌面专用入口打开客户端。')
        if {LABELS[name] for name in linux_sandbox.CLIENTS}.intersection(clients):
            check_codex()
    if notice := saved_notice(app.saved, app.left):
        print(notice.lstrip())
    for path in dict.fromkeys(filter(None, app.blocked.values())):
        names = [name for name in LABELS if app.blocked.get(name) == path]
        print('、'.join(LABELS[name] for name in names) + f' 的接入配置已被改动或无法读取：{path}', file=sys.stderr)
        print(f'先保留副本再恢复，请运行 restore {names[0]}', file=sys.stderr)
    return report(app, 'PARTIAL', skipped) if skipped else 0


def main(app, merge, args, *, initial_key=None, prog=None):
    is_unified = getattr(app, 'unified', False)
    name = prog or ('aurelis-setup' if is_unified else 'aurelis-personal-setup' if app.personal else f'aurelis-setup-{app.line}')
    parser = Arguments(prog=name, description=f'AURELIS 接入 · {app.quota_label}')
    actions = parser.add_subparsers(dest='action', metavar='命令')
    models = actions.add_parser('models', help='查看当前来源的已配置模型和平台目录')
    models.add_argument('--refresh', action='store_true', help='从官网更新本次显示的公开目录，不发送 Key')
    actions.add_parser('list', help='显示支持的 CLI 和桌面 App')
    actions.add_parser('install', help='安装指定客户端').add_argument('clients', nargs='+', metavar='ID')
    actions.add_parser('official', help='显示官方来源和安装命令').add_argument('clients', nargs='*', metavar='ID')
    actions.add_parser('configure', help='配置已经安装的客户端')
    launch = actions.add_parser('launch', help='打开已配置的客户端')
    launch.add_argument('client', metavar='ID')
    launch.add_argument('--project', metavar='目录', help='在支持的客户端中打开本次项目文件夹')
    actions.add_parser('restore', help='保留副本后恢复一个客户端的接入配置').add_argument('client', metavar='ID')
    actions.add_parser('codex-check', help='检查 Codex 能否在本机执行命令')
    egress = actions.add_parser('egress', help='配置、检查或清理固定出口 VPS 与专属隔离浏览器')
    egress_actions = egress.add_subparsers(dest='egress_action', metavar='子命令')
    eg_setup = egress_actions.add_parser('setup', help='一键配置内置受管 Mihomo 内核（或 Clash Verge Rev / FlClash）与专属浏览器')
    eg_setup.add_argument('--client', choices=['aurelis-mihomo', 'clash-verge', 'flclash'], default='aurelis-mihomo',
                          help='代理引擎：默认 aurelis-mihomo（内置受管内核，免第三方、不冲突），也可选 clash-verge / flclash')
    eg_setup.add_argument('--mode', choices=['isolated-browser', 'system-proxy', 'tun'], default='isolated-browser',
                          help='接管模式：isolated-browser（默认隔离浏览器）、system-proxy 或 tun')
    eg_setup.add_argument('--chain-proxy', metavar='URL', help='可选：前置链式代理（如 http://127.0.0.1:7890）')
    eg_setup.add_argument('--mihomo-bin', metavar='路径', help='可选：指定本地 Mihomo 二进制路径')
    eg_setup.add_argument('--install-browser', action='store_true', help='未检测到浏览器时自动尝试安装')
    eg_setup.add_argument('--deb', metavar='路径', help='可选：本地官方 .deb 代理客户端安装包路径')
    eg_setup.add_argument('--no-launch', action='store_true', help='仅写入配置，不自动启动代理引擎')
    eg_setup.add_argument('--check', action='store_true', help='配置完成后立刻执行出口 IP 自检')
    egress_actions.add_parser('start', help='启动已配置的固定出口服务')
    egress_actions.add_parser('stop', help='停止内置受管 Mihomo 固定出口服务')
    egress_actions.add_parser('status', help='查看固定出口引擎运行状态')
    eg_browser = egress_actions.add_parser('browser', help='打开 AURELIS 专属隔离浏览器')
    eg_browser.add_argument('--url', metavar='URL', help='启动后打开的初始网址')
    egress_actions.add_parser('check', help='核对当前固定出口代理的实际公网 IP')
    egress_actions.add_parser('mobile', help='显示手机端（小火箭 / FlClash / Clash / sing-box）专属订阅入口链接')
    eg_clean = egress_actions.add_parser('cleanup', help='撤回固定出口配置与专属浏览器快捷方式')
    eg_clean.add_argument('--purge-browser-profile', action='store_true', help='同时删除隔离浏览器的本地数据目录')
    actions.add_parser('cleanup', help='恢复接入配置并保留已安装软件')
    options = parser.parse_args(args)
    expire_reports(app.state.parent / 'reports')
    apps = available_apps(app.personal, app.features, unified=is_unified) if is_unified else available_apps(app.personal, app.features)
    action = options.action or 'list'
    selected = getattr(options, 'clients', [])
    if any(name not in apps for name in selected):
        parser.error('unknown client')
    try:
        if action == 'models':
            from model_catalog import directory_lines
            groups = configured_model_groups(app.clients(), app.blocked)
            if groups:
                print('当前来源上次配置的模型')
                for ids, labels in groups.items():
                    print('、'.join(labels) + ' · ' + '、'.join(ids))
                print(MODEL_CATALOG_HINT)
            else:
                print('当前来源暂无已配置的模型。请先运行 configure。')
            directory = directory_lines()
            source = '安装包快照'
            if options.refresh and directory:
                from model_catalog import online_directory
                try:
                    directory = online_directory()
                    source = '在线目录'
                except SetupError:
                    print('在线目录暂时不可用，显示安装包快照。', file=sys.stderr)
            if directory:
                print(f'平台模型目录 · {source}（不代表当前 Key 已开通）')
                for line in directory:
                    print(line)
            return 0
        if action == 'list':
            return list_apps(app, apps)
        if action == 'official':
            for name in dict.fromkeys(selected or apps):
                item = apps[name]
                print(f'{item.label} · {item.url}')
                if command := item.command:
                    print(f'  {command}')
                elif linux_apps.can_install(name):
                    print(f'  由接入助手自动下载。运行 {parser.prog} install {name}')
            return 0
        if action == 'install':
            tasks = list(dict.fromkeys(selected))
            failed = (install_selected_clients(app.home, tasks, app.personal, app.features, unified=True)
                      if is_unified else install_selected_clients(app.home, tasks, app.personal, app.features))
            for name in dict.fromkeys([*tasks, *failed]):
                print(f'{apps[name].label} · ' + failed.get(name, '已安装'))
            if failed:
                for name in failed:
                    if apps[name].command:
                        print(f'查看官方安装命令 {parser.prog} official {name}', file=sys.stderr)
                return report(app, 'INSTALL_FAILED', [apps[name].label for name in failed])
            print('运行 configure 接入已安装的客户端。')
            return 0
        if action == 'configure':
            return configure(app, merge, initial_key=initial_key)
        if action == 'restore':
            compat = (compatible_clients({options.client: None}, app.personal, app.features, unified=True)
                      if is_unified else compatible_clients({options.client: None}, app.personal, app.features))
            if options.client not in LABELS or not compat:
                parser.error('unknown client')
            return configure(app, merge, options.client, initial_key=initial_key)
        if action == 'codex-check':
            if not linux_sandbox.CLIENTS & detect(app.home).keys():
                print('未检测到 Codex。')
                return 0
            return check_codex()
        if action == 'launch':
            compat = (compatible_clients({options.client: None}, app.personal, app.features, unified=True)
                      if is_unified else compatible_clients({options.client: None}, app.personal, app.features))
            if options.client not in LABELS or not compat:
                parser.error('unknown client')
            try:
                launch_options = {} if options.project is None else {'project': options.project}
                return app.launch(options.client, **launch_options) or 0
            except ProjectLaunchError as exc:
                print(str(exc), file=sys.stderr)
                return 2
            except KeyError:
                return report(app, app.unconfigured(options.client))
            except FileNotFoundError:
                return report(app, 'CLIENT_MISSING')
        if action == 'egress':
            from pathlib import Path
            import egress_setup
            sub = options.egress_action or 'check'
            if sub == 'cleanup':
                egress_setup.cleanup_egress(
                    app.line,
                    purge_browser_profile=bool(getattr(options, 'purge_browser_profile', False)),
                    home=app.home,
                )
                print('已清理固定出口配置并恢复代理客户端设置。')
                return 0
            if sub == 'start':
                res = egress_setup.start_egress(app.line, home=app.home)
                ok = bool(res.get('ok'))
                print(res.get('detail') or res.get('status'), file=sys.stdout if ok else sys.stderr)
                return 0 if ok else 1
            if sub == 'stop':
                res = egress_setup.stop_egress(app.line, home=app.home)
                ok = bool(res.get('ok'))
                print(res.get('detail') or res.get('status'), file=sys.stdout if ok else sys.stderr)
                return 0 if ok else 1
            if sub == 'status':
                st = egress_setup.egress_status(app.line, home=app.home)
                if not st.get('configured'):
                    print(st.get('detail') or '尚未配置固定出口。', file=sys.stderr)
                    return 1
                state_word = '运行中' if st.get('running') else '未启动'
                ver = f' · {st["version"]}' if st.get('version') else ''
                node = f' · 当前固定节点 {st["active_fixed_node"]}' if st.get('active_fixed_node') else ''
                print(f'固定出口状态：{state_word}（{st["client"]}{ver} · {st["mode"]} · 预期 IP {st["expected_ipv4"]}{node}）')
                return 0 if st.get('running') else 1
            if sub == 'browser':
                res = egress_setup.open_egress_browser(
                    app.line,
                    home=app.home,
                    start_url=getattr(options, 'url', None),
                )
                stream = sys.stdout if res.get('ok') else sys.stderr
                print(res.get('detail') or res.get('status'), file=stream)
                return 0 if res.get('ok') else 1
            if sub == 'check':
                res = egress_setup.check_egress(app.line, home=app.home)
                ok = res.get('status') == 'verified'
                print(res.get('detail') or res.get('status'), file=sys.stdout if ok else sys.stderr)
                return 0 if ok else 1
            if sub == 'mobile':
                url = egress_setup.load_subscription_url(app.line, home=app.home)
                if not url:
                    print('尚未保存手机订阅链接，请先运行 egress setup。', file=sys.stderr)
                    return 1
                print('手机与多端订阅接入页（支持 iOS 小火箭 / FlClash / Clash / sing-box，含二维码；请勿外传）：')
                print(url)
                return 0
            if sub == 'setup':
                if app.personal or not app.route:
                    print('请使用已分配固定出口 VPS 的专线 Key（--source <企业编号>）。', file=sys.stderr)
                    return 2
                key = initial_key or app.read_device(app.name)
                if not key:
                    print(app.key_source)
                    try:
                        with warnings.catch_warnings():
                            warnings.simplefilter('error', GetPassWarning)
                            key = getpass('企业设备 Key（输入不会显示） ').strip()
                    except (EOFError, GetPassWarning, KeyboardInterrupt):
                        print('请在交互终端输入 Key。', file=sys.stderr)
                        return 2
                if not key:
                    print('未输入 Key，已取消。', file=sys.stderr)
                    return 2
                res = egress_setup.setup_egress(
                    app.line,
                    route=app.route,
                    key=key,
                    client_id=options.client,
                    mode=options.mode,
                    chain_proxy=options.chain_proxy,
                    auto_install_client=True,
                    auto_install_browser=bool(options.install_browser),
                    auto_launch_client=not bool(options.no_launch),
                    verify_ip=bool(options.check),
                    archive_path=Path(sys.argv[0]).resolve(),
                    home=app.home,
                    desktop_dir=app.desktop,
                    menu_dir=app.menu,
                    installer_deb=Path(options.deb) if options.deb else None,
                    mihomo_bin=Path(options.mihomo_bin) if options.mihomo_bin else None,
                )
                st = res['state']
                print(f'固定出口配置完成：{st["client"]} · 模式 {st["mode"]} · 预期出口 IP {st["expected_ipv4"]}')
                if st.get('browser'):
                    print(f'专属浏览器已绑定：{st["browser"]["label"]}（端口 127.0.0.1:{st["browser_port"]}）')
                else:
                    print('未检测到 Chrome / Edge / Chromium / Firefox，可加 --install-browser 安装浏览器。', file=sys.stderr)
                if res.get('subscription_url'):
                    print('手机端接入（小火箭 / FlClash / Clash / sing-box）：运行 egress mobile 获取专属订阅页与二维码链接。')
                if res.get('ip_check'):
                    chk = res['ip_check']
                    ok = chk.get('status') == 'verified'
                    print(chk.get('detail') or chk.get('status'), file=sys.stdout if ok else sys.stderr)
                    return 0 if ok else 1
                return 0
            parser.error('unknown egress command')
        app.run(cleanup=True)
        try:
            import egress_setup
            egress_setup.cleanup_egress(app.line, home=app.home)
        except Exception:
            pass
        print('已撤销本次接入配置。已安装的软件和聊天记录会保留。' + saved_notice(app.saved, app.left))
        return 0
    except SetupError as exc:
        if notice := saved_notice(app.saved, app.left, app.conflicts):
            print(notice.lstrip(), file=sys.stderr)
        return report(app, 'CLEANUP' if action == 'cleanup' else exc.code)
    except (OSError, ValueError):
        return report(app, 'CLEANUP' if action == 'cleanup' else 'INTERNAL')

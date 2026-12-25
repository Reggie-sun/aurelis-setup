"""Pure-stdlib Mihomo/Clash profile generator for AURELIS one-stop fixed-egress setup."""
from __future__ import annotations

import base64
from datetime import datetime
import ipaddress
import json
import os
import re
from urllib.parse import parse_qs, quote, unquote, urlsplit

from engine import SetupError

FIXED_GROUP = '🔒 AURELIS-固定出口'
OVERSEAS_GROUP = '🌐 AURELIS-海外分流'
CHAIN_PROXY_NAME = '🚀 前置中转-已有代理'
ROUTING_REVISION = 4  # Rebuild only auto-managed profiles when routing semantics change.
DEFAULT_MIXED_PORT = 7897
DEFAULT_BROWSER_PORT = 17897
DEFAULT_MANAGED_MIXED_PORT = 17896
DEFAULT_MANAGED_BROWSER_PORT = 17897
DEFAULT_MANAGED_CTRL_PORT = 19097
ALLOWED_PROXY_TYPES = frozenset({'ss', 'trojan', 'vless', 'hysteria2', 'socks5', 'http'})
ALLOWED_QUOTA_STATUSES = frozenset({'active', 'quota_exceeded', 'expired', 'suspended', 'revoked'})
HOST_RE = re.compile(r'^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$')
EGRESS_ID_RE = re.compile(r'^[a-z0-9][a-z0-9-]{0,31}$')
_QUOTA_MODE_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_-]{0,47}$')
_LOCALE_RE = re.compile(r'^[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8}){0,2}$')
_ISO_DATETIME_RE = re.compile(r'^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})$')

FIXED_AI_DOMAINS = (
    # Anthropic / Claude
    'anthropic.com', 'claude.ai', 'claude.com', 'claudeusercontent.com',
    'statsigapi.net', 'intercom.io', 'intercomcdn.com', 'stripe.com',
    'hcaptcha.com', 'challenges.cloudflare.com',
    # OpenAI / ChatGPT / Codex
    'openai.com', 'chatgpt.com', 'oaistatic.com', 'oaiusercontent.com',
    'auth0.com', 'arkoselabs.com', 'funcaptcha.com',
    # Google / Gemini / Antigravity
    'antigravity.google', 'gemini.google.com', 'aistudio.google.com',
    'generativelanguage.googleapis.com', 'cloudcode-pa.googleapis.com',
    'daily-cloudcode-pa.sandbox.googleapis.com', 'accounts.google.com',
    'oauth2.googleapis.com', 'apis.google.com', 'gstatic.com',
    'googleusercontent.com', 'google.com', 'googleapis.com',
    'deepmind.com', 'deepmind.google', 'withgoogle.com', 'gvt1.com', 'gvt2.com',
    # Exit IP verification
    'ipify.org', 'ipinfo.io', 'ifconfig.me', 'icanhazip.com', 'ip.sb', 'whoer.net',
)

# Mirrored from company-egress/sub_portal.mjs for bundled and offline clients.
WORKBUDDY_DIRECT_DOMAINS = (
    'workbuddy.cn', 'codebuddy.cn', 'tencent.com', 'qq.com', 'gtimg.com', 'qpic.cn', 'wechat.com',
    'acc-1258344699.cos.accelerate.myqcloud.com', 'client-pkg-1258344699.cos.accelerate.myqcloud.com', 'cs-res-1258344699.file.myqcloud.com',
    'fe-static.ima.myqcloud.com',
    'docs-ai-user-history-1251316161.cos.ap-guangzhou.myqcloud.com',
)
CN_DIRECT_DOMAINS = (
    *WORKBUDDY_DIRECT_DOMAINS,
    'deepseek.com', 'doubao.com', 'ark.cn-beijing.volces.com', 'bigmodel.cn',
    'moonshot.cn', 'kimi.com', 'minimaxi.com', 'dashscope.aliyuncs.com', 'cn-beijing.maas.aliyuncs.com',
    'aliyun.com',
    'cn', 'baidu.com', 'bdstatic.com', 'taobao.com', 'tmall.com', 'alicdn.com',
    'alipay.com', 'jd.com', '360buyimg.com', 'feishu.cn',
    'larkoffice.com', 'dingtalk.com', 'bytedance.com', 'douyin.com',
    'bilibili.com', 'hdslb.com', 'zhihu.com', '163.com', '126.com',
    'netease.com', 'mi.com', 'xiaomi.com', 'huawei.com', 'wps.cn',
    'kdocs.cn', 'meituan.com', 'ctrip.com', '12306.cn',
)


def _valid_global_host(value: str, *, allow_loopback: bool = False) -> str:
    raw = str(value or '').strip()
    if not raw:
        raise SetupError('UNTRUSTED')
    try:
        addr = ipaddress.ip_address(raw)
        if allow_loopback and addr.is_loopback:
            return str(addr)
        if not addr.is_global or addr.is_multicast:
            raise SetupError('UNTRUSTED')
        return str(addr)
    except ValueError:
        pass
    low = raw.lower().rstrip('.')
    if allow_loopback and low == 'localhost':
        return '127.0.0.1'
    if not HOST_RE.fullmatch(low) or low == 'localhost' or low.endswith('.local'):
        raise SetupError('UNTRUSTED')
    return low


def _valid_port(value) -> int:
    if isinstance(value, str) and value.strip().isdigit():
        value = int(value.strip())
    if type(value) is not int or not (1 <= value <= 65535):
        raise SetupError('UNTRUSTED')
    return value


def _validate_locale(value: str | None) -> str | None:
    raw = str(value or '').strip().replace('_', '-')
    if not raw or len(raw) > 32 or not _LOCALE_RE.fullmatch(raw):
        return None
    parts = raw.split('-')
    norm = [parts[0].lower()]
    for part in parts[1:]:
        if len(part) == 2 and part.isalpha():
            norm.append(part.upper())
        elif len(part) == 4 and part.isalpha():
            norm.append(part.title())
        else:
            norm.append(part)
    return '-'.join(norm)


def _validate_non_neg_int(value) -> int:
    if type(value) is not int or value < 0:
        raise SetupError('UNTRUSTED')
    return value


def _validate_quota(raw: dict) -> dict:
    if not isinstance(raw, dict):
        raise SetupError('UNTRUSTED')
    status = str(raw.get('status') or '').strip()
    if status not in ALLOWED_QUOTA_STATUSES:
        raise SetupError('UNTRUSTED')
    clean: dict = {'status': status}
    for key in ('used_bytes', 'quota_bytes', 'remaining_bytes', 'speed_limit_mbps', 'device_limit'):
        if key in raw and raw[key] is not None:
            clean[key] = _validate_non_neg_int(raw[key])
    if 'reset_day' in raw and raw['reset_day'] is not None:
        rday = raw['reset_day']
        if type(rday) is not int or not (1 <= rday <= 31):
            raise SetupError('UNTRUSTED')
        clean['reset_day'] = rday
    if 'expires_at' in raw and raw['expires_at'] is not None:
        exp = str(raw['expires_at']).strip()
        if not _ISO_DATETIME_RE.fullmatch(exp):
            raise SetupError('UNTRUSTED')
        try:
            datetime.fromisoformat(exp.replace('Z', '+00:00'))
        except ValueError:
            raise SetupError('UNTRUSTED') from None
        clean['expires_at'] = exp
    if 'quota_mode' in raw and raw['quota_mode'] is not None:
        qmode = str(raw['quota_mode']).strip()
        if not _QUOTA_MODE_RE.fullmatch(qmode):
            raise SetupError('UNTRUSTED')
        clean['quota_mode'] = qmode
    return clean


def _format_proxy_bytes(num: int) -> str:
    val = max(0, int(num))
    if val >= 1_000_000_000_000:
        return f'{val / 1_000_000_000_000:.2f} TB'
    if val >= 1_000_000_000:
        return f'{val / 1_000_000_000:.1f} GB'
    if val >= 1_000_000:
        return f'{val / 1_000_000:.1f} MB'
    if val >= 1_000:
        return f'{val / 1_000:.1f} KB'
    return f'{val} B'


def format_quota_summary(quota: dict | None) -> str:
    """Format an optional validated quota dict as a concise Chinese proxy-scale summary."""
    if not isinstance(quota, dict) or not quota:
        return ''
    status = str(quota.get('status') or 'active').strip()
    status_labels = {
        'quota_exceeded': '流量已用满',
        'expired': '已到期',
        'suspended': '已暂停',
        'revoked': '已停用',
    }
    parts: list[str] = []
    if status in status_labels:
        parts.append(status_labels[status])
    used = quota.get('used_bytes')
    total = quota.get('quota_bytes')
    if type(used) is int and type(total) is int and total > 0:
        parts.append(f'已用 {_format_proxy_bytes(used)} / {_format_proxy_bytes(total)}')
    elif type(used) is int:
        parts.append(f'已用 {_format_proxy_bytes(used)}')
    reset_day = quota.get('reset_day')
    if type(reset_day) is int and 1 <= reset_day <= 31:
        parts.append(f'每月 {reset_day} 日重置')
    elif isinstance(quota.get('expires_at'), str) and len(quota['expires_at']) >= 10:
        parts.append(f'到期 {quota["expires_at"][:10]}')
    return ' · '.join(parts)


def validate_egress_bundle(doc: dict) -> dict:
    """Validate an authenticated /v1/client-egress payload strictly."""
    if not isinstance(doc, dict):
        raise SetupError('UNTRUSTED')
    line_id = str(doc.get('line_id') or '').strip()
    if not re.fullmatch(r'[a-z][a-z0-9-]{0,27}', line_id):
        raise SetupError('UNTRUSTED')
    raw_egresses = doc.get('egresses')
    if not isinstance(raw_egresses, list) or not raw_egresses or len(raw_egresses) > 32:
        raise SetupError('UNTRUSTED')

    egresses = []
    seen = set()
    for item in raw_egresses:
        if not isinstance(item, dict):
            raise SetupError('UNTRUSTED')
        eid = str(item.get('id') or '').strip().lower()
        if not EGRESS_ID_RE.fullmatch(eid) or eid in seen:
            raise SetupError('UNTRUSTED')
        seen.add(eid)
        name = str(item.get('name') or eid).strip()
        if not 0 < len(name) <= 64 or not name.isprintable():
            raise SetupError('UNTRUSTED')
        try:
            ipv4 = ipaddress.IPv4Address(str(item.get('ipv4') or '').strip())
        except ValueError:
            raise SetupError('UNTRUSTED') from None
        if not ipv4.is_global or ipv4.is_multicast:
            raise SetupError('UNTRUSTED')
        raw_ipv6 = item.get('ipv6')
        ipv6 = None
        if raw_ipv6:
            try:
                ip6 = ipaddress.IPv6Address(str(raw_ipv6).strip())
            except ValueError:
                raise SetupError('UNTRUSTED') from None
            if not ip6.is_global or ip6.is_multicast:
                raise SetupError('UNTRUSTED')
            ipv6 = str(ip6)
        auth_family = item.get('openai_auth_family', 6 if ipv6 else 4)
        if auth_family not in (4, 6) or (auth_family == 6 and not ipv6):
            auth_family = 4

        proxy = item.get('proxy')
        if not isinstance(proxy, dict):
            raise SetupError('UNTRUSTED')
        ptype = str(proxy.get('type') or '').strip().lower()
        if ptype not in ALLOWED_PROXY_TYPES:
            raise SetupError('UNTRUSTED')
        server = _valid_global_host(str(proxy.get('server') or ''))
        port = _valid_port(proxy.get('port'))
        clean_proxy = _sanitize_proxy_dict(proxy)
        clean_proxy.pop('name', None)
        clean_proxy['type'] = ptype
        clean_proxy['server'] = server
        clean_proxy['port'] = port
        egress_entry = {
            'id': eid,
            'name': name,
            'ipv4': str(ipv4),
            'ipv6': ipv6,
            'openai_auth_family': auth_family,
            'proxy': clean_proxy,
        }
        raw_tz = item.get('timezone')
        if raw_tz:
            import clock_sync
            valid_tz = clock_sync.validate_iana_timezone(str(raw_tz))
            if valid_tz:
                egress_entry['timezone'] = valid_tz
        raw_locale = item.get('locale')
        if raw_locale:
            valid_locale = _validate_locale(str(raw_locale))
            if valid_locale:
                egress_entry['locale'] = valid_locale
        egresses.append(egress_entry)

    default_id = str(doc.get('default_egress_id') or '').strip().lower()
    if default_id not in seen:
        default_id = egresses[0]['id']

    raw_bypass = doc.get('relay_bypass_hosts')
    bypass = []
    if isinstance(raw_bypass, list):
        for host in raw_bypass:
            if isinstance(host, str) and HOST_RE.fullmatch(host.strip().lower()):
                h = host.strip().lower()
                if h not in bypass:
                    bypass.append(h)
    if 'aurelisapi.com' not in bypass:
        bypass.insert(0, 'aurelisapi.com')

    version = str(doc.get('profile_version') or '').strip()
    if not version or len(version) > 64 or not re.fullmatch(r'[A-Za-z0-9._-]+', version):
        version = 'v1'

    sub_url = None
    raw_sub = doc.get('subscription_url')
    if isinstance(raw_sub, str) and raw_sub.strip():
        cand = raw_sub.strip()
        parsed_sub = urlsplit(cand)
        sub_host = (parsed_sub.hostname or '').lower()
        if (
            parsed_sub.scheme == 'https'
            and (sub_host == 'aurelisapi.com' or sub_host.endswith('.aurelisapi.com'))
            and not parsed_sub.username
            and not parsed_sub.password
            and not any(c.isspace() for c in cand)
            and len(cand) <= 512
        ):
            sub_url = cand

    result = {
        'line_id': line_id,
        'name': str(doc.get('name') or line_id).strip()[:64],
        'profile_version': version,
        'default_egress_id': default_id,
        'relay_bypass_hosts': bypass,
        'egresses': egresses,
    }
    if sub_url:
        result['subscription_url'] = sub_url
    if 'quota' in doc and doc['quota'] is not None:
        result['quota'] = _validate_quota(doc['quota'])
    return result


parse_client_egress_bundle = validate_egress_bundle


def parse_chain_proxy(spec: str | dict | None) -> dict | None:
    """Parse an optional user front proxy for Mihomo dialer-proxy chaining."""
    if spec is None:
        return None
    if isinstance(spec, dict):
        ptype = str(spec.get('type') or '').strip().lower()
        if ptype not in ALLOWED_PROXY_TYPES:
            raise ValueError('不支持的前置代理协议')
        allow_local = ptype in ('http', 'socks5')
        server = _valid_global_host(str(spec.get('server') or ''), allow_loopback=allow_local)
        port = _valid_port(spec.get('port'))
        out = _sanitize_proxy_dict(spec, for_chain=True)
        out['name'] = CHAIN_PROXY_NAME
        out['type'] = ptype
        out['server'] = server
        out['port'] = port
        return out

    raw = str(spec).strip()
    if not raw:
        return None
    if '://' not in raw:
        raw = 'http://' + raw
    parsed = urlsplit(raw)
    scheme = parsed.scheme.lower()

    if scheme in ('http', 'https', 'socks5', 'socks5h', 'socks'):
        if not parsed.hostname or not parsed.port:
            raise ValueError('前置代理地址缺少主机或端口')
        host = _valid_global_host(parsed.hostname, allow_loopback=True)
        port = _valid_port(parsed.port)
        ptype = 'socks5' if scheme.startswith('socks') else 'http'
        out = {'name': CHAIN_PROXY_NAME, 'type': ptype, 'server': host, 'port': port}
        if parsed.username:
            out['username'] = unquote(parsed.username)
        if parsed.password:
            out['password'] = unquote(parsed.password)
        if scheme == 'https':
            out['tls'] = True
        return out

    if scheme == 'trojan':
        if not parsed.hostname or not parsed.port or not parsed.username:
            raise ValueError('Trojan 前置代理链接不完整')
        qs = parse_qs(parsed.query)
        out = {
            'name': CHAIN_PROXY_NAME,
            'type': 'trojan',
            'server': _valid_global_host(parsed.hostname),
            'port': _valid_port(parsed.port),
            'password': unquote(parsed.username),
            'udp': True,
        }
        if sni := (qs.get('sni') or qs.get('peer') or [''])[0].strip():
            out['sni'] = _valid_global_host(sni)
        return out

    if scheme == 'ss':
        if not parsed.hostname or not parsed.port:
            raise ValueError('Shadowsocks 前置代理链接不完整')
        userinfo = unquote(parsed.username or '')
        if parsed.password is not None:
            cipher, password = userinfo, unquote(parsed.password)
        else:
            padded = userinfo + '=' * (-len(userinfo) % 4)
            try:
                decoded = base64.urlsafe_b64decode(padded.encode('ascii')).decode('utf-8')
            except Exception as exc:
                raise ValueError('Shadowsocks 凭据编码无效') from exc
            if ':' not in decoded:
                raise ValueError('Shadowsocks 凭据缺少加密方式')
            cipher, password = decoded.split(':', 1)
        return {
            'name': CHAIN_PROXY_NAME,
            'type': 'ss',
            'server': _valid_global_host(parsed.hostname),
            'port': _valid_port(parsed.port),
            'cipher': cipher.strip(),
            'password': password,
            'udp': True,
        }

    if scheme == 'vless':
        if not parsed.hostname or not parsed.port or not parsed.username:
            raise ValueError('VLESS 前置代理链接不完整')
        qs = parse_qs(parsed.query)
        out = {
            'name': CHAIN_PROXY_NAME,
            'type': 'vless',
            'server': _valid_global_host(parsed.hostname),
            'port': _valid_port(parsed.port),
            'uuid': unquote(parsed.username),
            'tls': True,
            'udp': True,
            'network': (qs.get('type') or ['tcp'])[0],
            'client-fingerprint': (qs.get('fp') or ['chrome'])[0],
        }
        if flow := (qs.get('flow') or [''])[0].strip():
            out['flow'] = flow
        if sni := (qs.get('sni') or [''])[0].strip():
            out['servername'] = _valid_global_host(sni)
        if pbk := (qs.get('pbk') or [''])[0].strip():
            out['reality-opts'] = {
                'public-key': pbk,
                'short-id': (qs.get('sid') or [''])[0].strip(),
            }
        return out

    raise ValueError(f'不支持的前置代理协议：{scheme}')


def is_local_port_free(port: int, *, os_name: str | None = None) -> bool:
    """Return True if TCP 127.0.0.1:<port> is not currently bound by another listener."""
    import socket
    for family, host in ((socket.AF_INET, '127.0.0.1'), (socket.AF_INET6, '::1')):
        try:
            with socket.socket(family, socket.SOCK_STREAM) as probe:
                probe.settimeout(0.1)
                if probe.connect_ex((host, port)) == 0:
                    return False
        except OSError:
            pass
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            # On POSIX, allow binding over stale TIME_WAIT sockets left by a just-stopped
            # Mihomo instance while still failing EADDRINUSE against any active LISTEN socket.
            # Never set SO_REUSEADDR on Windows where it can shadow an active listener.
            if (os_name or os.name) != 'nt':
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(('127.0.0.1', port))
            return True
    except OSError:
        return False


def choose_ports(
    preferred_mixed: int = DEFAULT_MIXED_PORT,
    preferred_browser: int = DEFAULT_BROWSER_PORT,
    *,
    avoid_ports: set[int] | tuple[int, ...] = (),
    check_available: bool = False,
) -> tuple[int, int]:
    """Select distinct local ports avoiding any user front-proxy or already-bound port."""
    avoid = set(avoid_ports)
    mixed = preferred_mixed
    while (mixed in avoid or (check_available and not is_local_port_free(mixed))) and mixed < 65000:
        mixed += 1
    avoid.add(mixed)
    browser = preferred_browser
    while (browser in avoid or (check_available and not is_local_port_free(browser))) and browser < 65000:
        browser += 1
    return mixed, browser


def choose_managed_ports(
    preferred_mixed: int = DEFAULT_MANAGED_MIXED_PORT,
    preferred_browser: int = DEFAULT_MANAGED_BROWSER_PORT,
    preferred_ctrl: int = DEFAULT_MANAGED_CTRL_PORT,
    *,
    avoid_ports: set[int] | tuple[int, ...] = (),
    check_available: bool = False,
) -> tuple[int, int, int]:
    """Select three distinct non-conflicting local ports for the AURELIS-managed Mihomo core."""
    avoid = set(avoid_ports)
    mixed, browser = choose_ports(
        preferred_mixed,
        preferred_browser,
        avoid_ports=avoid,
        check_available=check_available,
    )
    avoid.update({mixed, browser})
    ctrl = preferred_ctrl
    while (ctrl in avoid or (check_available and not is_local_port_free(ctrl))) and ctrl < 65000:
        ctrl += 1
    return mixed, browser, ctrl


_YAML_KEY_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$')


def _validate_yaml_key(key: object, *, for_chain: bool = False) -> str:
    if not isinstance(key, str) or not _YAML_KEY_RE.fullmatch(key):
        if for_chain:
            raise ValueError(f'非法代理配置字段名: {key!r}')
        raise SetupError('UNTRUSTED')
    return key


def _sanitize_proxy_dict(raw: dict, *, for_chain: bool = False) -> dict:
    clean: dict = {}
    for k, v in raw.items():
        key = _validate_yaml_key(k, for_chain=for_chain)
        if isinstance(v, dict):
            nested: dict = {}
            for sk, sv in v.items():
                skey = _validate_yaml_key(sk, for_chain=for_chain)
                if isinstance(sv, (dict, list, tuple)):
                    if for_chain:
                        raise ValueError('不支持多层嵌套代理配置')
                    raise SetupError('UNTRUSTED')
                nested[skey] = sv
            clean[key] = nested
        elif isinstance(v, (list, tuple)):
            for item in v:
                if isinstance(item, (dict, list, tuple)):
                    if for_chain:
                        raise ValueError('不支持嵌套列表代理配置')
                    raise SetupError('UNTRUSTED')
            clean[key] = list(v)
        else:
            clean[key] = v
    return clean


def _yaml_scalar(value) -> str:
    if value is None:
        return 'null'
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, (int, float)):
        return str(value)
    return json.dumps(str(value), ensure_ascii=False)


def _render_proxy(entry: dict) -> list[str]:
    lines = [f'  - name: {_yaml_scalar(entry["name"])}']
    for key, val in entry.items():
        if key == 'name' or val is None or val == '':
            continue
        _validate_yaml_key(key)
        if isinstance(val, dict):
            lines.append(f'    {key}:')
            for sk, sv in val.items():
                if sv is None:
                    continue
                _validate_yaml_key(sk)
                lines.append(f'      {sk}: {_yaml_scalar(sv)}')
        elif isinstance(val, (list, tuple)):
            rendered = ', '.join(_yaml_scalar(item) for item in val)
            lines.append(f'    {key}: [{rendered}]')
        else:
            lines.append(f'    {key}: {_yaml_scalar(val)}')
    return lines


def render_mihomo_profile(
    bundle: dict,
    *,
    mixed_port: int = DEFAULT_MIXED_PORT,
    browser_port: int = DEFAULT_BROWSER_PORT,
    chain_proxy: str | dict | None = None,
    enable_tun: bool = False,
    controller_port: int | None = None,
    controller_secret: str | None = None,
) -> str:
    """Render a self-contained Mihomo/Clash profile verified to work with zero external GeoDB."""
    clean = validate_egress_bundle(bundle)
    chain = parse_chain_proxy(chain_proxy)
    avoid = set()
    if chain and chain.get('server') in ('127.0.0.1', '::1'):
        avoid.add(int(chain['port']))
    if controller_port is not None:
        mixed_port, browser_port, controller_port = choose_managed_ports(
            mixed_port, browser_port, controller_port, avoid_ports=avoid
        )
    else:
        mixed_port, browser_port = choose_ports(mixed_port, browser_port, avoid_ports=avoid)

    ordered = sorted(
        clean['egresses'],
        key=lambda e: (0 if e['id'] == clean['default_egress_id'] else 1, e['id']),
    )
    has_ipv6 = any(bool(e.get('ipv6')) for e in ordered)
    bypass = list(clean['relay_bypass_hosts'])

    proxies_yaml: list[str] = []
    if chain is not None:
        proxies_yaml.extend(_render_proxy(chain))

    vps_names: list[str] = []
    for eg in ordered:
        pname = f'AURELIS-{eg["id"]} ({eg["ipv4"]})'
        vps_names.append(pname)
        entry = {'name': pname, **eg['proxy']}
        if chain is not None:
            entry['dialer-proxy'] = CHAIN_PROXY_NAME
        proxies_yaml.extend(_render_proxy(entry))

    fake_ip_filter = [
        '*.lan', '*.local', 'localhost.ptlogin2.qq.com',
        '+.msftconnecttest.com', '+.msftncsi.com',
    ]
    for host in bypass:
        fake_ip_filter.extend([host, f'*.{host}'])

    overseas_members = [FIXED_GROUP]
    if chain is not None:
        overseas_members.append(CHAIN_PROXY_NAME)
    overseas_members.append('DIRECT')

    rules = [
        *(f'DOMAIN-SUFFIX,{h},DIRECT' for h in bypass),
        'DOMAIN,localhost,DIRECT',
        'DOMAIN-SUFFIX,local,DIRECT',
        'IP-CIDR,127.0.0.0/8,DIRECT,no-resolve',
        'IP-CIDR,10.0.0.0/8,DIRECT,no-resolve',
        'IP-CIDR,172.16.0.0/12,DIRECT,no-resolve',
        'IP-CIDR,192.168.0.0/16,DIRECT,no-resolve',
        'IP-CIDR6,::1/128,DIRECT,no-resolve',
        'IP-CIDR6,fc00::/7,DIRECT,no-resolve',
        'IP-CIDR6,fe80::/10,DIRECT,no-resolve',
        *(f'DOMAIN-SUFFIX,{d},{FIXED_GROUP}' for d in FIXED_AI_DOMAINS),
        *(f'DOMAIN-SUFFIX,{d},DIRECT' for d in CN_DIRECT_DOMAINS if d not in bypass),
        # Domestic destinations use the same rules on both listeners. All
        # remaining private-browser traffic stays pinned even in manual mode.
        f'IN-NAME,aurelis-browser-in,{FIXED_GROUP}',
        f'MATCH,{OVERSEAS_GROUP}',
    ]

    controller_lines: list[str] = []
    if controller_port is not None:
        controller_lines.append(f'external-controller: 127.0.0.1:{int(controller_port)}')
        if controller_secret:
            controller_lines.append(f'secret: {_yaml_scalar(controller_secret)}')

    lines = [
        f'# AURELIS Managed Fixed-Egress Profile ({clean["line_id"]} / {clean["profile_version"]})',
        f'mixed-port: {mixed_port}',
        'allow-lan: false',
        'bind-address: 127.0.0.1',
        'mode: rule',
        f'ipv6: {"true" if has_ipv6 else "false"}',
        'log-level: info',
        'unified-delay: true',
        'tcp-concurrent: true',
        *controller_lines,
        'tun:',
        f'  enable: {"true" if enable_tun else "false"}',
        '  stack: system',
        '  auto-route: true',
        '  auto-detect-interface: true',
        '  dns-hijack:',
        '    - "any:53"',
        '    - "tcp://any:53"',
        # Recover missing hostnames from secure traffic arriving through TUN.
        # Use the result for routing while preserving the original destination.
        *([
            'sniffer:',
            '  enable: true',
            '  force-dns-mapping: false',
            '  parse-pure-ip: true',
            '  override-destination: false',
            '  sniff:',
            '    TLS:',
            '      ports: [443]',
            '    QUIC:',
            '      ports: [443]',
        ] if enable_tun else []),
        'dns:',
        '  enable: true',
        f'  ipv6: {"true" if has_ipv6 else "false"}',
        '  enhanced-mode: fake-ip',
        '  fake-ip-range: 198.18.0.1/16',
        '  fake-ip-filter:',
        *(f'    - {_yaml_scalar(f)}' for f in fake_ip_filter),
        '  default-nameserver:',
        '    - 223.5.5.5',
        '    - 119.29.29.29',
        '  proxy-server-nameserver:',
        '    - https://dns.alidns.com/dns-query',
        '    - https://doh.pub/dns-query',
        '  nameserver:',
        '    - https://dns.alidns.com/dns-query',
        '    - https://doh.pub/dns-query',
        'listeners:',
        '  - name: aurelis-browser-in',
        '    type: mixed',
        f'    port: {browser_port}',
        '    listen: 127.0.0.1',
        'proxies:',
        *proxies_yaml,
        'proxy-groups:',
        f'  - name: {_yaml_scalar(FIXED_GROUP)}',
        '    type: select',
        '    proxies:',
        *(f'      - {_yaml_scalar(n)}' for n in vps_names),
        f'  - name: {_yaml_scalar(OVERSEAS_GROUP)}',
        '    type: select',
        '    proxies:',
        *(f'      - {_yaml_scalar(n)}' for n in overseas_members),
        'rules:',
        *(f'  - {_yaml_scalar(r)}' for r in rules),
        '',
    ]
    return '\n'.join(lines)


def export_proxy_uris(bundle: dict) -> list[tuple[str, str]]:
    """Export standard share URIs (for Shadowrocket / mobile import on explicit request)."""
    clean = validate_egress_bundle(bundle)
    uris: list[tuple[str, str]] = []
    for eg in clean['egresses']:
        p = eg['proxy']
        label = quote(f'AURELIS-{eg["id"]} ({eg["ipv4"]})', safe='')
        ptype = p['type']
        server = p['server']
        port = p['port']
        if ptype == 'vless':
            params = ['encryption=none', 'security=reality' if p.get('reality-opts') else 'security=tls']
            if p.get('flow'):
                params.append('flow=' + quote(str(p['flow']), safe=''))
            if p.get('servername'):
                params.append('sni=' + quote(str(p['servername']), safe=''))
            if p.get('client-fingerprint'):
                params.append('fp=' + quote(str(p['client-fingerprint']), safe=''))
            if isinstance(p.get('reality-opts'), dict):
                if p['reality-opts'].get('public-key'):
                    params.append('pbk=' + quote(str(p['reality-opts']['public-key']), safe=''))
                if p['reality-opts'].get('short-id'):
                    params.append('sid=' + quote(str(p['reality-opts']['short-id']), safe=''))
            uris.append((eg['id'], f'vless://{p["uuid"]}@{server}:{port}?{"&".join(params)}#{label}'))
        elif ptype == 'ss':
            cred = base64.urlsafe_b64encode(f'{p["cipher"]}:{p["password"]}'.encode('utf-8')).decode('ascii').rstrip('=')
            uris.append((eg['id'], f'ss://{cred}@{server}:{port}#{label}'))
        elif ptype == 'trojan':
            q = f'?sni={quote(str(p["sni"]), safe="")}' if p.get('sni') else ''
            uris.append((eg['id'], f'trojan://{quote(str(p["password"]), safe="")}@{server}:{port}{q}#{label}'))
        elif ptype == 'hysteria2':
            params = []
            if p.get('sni'):
                params.append('sni=' + quote(str(p['sni']), safe=''))
            if p.get('obfs'):
                params.append('obfs=' + quote(str(p['obfs']), safe=''))
                if p.get('obfs-password'):
                    params.append('obfs-password=' + quote(str(p['obfs-password']), safe=''))
            if p.get('skip-cert-verify'):
                params.append('insecure=1')
            q = ('?' + '&'.join(params)) if params else ''
            uris.append((eg['id'], f'hysteria2://{quote(str(p["password"]), safe="")}@{server}:{port}{q}#{label}'))
    return uris

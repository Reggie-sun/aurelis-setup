"""AURELIS client setup core: unified /v1 gateway + legacy /connect compatibility."""
import base64
from dataclasses import dataclass
import hashlib
import http.client
import json
import os
import re
import socket
import ssl
import sys
import time
try:
    import tomllib
except ModuleNotFoundError:
    import toml_compat
    tomllib = toml_compat.install()
import urllib.request
from pathlib import Path
from urllib.parse import unquote, urlsplit

from configure import configure, ConfigError, recover_pending

HOST = 'aurelisapi.com'
UNIFIED_LINE = 'unified'
UNIFIED_BASE = f'https://{HOST}/v1'
UNIFIED_GENAI_BASE = f'https://{HOST}/v1beta'
UNIFIED_KEY_ENV = 'AURELIS_API_KEY'
UNIFIED_PROVIDER = 'aurelis'

LINE = re.compile('[a-z][a-z0-9-]{0,27}')
CATALOG_ID = re.compile(r'[A-Za-z0-9@][A-Za-z0-9._@/:-]{0,159}')
MODEL = re.compile(r'gpt-[A-Za-z0-9._-]{1,120}')
SAFE_KEY = re.compile(r'[A-Za-z0-9._-]{16,256}')
SERVER_ERROR_CODE = re.compile(r'[a-z][a-z0-9_]{0,63}')


class SetupError(Exception):
    def __init__(self, code, *, http_status=None, server_code=None):
        super().__init__(code)
        self.code = code
        self.http_status = http_status
        self.server_code = server_code


def _extract_server_code(payload):
    if not isinstance(payload, dict):
        return None
    err = payload.get('error')
    candidates = [err.get('code') if isinstance(err, dict) else None, payload.get('code')]
    if isinstance(err, dict) and isinstance(err.get('details'), list):
        for detail in err['details']:
            if isinstance(detail, dict):
                candidates.append(detail.get('reason'))
    for candidate in candidates:
        if isinstance(candidate, str) and SERVER_ERROR_CODE.fullmatch(candidate):
            return candidate
    return None


def classify_gateway_error(status, payload=None):
    """Map HTTP status + optional JSON error body to a fixed SetupError code."""
    server_code = _extract_server_code(payload)
    if status == 409 and server_code == 'session_source_changed':
        return 'SESSION_SOURCE_CHANGED', server_code
    if status == 403 and server_code == 'enterprise_quota_exhausted':
        return 'ENTERPRISE_QUOTA_EXHAUSTED', server_code
    if status == 403 and server_code == 'personal_identity_required':
        return 'PERSONAL_IDENTITY_REQUIRED', server_code
    if status in (401, 403):
        return 'AUTH_DENIED', server_code
    if status in (408, 429):
        return 'SERVICE_BUSY', server_code
    if 300 <= status < 400:
        return 'NETWORK_INTERCEPTED', server_code
    if status >= 500:
        return 'NETWORK', server_code
    return 'UNTRUSTED', server_code


@dataclass(frozen=True)
class UnifiedAccessContext:
    """Platform-neutral authenticated context handed from shared core to adapters."""

    base_url: str
    genai_base_url: str
    key_env: str
    provider: str
    profile_id: str
    protocols: dict[str, tuple[str, ...]]
    rows: tuple[dict, ...]
    capabilities: dict | None = None
    legacy_mode: bool = False
    legacy_line: str | None = None
    legacy_route: str | None = None

    @property
    def all_models(self) -> list[str]:
        return list(dict.fromkeys(model for models in self.protocols.values() for model in models))

    def models_for(self, protocol: str) -> list[str]:
        return list(self.protocols.get(protocol, ()))

    def protocol_lists(self) -> dict[str, list[str]]:
        return {protocol: list(models) for protocol, models in self.protocols.items()}

    def to_dict(self) -> dict:
        return {
            'base_url': self.base_url,
            'genai_base_url': self.genai_base_url,
            'key_env': self.key_env,
            'provider': self.provider,
            'profile_id': self.profile_id,
            'protocols': self.protocol_lists(),
            'rows': list(self.rows),
            'capabilities': self.capabilities,
            'legacy_mode': self.legacy_mode,
            'legacy_line': self.legacy_line,
            'legacy_route': self.legacy_route,
        }


class EmptyModelCatalog(SetupError):
    """The authorized catalog was read successfully, but contains no usable GPT."""

    def __init__(self):
        super().__init__('VERIFY_FAILED')


class DeviceAccessDenied(SetupError):
    """Only a rejected model-directory request, after verifying the public binding."""

    def __init__(self, status):
        super().__init__('AUTH_DENIED', http_status=status)


def complete_listing(catalog, rows):
    """Only a complete successful listing can withdraw existing desktop shortcuts."""
    if (catalog.keys() - {'data', 'object', 'has_more', 'total', 'success', 'first_id', 'last_id'}
            or catalog.get('object', 'list') != 'list' or catalog.get('success', True) is not True
            or catalog.get('has_more', False) is not False
            or type(catalog.get('total', 0)) is not int or catalog.get('total', len(rows)) != len(rows)):
        return False
    return True


def _complete_catalog(catalog, rows):
    return complete_listing(catalog, rows) and all(isinstance(row, dict) and isinstance(row.get('id'), str)
               and re.fullmatch(r'[A-Za-z0-9@][A-Za-z0-9._@/:-]{0,159}', row['id'])
               and row.get('object', 'model') == 'model'
               and isinstance(row.get('owned_by', 'openai'), str)
               and row.get('owned_by', 'openai').strip() for row in rows)


def _proxy():
    """The HTTP proxy this device already uses for HTTPS. It only opens a tunnel to our host."""
    value = urllib.request.getproxies().get('https')
    if not value or urllib.request.proxy_bypass(HOST):
        return None
    try:
        target = urlsplit(value if '://' in value else 'http://' + value)
        if target.scheme == 'http' and target.hostname:
            login = {}
            if target.username is not None:
                user = unquote(target.username) + ':' + unquote(target.password or '')
                login['Proxy-Authorization'] = 'Basic ' + base64.b64encode(user.encode()).decode()
            return target.hostname, target.port or 80, login
    except ValueError:
        pass
    return None


def _bundled_ca_pem() -> str | None:
    """Return bundled standard public root CAs for fresh Windows hosts.

    Fresh Windows 11 installations ship a minimal local ROOT certificate store and
    rely on lazy Microsoft AuthRoot CTL fetches over HTTP, which Python/OpenSSL
    does not trigger. Adding standard Mozilla/AuthRoot public roots on top of the
    OS trust store preserves strict TLS verification without touching Windows
    certificate stores or weakening certificate checks.
    """
    archive = getattr(__loader__, 'archive', None)
    if archive:
        import zipfile
        try:
            with zipfile.ZipFile(archive) as bundle:
                if 'ca-roots.pem' in bundle.namelist():
                    return bundle.read('ca-roots.pem').decode('ascii')
        except (OSError, zipfile.BadZipFile, UnicodeDecodeError):
            return None
        return None
    local = Path(__file__).resolve().parent / 'ca-roots.pem'
    if local.is_file():
        try:
            return local.read_text(encoding='ascii')
        except (OSError, UnicodeDecodeError):
            return None
    return None


def tls_context(*, load_bundled_roots: bool | None = None) -> ssl.SSLContext:
    """Build a strict TLS context combining OS roots with bundled public roots on Windows and macOS."""
    ctx = ssl.create_default_context()
    if sys.platform == 'darwin' and not os.environ.get('SSL_CERT_FILE'):
        mac_ca = Path('/etc/ssl/cert.pem')
        if mac_ca.is_file():
            try:
                ctx.load_verify_locations(cafile=str(mac_ca))
            except (OSError, ssl.SSLError):
                pass
    use_bundled = (
        (os.name == 'nt' or sys.platform == 'darwin') and not os.environ.get('SSL_CERT_FILE')
    ) if load_bundled_roots is None else bool(load_bundled_roots)
    if use_bundled:
        pem = _bundled_ca_pem()
        if pem:
            ctx.load_verify_locations(cadata=pem)
    return ctx


_UNSET = object()


class _PrimaryAddressTimeout(TimeoutError):
    """The first address timed out with only a share of the TCP/TLS budget."""


class _IPv4FirstHTTPSConnection(http.client.HTTPSConnection):
    """Prefer IPv4 when resolving a dual-stack direct origin; fall back to IPv6."""

    def __init__(self, *args, prefer_primary=False, **kwargs):
        super().__init__(*args, **kwargs)
        self._prefer_primary = prefer_primary

    def connect(self):
        if self._tunnel_host:
            super().connect()
            return
        infos = socket.getaddrinfo(self.host, self.port, socket.AF_UNSPEC, socket.SOCK_STREAM)
        ipv4 = [info for info in infos if info[0] == socket.AF_INET]
        other = [info for info in infos if info[0] != socket.AF_INET]
        ordered = ipv4 + other
        if not ordered:
            raise OSError(f'getaddrinfo returned empty list for {self.host}:{self.port}')
        # TCP success alone does not mean this address can finish TLS. Share
        # the first attempt's dial timeout across addresses to reserve time for
        # fallback. The existing retry can give a slow first address its full
        # allowance when no address connected within its share.
        timeout = socket.getdefaulttimeout() if self.timeout is socket._GLOBAL_DEFAULT_TIMEOUT else self.timeout
        deadline = time.monotonic() + timeout if timeout is not None else None
        last_error = TimeoutError('gateway connection timed out')
        primary_address_timed_out = False
        for index, (af, socktype, proto, _, sa) in enumerate(ordered):
            shares = 1 if index == 0 and self._prefer_primary else len(ordered) - index
            if deadline is not None:
                now = time.monotonic()
                if now >= deadline:
                    break
                until = now + (deadline - now) / shares
            raw = None
            secured = None
            tls_started = False
            try:
                raw = socket.socket(af, socktype, proto)
                if deadline is not None:
                    raw.settimeout(until - now)
                if self.source_address:
                    raw.bind(self.source_address)
                raw.connect(sa)
                tls_started = True
                try:
                    raw.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                except OSError:
                    pass
                if deadline is not None:
                    remaining = until - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError('gateway connection timed out')
                    raw.settimeout(remaining)
                # No HTTP bytes have been sent. Never mask a certificate or
                # protocol error by trying another address.
                secured = self._context.wrap_socket(raw, server_hostname=self.host)
            except OSError as error:
                if tls_started and not isinstance(
                    error, (TimeoutError, ConnectionResetError, BrokenPipeError, ssl.SSLEOFError)
                ):
                    raise
                last_error = error
                if index == 0 and shares > 1 and isinstance(error, TimeoutError):
                    primary_address_timed_out = True
                continue
            finally:
                if raw is not None and secured is None:
                    try:
                        raw.close()
                    except OSError:
                        pass
            self.sock = secured
            secured.settimeout(timeout)
            return
        if primary_address_timed_out:
            raise _PrimaryAddressTimeout('gateway preferred address did not connect in its allotted time') from last_error
        raise last_error


def _connect(proxy, *, prefer_primary=False):
    ctx = tls_context()
    if proxy is None:
        return _IPv4FirstHTTPSConnection(HOST, timeout=10, context=ctx, prefer_primary=prefer_primary)
    host, port, login = proxy
    conn = http.client.HTTPSConnection(host, port, timeout=10, context=ctx)
    # TLS starts inside the tunnel, and the certificate must still belong to HOST.
    conn.set_tunnel(HOST, 443, login)
    return conn


def connect_for_post(response_timeout, *, proxy=_UNSET):
    """Keep the short TLS timeout until connected. No HTTP body is replayed."""
    resolved = _proxy() if proxy is _UNSET else proxy
    prefer_primary = False
    for attempt in range(2):
        conn = _connect(resolved, prefer_primary=True) if prefer_primary else _connect(resolved)
        try:
            conn.connect()
            sock = getattr(conn, 'sock', None)
            if sock is not None:
                try:
                    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                except (OSError, AttributeError):
                    pass
                sock.settimeout(response_timeout)
            return conn
        except (TimeoutError, ConnectionResetError) as error:
            conn.close()
            if attempt:
                raise
            prefer_primary = isinstance(error, _PrimaryAddressTimeout)
        except Exception:
            conn.close()
            raise


def get_json(path, key=None):
    # End-to-end TLS only. Never redirect a device credential or accept a catalog-supplied host.
    proxy = _proxy()
    routes = [proxy, proxy]
    prefer_primary = False
    while routes:
        route = routes.pop(0)
        conn = _connect(route, prefer_primary=True) if prefer_primary else _connect(route)
        try:
            headers = {'User-Agent': 'AURELIS-Setup/2.0'}
            if key:
                headers['Authorization'] = 'Bearer ' + key
            conn.request('GET', path, headers=headers)
            res = conn.getresponse()
            if res.status in (401, 403, 409):
                # Never retry auth or conflict errors across endpoints.
                if not key:
                    if res.status in (401, 403):
                        raise SetupError('NETWORK_INTERCEPTED', http_status=res.status)
                    raise SetupError('UNTRUSTED', http_status=res.status)
                payload = None
                try:
                    err_raw = res.read(8192)
                    if isinstance(err_raw, (bytes, bytearray, str)) and err_raw:
                        parsed = json.loads(err_raw)
                        if isinstance(parsed, dict):
                            payload = parsed
                except (OSError, ValueError, TypeError, http.client.HTTPException):
                    payload = None
                code, server_code = classify_gateway_error(res.status, payload)
                raise SetupError(code, http_status=res.status, server_code=server_code)
            if res.status in (502, 503, 504) and routes:
                continue
            if path in ('/v1/models', '/v1beta/models'):
                if res.status in (500, 502, 503, 504):
                    raise SetupError('SERVICE_BUSY', http_status=res.status)
                if res.status == 511:
                    raise SetupError('NETWORK_INTERCEPTED', http_status=res.status)
            if res.status != 200:
                code, _ = classify_gateway_error(res.status)
                raise SetupError(code, http_status=res.status)
            raw = res.read(1024 * 1024 + 1)
            if len(raw) > 1024 * 1024:
                raise SetupError('UNTRUSTED')
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise SetupError('UNTRUSTED')
            return data
        except ssl.SSLCertVerificationError:
            # Someone else answered. Another attempt or route must not hide that.
            raise SetupError('NETWORK_INTERCEPTED') from None
        except (OSError, http.client.HTTPException) as exc:
            if refused := re.match(r'Tunnel connection failed: (\d+)', str(exc)):
                # The proxy works and gave its own answer. Going around it would only hide the reason.
                if refused[1] in ('502', '503', '504') and routes:
                    continue
                raise SetupError('NETWORK_INTERCEPTED') from None
            if route is not None:
                routes = [None]
            elif isinstance(exc, _PrimaryAddressTimeout):
                prefer_primary = True
            if not routes:
                raise SetupError('NETWORK') from None
        except ValueError:
            raise SetupError('UNTRUSTED') from None
        finally:
            conn.close()


ISSUED_DEVICE = re.compile(r'ar-line-([a-z][a-z0-9-]{0,27})-[a-f0-9]{32}')
ISSUED_LINE_HEX = re.compile(r'ar-line-[a-f0-9]{64}')


def is_valid_key(key):
    """Basic local character/length validation only. Never infers billing or route from prefix."""
    return isinstance(key, str) and bool(SAFE_KEY.fullmatch(key))


def is_device_key(key, line=None):
    if isinstance(key, str) and key.startswith('ar-line-'):
        if ISSUED_LINE_HEX.fullmatch(key):
            return bool(line != 'personal')
        match = ISSUED_DEVICE.fullmatch(key)
        return bool(match and match[1] == line and line != 'personal')
    # The two personal formats are reserved, even in legacy line-specific launchers.
    return (isinstance(key, str) and not key.lower().startswith('sk-')
            and not re.fullmatch(r'[A-Za-z0-9]{48}', key)
            and bool(SAFE_KEY.fullmatch(key)))


def variable(line):
    return 'AURELIS_LINE_' + line.upper().replace('-', '_') + '_DEVICE_KEY'


def saved_key(name):
    if os.name != 'nt':
        raise SetupError('CLIENT_MISSING')
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, 'Environment') as h:
            key, kind = winreg.QueryValueEx(h, name)
            if kind == winreg.REG_SZ:
                return key
    except FileNotFoundError:
        pass
    return None


def catalog_route(info, line, platform='windows'):
    match = re.fullmatch(r'https://aurelisapi[.]com/(?:subscription|connect)/([a-z][a-z0-9-]{0,27})/v1',
                         str(info.get('base_url')))
    enabled = isinstance(info.get('setup'), dict) and info['setup'].get(platform) is True
    # An existing Linux profile can be used for a private local trial before
    # publication. This never enables downloads or overrides an explicit stop.
    if platform == 'local' and 'setup' not in info:
        enabled = True
    if (not match or info.get('id') != line or info.get('access') is not True
            or info.get('enabled', True) is not True
            or info.get('device_base_url') != f'https://{HOST}/connect/{match[1]}/v1'
            or not enabled):
        raise SetupError('UNTRUSTED')
    return match[1]


# Optional capabilities which need their own acceptance on every company line.
# Model-bound entries list the accepted models, the others are switched on with true.
MODEL_FEATURES = {'claude-gpt', 'agy-desktop', 'pi-effort'}
SWITCH_FEATURES = {'opencode-desktop', 'usage-receipt'}
# Public catalogs declare features explicitly; no tenant-specific defaults are embedded.
ACCEPTED_FEATURES = {}


def line_features(info, line, route):
    """Read what a company line may offer. Anything the catalog does not declare stays off."""
    if 'features' not in info:
        return dict(ACCEPTED_FEATURES.get((line, route), {}))
    declared = info['features']
    if not isinstance(declared, dict) or declared.keys() - MODEL_FEATURES - SWITCH_FEATURES:
        raise SetupError('UNTRUSTED')
    result = {}
    for name, value in sorted(declared.items()):
        if value is False:
            continue
        if name in MODEL_FEATURES:
            if (not isinstance(value, list) or not value or len(set(map(str, value))) != len(value)
                    or not all(isinstance(model, str) and MODEL.fullmatch(model) for model in value)
                    # The desktop app is started with one fixed model.
                    or name == 'agy-desktop' and len(value) != 1):
                raise SetupError('UNTRUSTED')
            value = tuple(value)
        elif value is not True:
            raise SetupError('UNTRUSTED')
        result[name] = value
    return result


def _device_models(rows, declared):
    """Device /models authenticates access. Metadata can narrow it, never grant it.

    Existing GPT-only lines may have no endpoint metadata. Direct gateways strip
    endpoint types from their authenticated listing, so intersect with the known
    public catalog for their exact route. The shared CLI profile uses both APIs.
    """
    from collections import Counter
    if not isinstance(declared, list) or not any(
            isinstance(item, dict) and 'supported_endpoint_types' in item for item in declared):
        # Historical subscription catalogs describe GPT access by provider.
        # Their optional metadata covers only supplemental Messages features.
        return list(dict.fromkeys(row['id'] for row in rows if isinstance(row, dict)
                     and row.get('owned_by', 'openai') == 'openai'
                     and row.get('id') != 'gpt-image-2'
                     and isinstance(row.get('id'), str) and MODEL.fullmatch(row['id'])))
    counts = Counter(row['id'] for row in rows if isinstance(row, dict) and isinstance(row.get('id'), str))
    capabilities = {}
    for row in declared:
        if not isinstance(row, dict) or not isinstance(row.get('id'), str):
            continue
        model = row['id']
        capabilities[model] = [] if model in capabilities else row.get('supported_endpoint_types')

    def compatible(types):
        return isinstance(types, list) and 'openai' in types and 'openai-response' in types

    ids = []
    for row in rows:
        if not isinstance(row, dict) or row.get('owned_by', 'openai') != 'openai':
            continue
        name = row.get('id')
        if not isinstance(name, str) or not CATALOG_ID.fullmatch(name) or counts[name] != 1:
            continue
        if 'supported_endpoint_types' in row and not compatible(row['supported_endpoint_types']):
            continue
        types = capabilities.get(name)
        if types is not None and not compatible(types):
            continue
        if MODEL.fullmatch(name) or compatible(types):
            ids.append(name)
    return _preferred_order(ids)


def _preferred_order(ids):
    # Keep the authenticated order within a family. Existing selections are
    # preserved by the configuration writer, including non-GPT user choices.
    return sorted(ids, key=lambda name: (name != 'gpt-6.3-astra', not name.startswith('gpt-')))


def _device_messages(rows, declared):
    """Only the intersection of device grants and the exact direct line's
    Anthropic capabilities may be offered to a desktop Messages client."""
    from collections import Counter
    if not isinstance(declared, list):
        return []
    grants = Counter(row['id'] for row in rows)
    metadata = {}
    for item in declared:
        if not isinstance(item, dict) or not isinstance(item.get('id'), str):
            continue
        mid = item['id']
        metadata[mid] = item if mid not in metadata else None

    def supports(row):
        types = row.get('supported_endpoint_types')
        return isinstance(types, list) and 'anthropic' in types

    result = []
    for row in rows:
        mid = row['id']
        info = metadata.get(mid)
        if (grants[mid] != 1 or not info or not supports(info)
                or ('supported_endpoint_types' in row and not supports(row))):
            continue
        # The direct gateway accepts Messages only when the model ID matches
        # the configured provider family. The shared catalog also contains
        # names that are valid only on the unified gateway.
        family = info.get('provider')
        if family == 'codex':
            family = 'gpt'
        if family not in ('claude', 'gpt') or not mid.startswith(family + '-'):
            continue
        owner = 'anthropic' if family == 'claude' else 'openai'
        if row.get('owned_by') != owner:
            continue
        result.append({'id': mid, 'display_name': row.get('display_name') or info.get('name') or mid})
    return result


def _device_responses(rows, declared):
    """Select authenticated model grants with an explicit Responses endpoint.

    Older direct gateways omit protocol metadata. Only the exact route's
    public declaration may supply missing metadata. A conflicting declaration
    or duplicate model ID cannot establish an authorized Responses route.
    """
    from collections import Counter
    grants = Counter(row['id'] for row in rows
                     if isinstance(row, dict) and isinstance(row.get('id'), str))
    metadata = {}
    if isinstance(declared, list):
        for row in declared:
            if isinstance(row, dict) and isinstance(row.get('id'), str):
                model = row['id']
                metadata[model] = row if model not in metadata else None

    def supports(row):
        endpoints = row.get('supported_endpoint_types')
        return isinstance(endpoints, list) and 'openai-response' in endpoints

    ids = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        model = row.get('id')
        if (not isinstance(model, str) or not CATALOG_ID.fullmatch(model)
                or grants[model] != 1 or row.get('owned_by') != 'openai'
                or model == 'gpt-image-2'):
            continue
        source = metadata.get(model)
        if model in metadata and (source is None or
                ('supported_endpoint_types' in source and not supports(source))):
            continue
        if 'supported_endpoint_types' in row:
            if not supports(row):
                continue
        elif source is None or not supports(source):
            continue
        ids.append(model)
    return _preferred_order(ids)


def prepare(line, route, fetch=get_json, credential=saved_key, *, platform='windows',
            on_models=None, on_messages=None, on_responses=None):
    if not LINE.fullmatch(line):
        raise SetupError('UNTRUSTED')
    info = fetch(f'/subscription-catalogs/{line}.json')
    # The public lookup ID and the private device route may differ.
    # Both must match the release-time binding before accessing the saved key.
    if catalog_route(info, line, platform) != route:
        raise SetupError('UNTRUSTED')
    path = f'/connect/{route}/v1'
    base = f'https://{HOST}{path}'
    key = credential(variable(line))
    if not key:
        raise SetupError('AUTH_REQUIRED')
    if not is_device_key(key, line):
        raise SetupError('AUTH_DENIED')
    try:
        catalog = fetch(path + '/models', key)
    except SetupError as exc:
        if exc.code == 'AUTH_DENIED' and exc.http_status in (401, 403):
            raise DeviceAccessDenied(exc.http_status) from None
        raise
    if not isinstance(catalog, dict) or 'error' in catalog or catalog.get('success') is False:
        raise SetupError('VERIFY_FAILED')
    rows = catalog.get('data')
    if not isinstance(rows, list) or len(rows) > 512:
        raise SetupError('UNTRUSTED')
    if (on_models is not None or on_messages is not None or on_responses is not None or 'has_more' in catalog or 'total' in catalog) and not _complete_catalog(catalog, rows):
        # A partial list cannot establish that a previously available protocol
        # has disappeared, even when the visible page still contains GPT models.
        raise SetupError('VERIFY_FAILED')
    declared = info.get('models') if info.get('base_url') == base else None
    ids = _device_models(rows, declared)
    if not ids:
        if _complete_catalog(catalog, rows):
            raise EmptyModelCatalog()
        raise SetupError('VERIFY_FAILED')
    if on_models is not None:
        on_models(rows)
    if on_messages is not None:
        on_messages(_device_messages(rows, declared) if line == route else [])
    if on_responses is not None:
        on_responses(_device_responses(rows, declared))
    return specification(line, base, ids), ids


def fetch_optional_capabilities(key, *, fetch=None, path='/api/funding/capabilities'):
    """Optional read-only capability hook. Silently returns None if undeployed/404 or unavailable.

    Never retries across endpoints and never blocks the main /v1/models setup flow.
    """
    if not is_valid_key(key) or not isinstance(path, str) or not path.startswith('/'):
        return None
    fetch = fetch or get_json
    try:
        data = fetch(path, key)
    except SetupError:
        return None
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def prepare_unified(
    credential,
    *,
    fetch=None,
    probe_v1beta=True,
    require_complete_v1beta=False,
    capability_probe=None,
    on_context=None,
):
    """Authenticate any AURELIS Key against unified /v1/models (+ optional /v1beta/models).

    Never infers funding source, enterprise, or route from key prefix, and never
    retries across endpoints after 401/403/409.
    """
    fetch = fetch or get_json
    key = credential(UNIFIED_KEY_ENV) if callable(credential) else credential
    if not key:
        raise SetupError('AUTH_REQUIRED')
    if not is_valid_key(key):
        raise SetupError('AUTH_DENIED')
    catalog = fetch('/v1/models', key)
    if not isinstance(catalog, dict) or 'error' in catalog or catalog.get('success') is False:
        raise SetupError('VERIFY_FAILED')
    rows = catalog.get('data')
    if not isinstance(rows, list) or len(rows) > 512:
        raise SetupError('UNTRUSTED')
    if not complete_listing(catalog, rows):
        raise SetupError('VERIFY_FAILED')
    if not rows:
        raise EmptyModelCatalog()

    from model_catalog import parse_catalog, parse_v1beta_models
    protocols = parse_catalog(rows, unified=True)
    protocols['responses'] = _preferred_order(protocols['responses'])
    protocols['chat'] = _preferred_order(protocols['chat'])
    protocols['genai'] = _preferred_order(protocols['genai'])

    if probe_v1beta:
        try:
            v1beta_reply = fetch('/v1beta/models', key)
            v1beta_ids = parse_v1beta_models(v1beta_reply)
        except SetupError as exc:
            if require_complete_v1beta:
                raise
            if exc.code == 'AUTH_DENIED' and exc.http_status in (401, 403):
                # Never retry elsewhere; do not advertise GenAI models when /v1beta denied them.
                protocols['genai'] = []
            v1beta_ids = None
        if v1beta_ids is not None:
            merged_genai = list(dict.fromkeys([*protocols['genai'], *v1beta_ids]))
            # When /v1beta/models succeeded cleanly, prefer models confirmed on /v1beta.
            if v1beta_ids:
                protocols['genai'] = _preferred_order([m for m in merged_genai if m in v1beta_ids])
            else:
                protocols['genai'] = []

    ids = list(dict.fromkeys(model for models in protocols.values() for model in models))
    if not ids:
        raise SetupError('VERIFY_FAILED')

    capabilities = None
    if capability_probe is not None:
        try:
            capabilities = capability_probe(key, fetch=fetch)
            if capabilities is not None and not isinstance(capabilities, dict):
                capabilities = None
        except Exception:
            capabilities = None

    ctx = UnifiedAccessContext(
        base_url=UNIFIED_BASE,
        genai_base_url=UNIFIED_GENAI_BASE,
        key_env=UNIFIED_KEY_ENV,
        provider=UNIFIED_PROVIDER,
        profile_id=UNIFIED_LINE,
        protocols={proto: tuple(models) for proto, models in protocols.items()},
        rows=tuple(rows),
        capabilities=capabilities,
        legacy_mode=False,
        legacy_line=None,
        legacy_route=None,
    )
    if on_context is not None:
        on_context(ctx)
    spec = specification(UNIFIED_LINE, UNIFIED_BASE, protocols['responses'] or ids, unified=True)
    return ctx, spec, ids


def legacy_context(line, route, rows, *, personal=False, genai_models=(), capabilities=None):
    """Build a UnifiedAccessContext representing a legacy /connect or personal-only binding."""
    from model_catalog import parse_catalog
    if personal:
        protocols = parse_catalog(rows)
        return UnifiedAccessContext(
            base_url=UNIFIED_BASE,
            genai_base_url=UNIFIED_GENAI_BASE,
            key_env='AURELIS_PERSONAL_API_KEY',
            provider='aurelis-personal',
            profile_id='personal',
            protocols={proto: tuple(models) for proto, models in protocols.items()},
            rows=tuple(rows),
            capabilities=capabilities,
            legacy_mode=True,
            legacy_line='personal',
            legacy_route=None,
        )
    base = f'https://{HOST}/connect/{route}/v1'
    genai_base = f'https://{HOST}/connect/{route}/v1beta'
    ids = list(dict.fromkeys(
        row['id'] for row in rows
        if isinstance(row, dict) and row.get('owned_by', 'openai') == 'openai'
        and isinstance(row.get('id'), str) and MODEL.fullmatch(row['id'])
    ))
    parsed = parse_catalog(rows)
    protocols = {
        'chat': tuple(parsed['chat'] or ids),
        'responses': tuple(parsed['responses'] or ids),
        'messages': tuple(parsed['messages']),
        'genai': tuple(genai_models or parsed['genai']),
    }
    return UnifiedAccessContext(
        base_url=base,
        genai_base_url=genai_base,
        key_env=variable(line),
        provider=f'aurelis-{line}-device',
        profile_id=line,
        protocols=protocols,
        rows=tuple(rows),
        capabilities=capabilities,
        legacy_mode=True,
        legacy_line=line,
        legacy_route=route,
    )


def specification(line, base, ids, *, personal=False, unified=False):
    if unified:
        if line != UNIFIED_LINE or base != UNIFIED_BASE:
            raise SetupError('UNTRUSTED')
        pid = UNIFIED_PROVIDER
        env_key = UNIFIED_KEY_ENV
        display = 'AURELIS'
    elif personal:
        if line != 'personal' or base != UNIFIED_BASE:
            raise SetupError('UNTRUSTED')
        pid = 'aurelis-personal'
        env_key = 'AURELIS_PERSONAL_API_KEY'
        display = f'AURELIS · {line}'
    else:
        pid = f'aurelis-{line}-device'
        env_key = variable(line)
        display = f'AURELIS · {line}'
    return f'''model_provider = "{pid}"
model = "{ids[0]}"

[model_providers.{pid}]
name = "{display}"
base_url = "{base}"
wire_api = "responses"
requires_openai_auth = false
env_key = "{env_key}"
'''


def check(home, spec, models):
    """Read back managed fields only. Does not claim inference or App connectivity."""
    try:
        cfg = tomllib.loads((home / 'config.toml').read_text(encoding='utf-8-sig'))
        wanted = tomllib.loads(spec)
        pid = wanted['model_provider']
        if (cfg.get('model_provider') != pid or cfg.get('model') != wanted['model']
                or any(cfg['model_providers'][pid].get(key) != value
                       for key, value in wanted['model_providers'][pid].items())):
            return False
        path = Path(cfg['model_catalog_json'])
        if (path.parent != home.absolute() or path.is_symlink()
                or not re.fullmatch(re.escape(pid) + r'-[a-f0-9]{16}\.json', path.name)):
            return False
        raw = path.read_bytes()
        if path.name != f'{pid}-{hashlib.sha256(raw).hexdigest()[:16]}.json':
            return False
        rows = json.loads(raw)['models']
        return sorted(m['slug'] for m in rows) == sorted(models)
    except (KeyError, TypeError, ValueError, OSError):
        return False


def apply(home, line, merge, *, demo=False, readonly=False, switch=False, route=None, source=prepare):
    if not readonly:
        try:
            recover_pending(home, line)
        except ConfigError as exc:
            raise SetupError(exc.code) from None
    if demo:
        ids = ['gpt-fixture']
        spec = specification(line, 'https://example.invalid/v1', ids)
    else:
        spec, ids = source(line, route)

    # A rerun should not silently replace the user's still-authorized choice.
    config = home / 'config.toml'
    if not config.is_symlink() and config.is_file():
        try:
            old = tomllib.loads(config.read_text(encoding='utf-8-sig'))
            if old.get('model_provider') == f'aurelis-{line}-device' and old.get('model') in ids:
                new = tomllib.loads(spec)
                spec = spec.replace(f'model = "{new["model"]}"', f'model = "{old["model"]}"', 1)
        except (ValueError, OSError):
            pass  # The transaction rejects ambiguous configurations before writing.

    def verify():
        return check(home, spec, ids)

    if readonly:
        if not verify():
            raise SetupError('VERIFY_FAILED')
        return False
    try:
        return configure(home, line, spec, ids, merge, verify, allow_switch=switch)
    except ConfigError as exc:
        raise SetupError(exc.code) from None

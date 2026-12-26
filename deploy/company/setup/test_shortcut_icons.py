"""Regression tests for official AURELIS brand icons and native Harness shortcut icons."""
from __future__ import annotations

import ctypes
from pathlib import Path
import plistlib
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import fleet as fl
import linux_desktop_entry as lde
import linux_setup as ls
import windows_desktop as wd


HERE = Path(__file__).resolve().parent


class BrandAssetsTests(unittest.TestCase):
    def test_official_brand_ico_and_png_assets_are_navy_gold_not_pink_swirl(self):
        ico_path = HERE / 'assets' / 'aurelis.ico'
        png_path = HERE / 'assets' / 'aurelis.png'
        self.assertTrue(ico_path.is_file())
        self.assertTrue(png_path.is_file())
        self.assertEqual(ico_path.read_bytes()[:4], b'\x00\x00\x01\x00')
        self.assertEqual(png_path.read_bytes()[:8], b'\x89PNG\r\n\x1a\n')
        try:
            from PIL import Image
        except ImportError:
            return
        with Image.open(ico_path) as ico:
            self.assertTrue({(16, 16), (32, 32), (48, 48), (256, 256)} <= set(ico.info.get('sizes', ())))
        with Image.open(png_path) as png:
            rgba = png.convert('RGBA')
        self.assertEqual(rgba.size, (256, 256))
        self.assertEqual(rgba.getchannel('A').getextrema(), (0, 255))
        # Old new-api swirl had lots of hot pink (R>220, G<150, B>160). Official AURELIS mark has navy/blue + gold!
        pixels = list(rgba.getdata())
        pink = sum(1 for r, g, b, a in pixels if a > 200 and r > 220 and g < 150 and b > 160)
        navy_blue = sum(1 for r, g, b, a in pixels if a > 200 and b > 80 and b > r + 25 and g < b)
        gold = sum(1 for r, g, b, a in pixels if a > 200 and r > 150 and g > 110 and b < 130)
        self.assertEqual(pink, 0, 'Unexpected hot-pink pixels from wrong upstream swirl logo')
        self.assertGreater(navy_blue, 500)
        self.assertGreater(gold, 50)


class BrandIconExtractionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_ensure_brand_ico_extracts_from_pyz_and_upgrades_stale_files(self):
        state = self.root / 'Setup' / 'unified'
        app_dir = self.root / 'App'
        app_dir.mkdir(parents=True)
        pyz = app_dir / 'setup.pyz'
        fake_ico = b'\x00\x00\x01\x00' + b'OFFICIAL-AURELIS-ICO'
        with zipfile.ZipFile(pyz, 'w') as zf:
            zf.writestr('assets/aurelis.ico', fake_ico)

        stale_state_ico = state.parent / 'aurelis.ico'
        stale_state_ico.parent.mkdir(parents=True, exist_ok=True)
        stale_state_ico.write_bytes(b'\x00\x00\x01\x00STALE-SWIRL')
        stale_app_ico = app_dir / 'aurelis.ico'
        stale_app_ico.write_bytes(b'\x00\x00\x01\x00STALE-SWIRL')

        resolved = fl.ensure_brand_ico(pyz, state)
        self.assertEqual(resolved, stale_state_ico)
        self.assertEqual(stale_state_ico.read_bytes(), fake_ico)
        self.assertEqual(stale_app_ico.read_bytes(), fake_ico)


class WindowsWriteLinkIconTests(unittest.TestCase):
    def _run_write_link(self, icon=None, icon_index=0):
        recorded = []

        # Build a minimal fake COM vtable for IShellLinkW (21 slots) + IPersistFile (7 slots)
        @ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)
        def fake_release(_ptr):
            return 0

        @ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)
        def fake_qi(_ptr, _iid, out_ptr):
            recorded.append(('QI',))
            ctypes.cast(out_ptr, ctypes.POINTER(ctypes.c_void_p))[0] = _ptr
            return 0

        @ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_wchar_p)
        def fake_set_str(_ptr, val):
            recorded.append(('STR', val))
            return 0

        @ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int)
        def fake_set_icon(_ptr, val, idx):
            recorded.append(('ICON', val, idx))
            return 0

        @ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int)
        def fake_save(_ptr, path, remember):
            recorded.append(('SAVE', path, remember))
            return 0

        if not hasattr(ctypes, 'WINFUNCTYPE'):
            self.skipTest('WINFUNCTYPE unavailable on this platform')

        vtable = (ctypes.c_void_p * 21)()
        vtable[0] = ctypes.cast(fake_qi, ctypes.c_void_p)
        vtable[2] = ctypes.cast(fake_release, ctypes.c_void_p)
        vtable[6] = ctypes.cast(fake_save, ctypes.c_void_p)
        vtable[9] = ctypes.cast(fake_set_str, ctypes.c_void_p)
        vtable[11] = ctypes.cast(fake_set_str, ctypes.c_void_p)
        vtable[17] = ctypes.cast(fake_set_icon, ctypes.c_void_p)
        vtable[20] = ctypes.cast(fake_set_str, ctypes.c_void_p)

        obj = ctypes.c_void_p(ctypes.addressof(vtable))

        class FakeOle32:
            def CoInitialize(self, _):
                return 0

            def CoCreateInstance(self, _clsid, _outer, _ctx, _iid, out_ptr):
                ctypes.cast(out_ptr, ctypes.POINTER(ctypes.c_void_p))[0] = ctypes.addressof(obj)
                return 0

            def CoUninitialize(self):
                return 0

        with patch.object(ctypes, 'OleDLL', return_value=FakeOle32(), create=True), \
                patch.object(ctypes, 'HRESULT', ctypes.c_long, create=True):
            fl.write_link(Path('/tmp/test.lnk'), 'C:/py/pythonw.exe', '-I app.pyz', 'C:/py',
                          icon=icon, icon_index=icon_index)
        return recorded

    @unittest.skipUnless(hasattr(ctypes, 'WINFUNCTYPE'), 'Windows COM ctypes only')
    def test_set_icon_location_called_at_vtable_17_when_provided(self):
        with_icon = self._run_write_link(icon='C:/AURELIS/aurelis.ico', icon_index=0)
        self.assertIn(('ICON', 'C:/AURELIS/aurelis.ico', 0), with_icon)
        without_icon = self._run_write_link(icon=None)
        self.assertFalse(any(row[0] == 'ICON' for row in without_icon))


class DesktopIconResolverTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_resolve_desktop_icon_prefers_real_exe_skips_windowsapps_alias(self):
        state = self.root / 'Setup' / 'unified'
        archive = self.root / 'App' / 'setup.pyz'
        archive.parent.mkdir(parents=True)
        archive.write_bytes(b'not-a-zip')

        real_exe = self.root / 'Programs' / 'NewMax.exe'
        real_exe.parent.mkdir(parents=True)
        real_exe.write_bytes(b'MZ' + b'\x00' * 8192)
        with patch.object(wd, '_desktop_executable', return_value=(real_exe, None)):
            self.assertEqual(wd.resolve_desktop_icon('newmax', archive, state, home=self.root), real_exe)

        # 0-byte WindowsApps AppExecutionAlias must fall back to brand .ico (or MSIX .ico), never the alias itself
        alias = self.root / 'AppData/Local/Microsoft/WindowsApps/chatgpt-desktop.exe'
        alias.parent.mkdir(parents=True)
        alias.write_bytes(b'')
        brand_ico = state.parent / 'aurelis.ico'
        with patch.object(wd, '_desktop_executable', return_value=(alias, None)), \
                patch.object(wd, '_probe_msix_codex_icon', return_value=None):
            resolved = wd.resolve_desktop_icon('codex-desktop', archive, state, home=self.root)
            self.assertEqual(resolved, brand_ico)
            self.assertTrue(resolved.is_file())

    def test_probe_msix_codex_icon_copies_stable_ico(self):
        pf = self.root / 'ProgramFiles'
        src_ico = pf / 'WindowsApps/OpenAI.Codex_26.1215.0_x64__abc/app/resources/icon-chatgpt.ico'
        src_ico.parent.mkdir(parents=True)
        payload = b'\x00\x00\x01\x00MSIX-CODEX-ICO'
        src_ico.write_bytes(payload)
        state = self.root / 'Setup' / 'unified'
        with patch.dict('os.environ', {'ProgramFiles': str(pf)}):
            dst = wd._probe_msix_codex_icon(state)
        self.assertEqual(dst, state / 'icons' / 'codex-desktop.ico')
        self.assertEqual(dst.read_bytes(), payload)


class LinuxAndMacosIconTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_linux_desktop_entry_uses_aurelis_setup_icon(self):
        text = lde.desktop_entry('AURELIS 接入助手', '/usr/share/aurelis-setup/setup.pyz')
        self.assertIn('Icon=aurelis-setup\n', text)
        legacy = lde.desktop_entry('AURELIS 接入', '/x/setup.pyz', icon='applications-development')
        self.assertIn('Icon=applications-development\n', legacy)
        with patch.object(ls.sys, 'platform', 'linux'):
            raw = ls.entry(Path('/opt/setup.pyz'), 'Codex · AURELIS', '--launch codex', True, icon='/tmp/aurelis.png')
            self.assertIn(b'Icon=/tmp/aurelis.png\n', raw)

    def test_macos_client_icns_resolution_and_fallback(self):
        app = self.root / 'Codex.app'
        exe = app / 'Contents/MacOS/Codex'
        exe.parent.mkdir(parents=True)
        exe.write_bytes(b'bin')
        icns = app / 'Contents/Resources/app.icns'
        icns.parent.mkdir(parents=True)
        icns.write_bytes(b'icns')
        (app / 'Contents/Info.plist').write_bytes(plistlib.dumps({'CFBundleIconFile': 'app'}))
        fallback = self.root / 'aurelis.icns'
        self.assertEqual(ls._resolve_macos_client_icns({'executable': str(exe)}, fallback), icns)
        self.assertEqual(ls._resolve_macos_client_icns({'executable': '/usr/bin/true'}, fallback), fallback)


if __name__ == '__main__':
    unittest.main()

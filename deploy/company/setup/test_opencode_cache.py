"""Command-level coverage for OpenCode Desktop HTTP cache isolation."""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import linux_profiles
from linux_setup import LinuxFleet
import windows_desktop
from engine import UNIFIED_LINE
from fleet import key_hash

KEY = "local-test-fixture-only"
MODEL = "gpt-6.3-astra"
DISABLE_HTTP_CACHE = "--disable-http-cache"


class OpenCodeDesktopCacheTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.root = Path(directory).resolve()
        self.exe = self.root / "OpenCode"
        self.exe.write_bytes(b"fixture executable")
        self.exe.chmod(0o700)
        self.fleet = LinuxFleet(self.root, UNIFIED_LINE, None, unified=True)

    def test_linux_managed_desktop_execve(self):
        roster = {"opencode-desktop": {"executable": str(self.exe), "ids": [MODEL]}}
        with patch.object(self.fleet, "_client_snapshot", return_value=(roster, KEY)), \
                patch("linux_setup.os.access", return_value=True), \
                patch("linux_profiles.purge_opencode_http_cache") as purge, \
                patch("linux_setup.os.execve") as execve:
            self.fleet.launch("opencode-desktop")
        purge.assert_called_once_with(self.fleet.root / "opencode-desktop")
        exe, argv, env = execve.call_args.args
        self.assertEqual(exe, str(self.exe))
        self.assertEqual(argv, [str(self.exe), DISABLE_HTTP_CACHE])
        self.assertEqual(env[self.fleet.name], KEY)
        self.assertEqual(env["XDG_CACHE_HOME"], str(self.fleet.root / "opencode-desktop/cache"))
        self.assertNotIn(KEY, argv)

    def test_windows_managed_desktop_popen(self):
        state = self.root / "state"
        state.mkdir()
        manifest = state / "installed.json"
        manifest.write_text(json.dumps({
            "line": UNIFIED_LINE,
            "verified_unified_hash": key_hash(KEY),
            "files": {},
        }), encoding="utf-8")
        profile = state / "profiles/opencode-desktop"
        with patch.object(windows_desktop, "opencode_desktop_executable", return_value=self.exe), \
                patch.object(windows_desktop, "_opencode_launch_ids", return_value=([MODEL], {})), \
                patch.object(linux_profiles, "purge_opencode_http_cache") as purge, \
                patch.object(windows_desktop, "Popen") as popen:
            windows_desktop.open_desktop(self.root, state, "opencode-desktop", read_key=lambda _: KEY)
        purge.assert_called_once_with(profile)
        argv, = popen.call_args.args
        self.assertEqual(argv, [str(self.exe), DISABLE_HTTP_CACHE])
        self.assertEqual(popen.call_args.kwargs["cwd"], profile)
        self.assertEqual(popen.call_args.kwargs["env"]["APPDATA"], str(profile / "AppData/Roaming"))
        self.assertEqual(popen.call_args.kwargs["env"][self.fleet.name], KEY)
        self.assertNotIn(KEY, argv)

    def test_cli_and_legacy_desktop_are_unchanged(self):
        self.assertEqual(linux_profiles.launch(
            self.fleet.root, "opencode", self.fleet.base, [MODEL], self.fleet.name, KEY, unified=True,
        )[1], ["--standalone"])
        self.assertEqual(linux_profiles.launch(
            self.fleet.root, "opencode-desktop", self.fleet.base, [MODEL], self.fleet.name, KEY,
        )[1], [])
        self.assertEqual(linux_profiles.launch(
            self.fleet.root, "pi", self.fleet.base, [MODEL], self.fleet.name, KEY, unified=True,
        )[1], [])

    def test_purge_missing_dir_returns_zero(self):
        self.assertEqual(linux_profiles.purge_opencode_http_cache(self.root / "nonexistent"), 0)

    def test_purge_removes_only_cache_data_files_and_preserves_db_and_configs(self):
        profile = self.root / "oc-profile"
        preserved = [
            profile / "config/opencode/opencode.json",
            profile / "config/opencode/service.json",
            profile / "data/opencode/opencode.db",
            profile / "AppData/Roaming/ai.opencode.desktop/other.txt",
        ]
        for path in preserved:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"keep-me")

        expected_removed = 0
        for rel in (
            "config/ai.opencode.desktop/Cache/Cache_Data",
            "AppData/Roaming/ai.opencode.desktop/Cache/Cache_Data",
            "roaming/ai.opencode.desktop/Cache/Cache_Data",
        ):
            cache_dir = profile / rel
            cache_dir.mkdir(parents=True, exist_ok=True)
            (cache_dir / "data_1").write_bytes(b"cached")
            (cache_dir / "333d7b23ea25e76d_0").write_bytes(b"cached")
            nested = cache_dir / "nested"
            nested.mkdir()
            (nested / "stay").write_bytes(b"stay")
            expected_removed += 2

        self.assertEqual(linux_profiles.purge_opencode_http_cache(profile), expected_removed)
        for path in preserved:
            self.assertEqual(path.read_bytes(), b"keep-me")
        for rel in (
            "config/ai.opencode.desktop/Cache/Cache_Data",
            "AppData/Roaming/ai.opencode.desktop/Cache/Cache_Data",
            "roaming/ai.opencode.desktop/Cache/Cache_Data",
        ):
            cache_dir = profile / rel
            self.assertFalse((cache_dir / "data_1").exists())
            self.assertFalse((cache_dir / "333d7b23ea25e76d_0").exists())
            self.assertTrue((cache_dir / "nested/stay").is_file())

    def test_purge_refuses_symlinks_and_directory_escape(self):
        profile = self.root / "oc-sym"
        outside = self.root / "outside"
        outside.mkdir()
        victim = outside / "victim.txt"
        victim.write_bytes(b"do-not-delete")

        cache_parent = profile / "config/ai.opencode.desktop/Cache"
        cache_parent.mkdir(parents=True)
        cache_link = cache_parent / "Cache_Data"
        try:
            cache_link.symlink_to(outside, target_is_directory=True)
        except OSError:
            self.skipTest("symlinks unavailable in this environment")
        self.assertEqual(linux_profiles.purge_opencode_http_cache(profile), 0)
        self.assertEqual(victim.read_bytes(), b"do-not-delete")

        # Symlink file placed inside a real Cache_Data must also be skipped.
        real_cache = profile / "roaming/ai.opencode.desktop/Cache/Cache_Data"
        real_cache.mkdir(parents=True)
        (real_cache / "real_entry").write_bytes(b"rm-me")
        file_link = real_cache / "escape_link"
        file_link.symlink_to(victim)
        self.assertEqual(linux_profiles.purge_opencode_http_cache(profile), 1)
        self.assertFalse((real_cache / "real_entry").exists())
        self.assertTrue(file_link.is_symlink())
        self.assertEqual(victim.read_bytes(), b"do-not-delete")

    def test_windows_retire_purges_opencode_cache(self):
        profiles = self.root / "profiles"
        oc_json = profiles / "opencode-desktop/config/opencode/opencode.json"
        oc_json.parent.mkdir(parents=True, exist_ok=True)
        oc_json.write_bytes(b"{}")
        cache_file = profiles / "opencode-desktop/AppData/Roaming/ai.opencode.desktop/Cache/Cache_Data/data_1"
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        cache_file.write_bytes(b"stale")
        plans = windows_desktop.retire(profiles, {str(oc_json): {}})
        self.assertTrue(plans)
        self.assertFalse(cache_file.exists())
        self.assertTrue(oc_json.exists())

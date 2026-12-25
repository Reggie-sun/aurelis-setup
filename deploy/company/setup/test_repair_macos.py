"""Unit tests for macOS repair report labels/paths and -B/PYTHONDONTWRITEBYTECODE launchers."""
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import linux_cli
import linux_setup
import macos_support
from repair import write_report

EXPANDED_LABELS = (
    'WorkBuddy',
    'Claude Desktop',
    'Claude Code · GPT',
    'Antigravity App',
    'Continue · GPT 专线',
    'Claude Code',
)


class RepairReportMacosTests(unittest.TestCase):
    def test_macos_enterprise_unified_and_personal_reports(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / 'reports'

            saved, body, summary = write_report(
                root, 'acme-co', 'PARTIAL', macos=True,
                skipped=(*EXPANDED_LABELS, 'Unknown Tool'),
            )
            if os.name == 'posix':
                self.assertIsNotNone(saved)
                self.assertTrue(saved.is_file())
            else:
                self.assertIsNone(saved)
            self.assertIn('| 目标客户端 | macOS · 企业客户端 |', body)
            self.assertNotIn('| 目标客户端 | Linux', body)
            self.assertNotIn('LOCALAPPDATA', body)
            self.assertIn('~/.local/share/aurelis-harness', body)
            self.assertIn('profiles/codex', body)
            for label in EXPANDED_LABELS:
                self.assertIn(label, body)
            self.assertNotIn('Unknown Tool', body)
            self.assertIn('acme-co', summary)

            _, unified_body, _ = write_report(
                root, 'unified', 'PARTIAL', macos=True, unified=True,
                skipped=EXPANDED_LABELS,
            )
            self.assertIn('| 目标客户端 | macOS · 统一接入客户端 |', unified_body)
            self.assertNotIn('Linux', unified_body)
            self.assertNotIn('LOCALAPPDATA', unified_body)
            self.assertIn('~/.local/share/aurelis-harness/unified', unified_body)
            for label in EXPANDED_LABELS:
                self.assertIn(label, unified_body)

            _, personal_body, _ = write_report(
                root, 'personal', 'INSTALL_FAILED', macos=True, personal=True,
                skipped=EXPANDED_LABELS,
            )
            self.assertIn('| 目标客户端 | macOS · 个人客户端 |', personal_body)
            self.assertNotIn('Linux', personal_body)
            self.assertNotIn('LOCALAPPDATA', personal_body)
            for label in EXPANDED_LABELS:
                self.assertIn(label, personal_body)

            _, personal_partial, _ = write_report(
                root, 'personal', 'PARTIAL', macos=True, personal=True,
                skipped=('WorkBuddy', 'Claude Desktop'),
            )
            self.assertIn('| 目标客户端 | macOS · 个人客户端 |', personal_partial)
            self.assertIn('~/.local/share/aurelis-harness-personal/personal', personal_partial)
            self.assertNotIn('LOCALAPPDATA', personal_partial)

            _, mac_over_linux, _ = write_report(
                root, 'acme-co', 'PARTIAL', linux=True, macos=True,
            )
            self.assertIn('| 目标客户端 | macOS · 企业客户端 |', mac_over_linux)

    def test_linux_and_windows_backward_compatibility(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / 'reports'

            _, linux_body, _ = write_report(
                root, 'unified', 'PARTIAL', linux=True, unified=True,
                skipped=EXPANDED_LABELS,
            )
            self.assertIn('| 目标客户端 | Linux · 统一接入客户端 |', linux_body)
            self.assertIn('~/.local/share/aurelis-harness/unified', linux_body)
            self.assertNotIn('LOCALAPPDATA', linux_body)
            for label in EXPANDED_LABELS:
                self.assertIn(label, linux_body)

            _, win_body, _ = write_report(
                root, 'acme-co', 'PARTIAL', linux=False,
                skipped=EXPANDED_LABELS,
            )
            self.assertIn('| 目标客户端 | Windows · 企业客户端 |', win_body)
            self.assertIn('LOCALAPPDATA 下 AURELIS/Setup', win_body)
            self.assertNotIn('~/.local/share', win_body)
            for label in EXPANDED_LABELS:
                self.assertIn(label, win_body)

            _, win_unified, _ = write_report(
                root, 'unified', 'PARTIAL', linux=False, unified=True,
            )
            self.assertIn('| 目标客户端 | Windows · 统一接入客户端 |', win_unified)
            self.assertIn('LOCALAPPDATA 下 AURELIS/Setup/unified', win_unified)

            _, win_personal, _ = write_report(
                root, 'personal', 'PARTIAL', linux=False, personal=True,
            )
            self.assertIn('| 目标客户端 | Windows · 个人客户端 |', win_personal)
            self.assertIn('LOCALAPPDATA 下 AURELIS/PersonalSetup/personal', win_personal)

    def test_linux_cli_report_forwards_platform_flags(self):
        with tempfile.TemporaryDirectory() as directory:
            app = SimpleNamespace(
                state=Path(directory) / 'aurelis-harness' / 'unified',
                line='unified',
                personal=False,
                unified=True,
            )
            with patch.object(sys, 'platform', 'darwin'), \
                    patch.object(linux_cli, 'write_report', return_value=(None, 'body', 'sum')) as mock_report:
                linux_cli.report(app, 'PARTIAL', skipped=('WorkBuddy',))
            self.assertFalse(mock_report.call_args.kwargs['linux'])
            self.assertTrue(mock_report.call_args.kwargs['macos'])

            with patch.object(sys, 'platform', 'linux'), \
                    patch.object(linux_cli, 'write_report', return_value=(None, 'body', 'sum')) as mock_report:
                linux_cli.report(app, 'PARTIAL', skipped=('WorkBuddy',))
            self.assertTrue(mock_report.call_args.kwargs['linux'])
            self.assertFalse(mock_report.call_args.kwargs['macos'])


class MacosLauncherBytecodeTests(unittest.TestCase):
    def test_entry_darwin_sets_dash_b_and_dont_write_bytecode(self):
        archive = Path('/opt/aurelis/setup.pyz')
        with patch.object(sys, 'platform', 'darwin'):
            term_bytes = linux_setup.entry(archive, 'Codex', '--launch codex', terminal=True)
            gui_bytes = linux_setup.entry(archive, 'Codex App', '--launch chatgpt', terminal=False)

        term_text = term_bytes.decode('utf-8')
        gui_text = gui_bytes.decode('utf-8')
        for text in (term_text, gui_text):
            self.assertIn('export PYTHONDONTWRITEBYTECODE=1', text)
            self.assertIn(' -I -B ', text)
            self.assertIn(str(archive), text)

    def test_open_project_client_darwin_passes_dash_b_and_env(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            archive = project / 'setup.pyz'
            archive.write_bytes(b'pyz')
            universal = project / 'universal.pyz'
            universal.write_bytes(b'uni')

            with patch.object(sys, 'platform', 'darwin'), \
                    patch.object(sys, 'argv', [str(universal)]), \
                    patch.object(macos_support, 'open_in_terminal') as mock_term, \
                    patch.object(linux_setup.subprocess, 'Popen') as mock_popen:
                # Unified CLI branch
                linux_setup.open_project_client(archive, 'codex', project, unified=True)
                argv, kwargs = mock_term.call_args.args[0], mock_term.call_args.kwargs
                self.assertEqual(argv[:3], [linux_setup.PYTHON, '-I', '-B'])
                self.assertEqual(argv[3], str(universal.resolve()))
                self.assertIn('--project', argv)
                self.assertEqual(kwargs.get('env'), {'PYTHONDONTWRITEBYTECODE': '1'})

                # Non-unified CLI branch
                mock_term.reset_mock()
                linux_setup.open_project_client(archive, 'codex', project, unified=False)
                argv, kwargs = mock_term.call_args.args[0], mock_term.call_args.kwargs
                self.assertEqual(argv[:3], [linux_setup.PYTHON, '-I', '-B'])
                self.assertEqual(argv[3], str(archive))
                self.assertEqual(argv[4:6], ['--launch', 'codex'])
                self.assertEqual(kwargs.get('env'), {'PYTHONDONTWRITEBYTECODE': '1'})

                # GUI branch
                linux_setup.open_project_client(archive, 'chatgpt', project, unified=False)
                argv, kwargs = mock_popen.call_args.args[0], mock_popen.call_args.kwargs
                self.assertEqual(argv[:3], [linux_setup.PYTHON, '-I', '-B'])
                self.assertEqual(argv[3], str(archive))
                self.assertEqual(argv[4:6], ['--launch', 'chatgpt'])
                self.assertEqual(kwargs['env'].get('PYTHONDONTWRITEBYTECODE'), '1')


if __name__ == '__main__':
    unittest.main()

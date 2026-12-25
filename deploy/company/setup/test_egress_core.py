"""Unit tests for egress_core cross-platform helpers."""
from __future__ import annotations

from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

import egress_core as core


class PidIsManagedMihomoTests(unittest.TestCase):
    def test_darwin_matching_and_non_matching(self):
        runtime_dir = Path('/Users/tester/Library/Application Support/aurelis-egress/demo/runtime')
        matching = subprocess.CompletedProcess(
            args=['/bin/ps', '-p', '4242', '-o', 'command='],
            returncode=0,
            stdout=f'/Users/tester/.local/share/aurelis/mihomo -d {runtime_dir} -f {runtime_dir}/mihomo.yaml\n',
            stderr='',
        )
        other_runtime = subprocess.CompletedProcess(
            args=['/bin/ps', '-p', '4242', '-o', 'command='],
            returncode=0,
            stdout='/usr/local/bin/mihomo -d /other/runtime -f /other/runtime/mihomo.yaml\n',
            stderr='',
        )
        not_mihomo = subprocess.CompletedProcess(
            args=['/bin/ps', '-p', '4242', '-o', 'command='],
            returncode=0,
            stdout=f'/usr/bin/tail -f {runtime_dir}/core.log\n',
            stderr='',
        )
        exited = subprocess.CompletedProcess(
            args=['/bin/ps', '-p', '4242', '-o', 'command='],
            returncode=1,
            stdout='',
            stderr='',
        )

        with patch.object(core.subprocess, 'run', return_value=matching) as run_mock:
            self.assertTrue(core._pid_is_managed_mihomo(4242, runtime_dir, os_name='posix', sys_platform='darwin'))
            run_mock.assert_called_once()
            self.assertEqual(run_mock.call_args.args[0], ['/bin/ps', '-p', '4242', '-o', 'command='])

        with patch.object(core.subprocess, 'run', return_value=other_runtime):
            self.assertFalse(core._pid_is_managed_mihomo(4242, runtime_dir, os_name='posix', sys_platform='darwin'))

        with patch.object(core.subprocess, 'run', return_value=not_mihomo):
            self.assertFalse(core._pid_is_managed_mihomo(4242, runtime_dir, os_name='posix', sys_platform='darwin'))

        with patch.object(core.subprocess, 'run', return_value=exited):
            self.assertFalse(core._pid_is_managed_mihomo(4242, runtime_dir, os_name='posix', sys_platform='darwin'))

        with patch.object(core.subprocess, 'run', side_effect=subprocess.TimeoutExpired(cmd='/bin/ps', timeout=5)):
            self.assertFalse(core._pid_is_managed_mihomo(4242, runtime_dir, os_name='posix', sys_platform='darwin'))

        with patch.object(core.subprocess, 'run', side_effect=OSError('no ps')):
            self.assertFalse(core._pid_is_managed_mihomo(4242, runtime_dir, os_name='posix', sys_platform='darwin'))


if __name__ == '__main__':
    unittest.main()

"""Per-node binding must also repair pre-upgrade isolated profiles on next launch."""
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import egress_clients as ec
import egress_core as core
import egress_interface as ei

PROFILE = '''# AURELIS Managed Fixed-Egress Profile (example / 1)
listeners:
  - name: aurelis-browser-in
proxies:
  - name: "AURELIS-node (8.8.8.8)"
    server: "8.8.8.8"
    port: 1234
    type: "ss"
proxy-groups:
  - name: "example"
'''


class BindingTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.runtime = self.root / 'runtime'
        self.runtime.mkdir()
        self.cfg = self.runtime / 'mihomo.yaml'
        self.write_profile(PROFILE)
        self.probe = self.enterContext(patch.object(ei, 'detect_uplink', return_value='以太网 2'))
        self.enterContext(patch.object(core, 'stop_managed_core'))
        self.enterContext(patch.object(core, 'validate_mihomo_config', return_value=(True, '')))
        self.spawned = []

    def write_profile(self, profile):
        ec._atomic_write_text(self.cfg, profile)
        self.manifest = dict(mode='isolated-browser', profile_sha256=ec._sha256_text(profile))

    def start(self):
        def spawn(args, **kwargs):
            self.spawned.append(Path(args[-1]).read_text(encoding='utf8'))
            return SimpleNamespace(pid=123456)
        return core.start_managed_core(self.root, self.manifest, binary=self.cfg, popen=spawn)

    def test_scoped_node_binding_and_no_secret_copy_left(self):
        self.assertTrue(self.start()['ok'])
        self.assertEqual(self.spawned, [PROFILE.replace('    port:', '    interface-name: "以太网 2"\n    port:')])
        self.assertEqual(self.cfg.read_text(encoding='utf8'), PROFILE)
        self.assertEqual(list(self.runtime.rglob('*.yaml')), [self.cfg])

    def test_preserve_manual_profiles_and_edited_input(self):
        for mode in ('tun', 'system-proxy'):
            self.manifest['mode'] = mode
            self.start()
            self.assertEqual(self.spawned[-1], PROFILE)
        for option in ('dialer-proxy', 'interface-name'):
            self.write_profile(PROFILE.replace('    port:', f'    {option}: "manual"\n    port:'))
            self.start()
            self.assertEqual(self.spawned[-1], self.cfg.read_text(encoding='utf8'))
        self.write_profile(PROFILE)
        ec._atomic_write_text(self.cfg, PROFILE+'# user modification\n')
        self.start()
        self.probe.assert_not_called()

    def test_reuse_and_network_change(self):
        self.enterContext(patch.object(core, '_pid_is_managed_mihomo', return_value=True))
        self.enterContext(patch.object(core, 'query_core_health', return_value={'running':True,'browser_port_open':True}))
        self.assertEqual(self.start()['status'], 'started')
        self.assertEqual(self.start()['status'], 'already_running')
        self.probe.return_value = 'Wi-Fi'
        self.assertEqual(self.start()['status'], 'started')
        self.assertIn('interface-name: "Wi-Fi"', self.spawned[-1])
        self.probe.return_value = None
        self.assertEqual(self.start()['status'], 'started')
        self.assertEqual(self.spawned[-1], PROFILE)

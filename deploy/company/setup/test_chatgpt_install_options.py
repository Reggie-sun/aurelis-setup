import sys
import unittest
from unittest.mock import patch

import linux_chatgpt as client


@unittest.skipUnless(sys.platform == 'linux', 'Linux only')
class InstallOptionsTests(unittest.TestCase):
    def test_clean_container_explains_both_missing_tools(self):
        with patch.object(client.os, 'geteuid', return_value=1000), \
             patch.object(client.platform, 'freedesktop_os_release', return_value={'ID':'ubuntu','VERSION_ID':'24.04'}), \
             patch.object(client.shutil, 'which', side_effect=lambda path: None if path.endswith(('/curl','/pkexec')) else path), \
             patch.object(client, '_architecture', return_value='amd64'):
            self.assertFalse(client.supported())
            self.assertIn('curl', client.install_blocker())
            self.assertIn('pkexec', client.install_blocker())
            with patch.object(client.shutil, 'which', return_value='/usr/bin/tool'):
                self.assertTrue(client.supported())
                self.assertEqual(client.install_blocker(), '')
                with patch.object(client, '_architecture', return_value=None):
                    self.assertIn('架构', client.install_blocker())
                    self.assertFalse(client.supported())

    def test_unsupported_release_and_root_stay_manual(self):
        with patch.object(client.os, 'geteuid', return_value=1000), \
             patch.object(client.platform, 'freedesktop_os_release', return_value={'ID':'ubuntu','VERSION_ID':'22.04'}):
            self.assertIn('系统版本', client.install_blocker())
            self.assertFalse(client.supported())
        with patch.object(client.os, 'geteuid', return_value=0):
            self.assertIn('普通用户', client.install_blocker())
            self.assertFalse(client.supported())

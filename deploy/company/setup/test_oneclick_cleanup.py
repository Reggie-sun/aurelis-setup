"""A managed launcher may remove its own zip during restoration."""
import tempfile
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch
from linux_setup import LinuxFleet
from engine import SetupError


class ManagedCleanupTests(TestCase):
    def test_cleanup_runs_before_archive_retirement_and_preserves_retry_on_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            app = LinuxFleet(home, 'tenant', 'tenant')
            events = []
            with patch.object(app, '_clean_unrecorded', side_effect=lambda: events.append('retire')), \
                    patch('egress_setup.cleanup_egress', side_effect=OSError('busy')) as cleanup:
                with self.assertRaises(SetupError):
                    app.run(cleanup=True)
                cleanup.assert_called_once_with('tenant', home=home)
                self.assertEqual(events, [])
                cleanup.side_effect = lambda *a, **kw: events.append('egress')
                app.run(cleanup=True)
                self.assertEqual(events, ['egress', 'retire'])

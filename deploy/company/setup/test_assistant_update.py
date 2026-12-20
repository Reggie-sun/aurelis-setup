import base64
import hashlib
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import assistant_update as update
import portal_release


class UpdateTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.enterContext(patch.object(update, 'directory', return_value=self.root))
        self.enterContext(patch.object(update, 'authenticate'))

    def note(self, release='2.1.1', system=update.SYSTEM, fail=False):
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, 'w') as z:
            z.writestr('__main__.py', 'raise SystemExit(1)' if fail else 'print("ok")')
            z.writestr('claude-local.zip', release)
        self.data = stream.getvalue()
        body = dict(version=release, platform=system, protocol=1, sha256=hashlib.sha256(self.data).hexdigest(),
                    size=len(self.data))
        return json.dumps(dict(body=base64.b64encode(json.dumps(body).encode()).decode(), signature='')).encode()

    def receive(self, path, output, limit):
        self.assertEqual(path, update.BASE + hashlib.sha256(self.data).hexdigest() + '.pyz')
        self.assertEqual(limit, len(self.data))
        output.write(self.data)

    def apply(self, note):
        return update.apply(note, self.receive, lambda msg: None)

    def test_downgrade_or_replay_skips_download(self):
        self.apply(self.note())
        for release in ('2.0.9', '2.1.1'):
            msg = update.apply(self.note(release), self.fail, lambda msg: None)
            self.assertIn('2.1.1', msg)

    def test_wrong_platform_or_signature(self):
        with self.assertRaises(ValueError):
            self.apply(self.note(system='other'))
        update.authenticate.side_effect = ValueError('invalid')
        with self.assertRaises(ValueError):
            self.apply(self.note())
        self.assertFalse((self.root / 'current.json').exists())

    def test_recover_previous_when_damaged(self):
        self.apply(self.note())
        self.apply(self.note('2.1.2'))
        update.active()[0].write_bytes(b'broken')
        self.assertEqual(update.active()[1]['version'], '2.1.1')

    def test_failure_keeps_working_version(self):
        self.apply(self.note())
        for broken in ('short', 'substituted', 'offline', 'startup'):
            note = self.note('2.1.2', fail=broken == 'startup')
            def bad(path, output, limit):
                if broken == 'offline':
                    raise OSError('offline')
                if broken == 'startup':
                    return self.receive(path, output, limit)
                output.write(b'x' * (limit if broken == 'substituted' else 1))
            with self.assertRaises((ValueError, OSError, subprocess.CalledProcessError)):
                update.apply(note, bad, lambda msg: None)
            self.assertEqual(update.active()[1]['version'], '2.1.1')

    def test_version(self):
        self.assertGreater(update.version('2.0.20'), update.version('2.0.9'))
        for bad in ('-1', '2.0', '2.0.01', '2.0.1/../', None):
            with self.assertRaises(ValueError):
                update.version(bad)

    def test_reject_ambiguous_portal(self):
        name = 'AURELIS-Setup.deb'
        page = ('<strong>' + name + '</strong>: <code>' + 'a'*64 + '</code>').encode()
        self.assertEqual(portal_release._expected_hash(page, name), 'a'*64)
        for invalid in (page+page, b'', page.replace(b'.deb', b'.msi')):
            with self.assertRaises(ValueError):
                portal_release._expected_hash(invalid, name)

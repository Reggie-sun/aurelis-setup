"""Exercise the same stdio adapter shipped to the Windows desktop."""
import importlib.util
import io
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
import tempfile

path = Path(__file__).resolve().parents[1] / 'codex_handoff/adapter.py'
spec = importlib.util.spec_from_file_location('desktop_adapter', path)
adapter = importlib.util.module_from_spec(spec)
spec.loader.exec_module(adapter)
ASTRA = 'gpt-6.3-astra'


class Features(unittest.TestCase):
    def setUp(self):
        self.stdin = io.BytesIO()
        self.app = adapter.Adapter(SimpleNamespace(stdin=self.stdin), [ASTRA, 'other'], 'openai')
        self.app.providers['view'] = 'openai'
        self.app.picks['view'] = 'aurelis/' + ASTRA

    def test_catalog_matches_image_only_for_confirmed_model(self):
        native = dict(model=ASTRA, inputModalities=['text', 'image', 'audio'])
        menu = dict(data=[native, dict(model='other', inputModalities=['text', 'image'])])
        self.app.menu(menu)
        rows = {r['model']:r['inputModalities'] for r in menu['data']}
        self.assertEqual(rows['aurelis/' + ASTRA], ['text', 'image'])
        self.assertEqual(rows['aurelis/other'], ['text'])
        self.assertEqual(native['inputModalities'], ['text', 'image', 'audio'])

    def test_picker_rejects_native_text_only(self):
        menu = dict(data=[dict(model=ASTRA, inputModalities=['text'])])
        self.app.menu(menu)
        self.assertEqual(menu['data'][1]['inputModalities'], ['text'])

    def test_selected_attachment_reaches_verified_fork_once(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        image = Path(tmp.name).resolve() / 'example.png'
        image.write_bytes(b'\x89PNG\r\n\x1a\n')
        inputs = [dict(type='text', text='read'), dict(type='localImage', path=str(image)),
                  dict(type='image', url='data:image/png;base64,iVBORw0KGgoAAAAN')]
        msg = dict(method='turn/start', id=9, params=dict(threadId='view', input=inputs, model='aurelis/'+ASTRA))
        self.app.start(msg)
        self.app.server(dict(id='handoff-1',result=dict(thread=dict(id='view',modelProvider='openai',
            status=dict(type='idle'),turns=[dict(id='last',status='completed')],cwd='/tmp'))))
        self.app.server(dict(id='handoff-2',result=dict(modelProvider='aurelis',model=ASTRA,
            thread=dict(id='branch',modelProvider='aurelis',forkedFromId='view'))))
        wire = [json.loads(s) for s in self.stdin.getvalue().splitlines()]
        self.assertEqual([r['method'] for r in wire], ['thread/read','thread/fork','turn/start'])
        self.assertEqual(wire[-1]['params'], dict(threadId='branch', input=inputs, model=ASTRA))

    def test_unconfirmed_input_and_tool_continuation_stay_blocked(self):
        for item, model, extra in [
            (dict(type='localImage',path='/pic.png'), 'other', {}),
            (dict(type='image',url='https://example.org/private'), ASTRA, {}),
            (dict(type='audio'), ASTRA, {}),
            (dict(type='text',text='ok'), ASTRA, {'parentTurnId':'pending'})]:
            self.app.picks['view'] = 'aurelis/'+model
            with self.assertRaises(adapter.Refused):
                self.app.start(dict(id=2,method='turn/start',params=dict(threadId='view',
                    model='aurelis/'+model, input=[item], **extra)))
        self.assertFalse(self.stdin.getvalue())

    def test_followups_are_bound_to_displayed_provider(self):
        self.app.branch['view'] = 'other-id'
        self.app.providers['other-id'] = 'aurelis'
        self.app.owner['other-id'] = 'view'
        for method in ('thread/compact/start','review/start','turn/steer'):
            self.app.forward(dict(id=8,method=method,params=dict(threadId='view')))
            self.assertEqual(json.loads(self.stdin.getvalue().splitlines()[-1])['params']['threadId'], 'other-id')
            self.app.picks['view'] = ASTRA
            with self.assertRaises(adapter.Refused):
                self.app.forward(dict(id=7,method=method,params=dict(threadId='view')))
            self.app.picks['view'] = 'aurelis/'+ASTRA
        with self.assertRaises(adapter.Refused):
            self.app.forward(dict(id=4,method='thread/rollback',params=dict(threadId='view')))

    def test_pending_switch_cannot_run_background_actions_on_original(self):
        with self.assertRaises(adapter.Refused):
            self.app.forward(dict(id=8,method='review/start',params=dict(threadId='view')))
        self.assertFalse(self.stdin.getvalue())

    def test_cross_provider_rejects_malformed_attachments(self):
        for url in ('https://example.org/image.png', 'data:image/png;base64,ZmFrZQ==',
                    'data:image/jpeg;base64,iVBORw0KGgoAAAAN', 'data:image/png;base64,!!!!'):
            self.assertFalse(adapter.attachment(dict(type='image', url=url)))
        for path in ('../photo.png', '//share/image.png', 'relative.png', '/etc/passwd'):
            self.assertFalse(adapter.attachment(dict(type='localImage', path=path)))
        with tempfile.TemporaryDirectory() as temp:
            image = Path(temp).resolve() / 'image.png'
            image.touch()
            link = image.with_name('redirect.png')
            try:
                link.symlink_to(image)
            except OSError:
                self.skipTest('Symlinks unavailable')
            self.assertFalse(adapter.attachment(dict(type='localImage', path=str(link))))

    def test_no_actions_while_switching_or_after_losing_branch_ownership(self):
        self.app.providers['view'] = 'aurelis'
        self.app.switches[1] = 'view'
        for method in adapter.THREAD_ACTIONS:
            with self.assertRaises(adapter.Refused):
                self.app.forward(dict(id=8,method=method,params=dict(threadId='view')))
        self.app.switches.clear()
        self.app.branch['view'] = 'stale'
        self.app.providers['stale'] = 'aurelis'
        for method in adapter.THREAD_ACTIONS:
            with self.assertRaises(adapter.Refused):
                self.app.forward(dict(id=8,method=method,params=dict(threadId='view')))
        self.assertFalse(self.stdin.getvalue())

"""Exercise the same stdio adapter shipped to the Windows desktop."""
import importlib.util
import io
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
import unittest.mock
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

    def wire(self):
        return [json.loads(line) for line in self.stdin.getvalue().splitlines()]

    def turn(self, id_, text, response):
        return dict(id=id_, status='completed', items=[
            dict(type='userMessage', id='ui-message', content=[
                dict(type='text', text=text),
                dict(type='localImage', path='/private/historical.png'),
            ]),
            dict(type='reasoning', encrypted_content='private-provider-state'),
            dict(type='commandExecution', aggregatedOutput='raw-tool-output'),
            dict(type='agentMessage', id='provider-message', text=response),
        ])

    def read_reply(self, seq, thread, provider, turns):
        self.app.server(dict(id='handoff-' + str(seq), result=dict(thread=dict(
            id=thread, modelProvider=provider, status=dict(type='idle'), turns=turns,
            cwd='/tmp',
        ))))

    def start_reply(self, seq, thread, provider, **overrides):
        result = dict(
            modelProvider=provider, model=ASTRA,
            thread=dict(id=thread, modelProvider=provider, forkedFromId=None,
                        cwd='/tmp', status=dict(type='idle'), turns=[]),
        )
        result['thread'].update(overrides)
        self.app.server(dict(id='handoff-' + str(seq), result=result))

    def start_turn(self, id_, model, inputs):
        self.app.picks['view'] = model
        self.app.start(dict(method='turn/start', id=id_, params=dict(
            threadId='view', input=inputs, model=model,
        )))

    @unittest.mock.patch.dict(adapter.os.environ, HANDOFF_MANAGED='1', HANDOFF_IMAGE_MCP='')
    def test_compaction_scope_follows_relay_thread_without_image_grant(self):
        model = 'deepseek/deepseek-v4.1-flash-1017'
        self.app.models.append(model)
        scope = 'model_auto_compact_token_limit_scope'
        self.app.forward(dict(id=1, method='thread/start', params=dict(
            model='aurelis/' + model, config={'other': True})))
        sent = self.wire()[-1]['params']
        self.assertEqual(sent['config'], {'other': True, scope: 'body_after_prefix'})
        self.assertEqual(sent['model'], model)
        self.assertEqual(sent['modelProvider'], 'aurelis')
        for method in ('thread/resume', 'thread/fork'):
            for provider in ('aurelis', 'openai'):
                self.app.forward(dict(id=2, method=method, params=dict(threadId='direct')))
                read = self.wire()[-1]
                self.assertEqual(read['method'], 'thread/read')
                self.app.server(dict(id=read['id'], result=dict(thread=dict(
                    id='direct', modelProvider=provider, cwd='/tmp', model=model))))
                sent = self.wire()[-1]
                self.assertEqual(sent['method'], method)
                self.assertEqual(sent['params'].get('model'),
                                 model if method == 'thread/resume' and provider == 'aurelis' else None)
                self.assertEqual(sent['params'].get('config'),
                                 {scope: 'body_after_prefix'} if provider == 'aurelis' else None)

    @unittest.mock.patch.dict(adapter.os.environ, HANDOFF_MANAGED='1', HANDOFF_IMAGE_MCP='')
    def test_compaction_preserves_explicit_limits_and_official_threads(self):
        for provider, config in (('openai', {}), ('aurelis', {'model_auto_compact_token_limit': 12000}),
                                 ('aurelis', {'model_auto_compact_token_limit_scope': 'total'})):
            self.app.forward(dict(id=1, method='thread/start', params=dict(
                modelProvider=provider, model=ASTRA, config=dict(config))))
            self.assertEqual(self.wire()[-1]['params']['config'], config)

    def test_resume_and_fork_identify_native_provider_before_registering_images(self):
        for method in ('thread/resume', 'thread/fork'):
            for provider in ('openai', 'aurelis'):
                with self.subTest(method=method, provider=provider), unittest.mock.patch.dict(
                    adapter.os.environ, HANDOFF_MANAGED='1', HANDOFF_IMAGE_MCP='{"command":"fixture"}'):
                    buf = io.BytesIO()
                    with unittest.mock.patch.object(adapter, 'History', return_value=None):
                        app = adapter.Adapter(SimpleNamespace(stdin=buf), [ASTRA], 'openai')
                    app.forward(dict(id=1, method=method, params=dict(threadId='direct')))
                    read = json.loads(buf.getvalue())
                    self.assertEqual(read['method'], 'thread/read')
                    self.assertFalse(read['params']['includeTurns'])
                    app.server(dict(id=read['id'], result=dict(thread=dict(
                        id='direct', modelProvider=provider, cwd='/tmp', model=ASTRA))))
                    sent = [json.loads(line) for line in buf.getvalue().splitlines()]
                    self.assertEqual([item['method'] for item in sent], ['thread/read', method])
                    params = sent[-1]['params']
                    if provider == 'aurelis':
                        self.assertIn('mcp_servers.aurelis_image', params['config'])
                        self.assertEqual(params['config']['model_auto_compact_token_limit_scope'],
                                         'body_after_prefix')
                        self.assertEqual(params['modelProvider'], provider)
                    else:
                        self.assertEqual(params, {'threadId':'direct'})

    def test_catalog_matches_image_only_for_confirmed_model(self):
        native = dict(model=ASTRA, inputModalities=['text', 'image', 'audio'])
        menu = dict(data=[native, dict(model='other', inputModalities=['text', 'image'])])
        self.app.menu(menu)
        rows = {r['model']:r['inputModalities'] for r in menu['data']}
        self.assertEqual(rows['aurelis/' + ASTRA], ['text', 'image'])
        self.assertEqual(rows['aurelis/other'], ['text'])
        self.assertEqual(native['inputModalities'], ['text', 'image', 'audio'])

    def test_translation_limit_is_visible_without_hiding_or_replacing_the_model(self):
        mt = 'tencent/Hunyuan-MT-7B'
        self.app.models = [mt, ASTRA]
        native = dict(model=mt, displayName='Official', description='Official description')
        for base, limited in [('https://aurelisapi.com/v1', True),
                              ('https://aurelisapi.com/connect/other/v1', False)]:
            with self.subTest(base=base), unittest.mock.patch.dict(
                    adapter.os.environ, HANDOFF_MANAGED='1', HANDOFF_BASE=base):
                data = dict(data=[native])
                self.app.menu(data)
                self.assertEqual([r['model'] for r in data['data']], [mt, 'aurelis/'+mt, 'aurelis/'+ASTRA])
                official, translation, chat = data['data']
                self.assertEqual(official['description'], 'Official description')
                self.assertEqual(official['displayName'], 'Official')
                self.assertFalse(translation['hidden'])
                self.assertEqual('非流式' in translation['displayName'], limited)
                self.assertEqual('纯文本翻译' in translation['description'], limited)
                self.assertEqual('Chat Completions' in translation['description'], limited)
                self.assertNotIn('非流式', chat['displayName'])
                self.assertEqual(self.wire(), [])

    def test_metadata_warning_on_first_turn_and_after_provider_switch(self):
        model = 'deepseek/deepseek-v4.1-flash-1017'
        self.app.models.append(model)
        self.app.providers['direct'] = self.app.providers['branch'] = 'aurelis'
        self.app.owner['branch'] = 'view'
        warning = (f'Model metadata for `{model}` not found. Defaulting to fallback metadata; '
                   'this can degrade performance and cause issues.')
        for tid, view in [('direct', 'direct'), ('branch', 'view')]:
            with self.subTest(tid=tid), unittest.mock.patch.object(adapter, 'write') as write:
                self.app.server(dict(method='warning', params=dict(threadId=tid, message=warning)))
                write.assert_called_once()
                sent = write.call_args.args[1]
                self.assertEqual(sent['method'], 'warning')
                self.assertEqual(sent['params']['threadId'], view)
                message = sent['params']['message']
                for part in (model, '默认参数', '性能', '无需重发'):
                    self.assertIn(part, message)
        self.assertEqual(self.wire(), [])

    def test_metadata_notice_leaves_errors_and_unverified_threads_unchanged(self):
        self.app.providers['gateway'] = 'aurelis'
        notice = ('Model metadata for `other` not found. Defaulting to fallback metadata; '
                  'this can degrade performance and cause issues.')
        for method, tid, message in (
            ('warning', 'view', notice), ('warning', 'unknown', notice),
            ('warning', 'gateway', notice.replace('other', 'removed')),
            ('warning', 'gateway', notice + ' Additional diagnostic.'),
            ('warning', 'gateway', 'Model not found'), ('error', 'gateway', notice),
        ):
            with self.subTest(method=method, tid=tid, message=message), unittest.mock.patch.object(
                    adapter, 'write') as write:
                self.app.server(dict(method=method, params=dict(threadId=tid, message=message)))
                self.assertEqual(write.call_args.args[1],
                                 dict(method=method, params=dict(threadId=tid, message=message)))
        self.assertEqual(self.wire(), [])

    def test_picker_rejects_native_text_only(self):
        menu = dict(data=[dict(model=ASTRA, inputModalities=['text'])])
        self.app.menu(menu)
        self.assertEqual(menu['data'][1]['inputModalities'], ['text'])

    def test_selected_attachment_reaches_verified_new_thread_once(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        image = Path(tmp.name).resolve() / 'example.png'
        image.write_bytes(b'\x89PNG\r\n\x1a\n')
        inputs = [dict(type='text', text='read'), dict(type='localImage', path=str(image)),
                  dict(type='image', url='data:image/png;base64,iVBORw0KGgoAAAAN')]
        self.start_turn(9, 'aurelis/' + ASTRA, inputs)
        self.read_reply(1, 'view', 'openai', [self.turn('last', 'question', 'answer')])
        self.start_reply(2, 'branch', 'aurelis')
        self.assertEqual([r['method'] for r in self.wire()],
                         ['thread/read', 'thread/start', 'thread/inject_items'])
        self.assertEqual(self.wire()[-1]['params'], dict(threadId='branch', items=[
            dict(type='message', role='user', content=[dict(type='input_text', text='question')]),
            dict(type='message', role='assistant', content=[dict(type='output_text', text='answer')]),
        ]))
        self.app.server(dict(id='handoff-3', result={}))
        self.assertEqual(self.wire()[-1]['method'], 'turn/start')
        self.assertEqual(self.wire()[-1]['params'], dict(threadId='branch', input=inputs, model=ASTRA))

    def test_switch_back_preserves_completed_text_from_both_sources(self):
        inputs = [dict(type='text', text='continue')]
        self.start_turn(9, 'aurelis/' + ASTRA, inputs)
        self.read_reply(1, 'view', 'openai', [self.turn('official', 'one', 'two')])
        self.start_reply(2, 'relay', 'aurelis')
        self.app.server(dict(id='handoff-3', result={}))
        self.app.active.discard('relay')
        self.start_turn(10, ASTRA, inputs)
        self.assertEqual(self.wire()[-1]['params']['threadId'], 'relay')
        self.read_reply(4, 'relay', 'aurelis', [
            self.turn('relay-turn', 'three', 'four'),
            dict(id='quota', status='failed', error=dict(codexErrorInfo='usageLimitExceeded'),
                 items=[dict(type='userMessage', content=[dict(type='text', text='skip')])]),
        ])
        self.start_reply(5, 'official-again', 'openai')
        self.assertEqual(self.wire()[-1]['method'], 'thread/inject_items')
        self.assertEqual([i['content'][0]['text'] for i in self.wire()[-1]['params']['items']],
                         ['one', 'two', 'three', 'four'])
        self.app.server(dict(id='handoff-6', result={}))
        self.assertEqual(self.wire()[-1]['params']['threadId'], 'official-again')
        self.assertEqual(self.app.branch['view'], 'official-again')

    def test_injection_error_does_not_remap_or_send(self):
        self.app.reject = unittest.mock.Mock(wraps=self.app.reject)
        inputs = [dict(type='text', text='continue')]
        self.start_turn(9, 'aurelis/' + ASTRA, inputs)
        self.read_reply(1, 'view', 'openai', [self.turn('official', 'one', 'two')])
        self.start_reply(2, 'relay', 'aurelis')
        with unittest.mock.patch.object(adapter, 'write'):
            self.app.server(dict(id='handoff-3', error=dict(code=-32601)))
        self.app.reject.assert_called_once()
        self.assertNotIn('view', self.app.branch)
        self.assertNotIn('view', self.app.inherited)
        self.assertEqual([r['method'] for r in self.wire()],
                         ['thread/read', 'thread/start', 'thread/inject_items'])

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

    def test_stream_failure_after_tool_cannot_replay_into_official_subscription(self):
        self.app.providers['view'] = 'aurelis'
        self.start_turn(17, ASTRA, [dict(type='text', text='continue')])
        failed = dict(id='interrupted', status='failed',
                      error=dict(codexErrorInfo='responseStreamDisconnected'),
                      items=[dict(type='userMessage', content=[dict(type='text', text='private')]),
                             dict(type='commandExecution', status='completed')])
        with unittest.mock.patch.object(adapter, 'write') as reply:
            self.read_reply(1, 'view', 'aurelis', [self.turn('a', 'first', 'ok'), failed])
        self.assertEqual([r['method'] for r in self.wire()], ['thread/read'])
        self.assertIn('上一轮结果不确定', str(reply.call_args))
        self.assertFalse(self.app.switches)
        self.assertFalse(self.app.branch)
        self.assertFalse(self.app.inherited)

    def test_removed_gateway_model_does_not_fall_back_to_official(self):
        self.app.models = []
        with self.assertRaises(adapter.Refused):
            self.start_turn(18, 'aurelis/' + ASTRA, [dict(type='text', text='continue')])
        self.assertEqual(self.wire(), [])

import stat
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import coexist
from engine import SetupError, prepare


class ClaudePolicyTests(unittest.TestCase):
    def test_windows_inference_policy_and_update_only(self):
        for keys, allowed in (({'deploymentMode'}, False), ({'inferenceModels'}, False),
                              ({'mcpServers'}, False), ({'releaseChannel', 'egressProxyUrl'}, True),
                              (set(), True)):
            with self.subTest(keys=keys), patch.object(coexist, '_windows_claude_policy_keys', return_value=keys):
                if allowed:
                    coexist.check_claude_policy('nt')
                else:
                    with self.assertRaisesRegex(SetupError, 'CLAUDE_MANAGED'):
                        coexist.check_claude_policy('nt')

    def test_linux_managed_source(self):
        with patch.object(coexist.sys, 'platform', 'linux'), \
                patch.object(coexist, 'CLAUDE_MANAGED_PATH') as path:
            info = path.lstat.return_value
            info.st_mode, info.st_uid, info.st_size = stat.S_IFREG | 0o640, 0, 200
            path.read_bytes.return_value = b'{"disableAutoUpdates":true}'
            coexist.check_claude_policy('posix')
            for doc in (b'[]', b'{', b'{"inferenceProvider":"gateway"}'):
                path.read_bytes.return_value = doc
                with self.assertRaisesRegex(SetupError, 'CLAUDE_MANAGED'):
                    coexist.check_claude_policy('posix')
            path.lstat.side_effect = PermissionError
            with self.assertRaisesRegex(SetupError, 'CLAUDE_MANAGED'):
                coexist.check_claude_policy('posix')
            path.lstat.side_effect = FileNotFoundError
            coexist.check_claude_policy('posix')

    def test_direct_messages_require_complete_grant_and_capability(self):
        base = 'https://aurelisapi.com/connect/demo/v1'
        def row(name, types=None):
            return {'id': name, 'provider': 'claude', 'owned_by': 'anthropic', **({} if types is None else {'supported_endpoint_types': types})}
        chat = dict(row('gpt-example', ['openai','openai-response']), provider='gpt', owned_by='openai')
        allowed = row('claude-aurelis-astra', ['anthropic'])
        dup = row('claude-dup', ['anthropic'])
        wrong = dict(row('kiro-claude-sonnet-4.5', ['anthropic']),provider='gpt',owned_by='openai')
        meta = dict(id='demo', access=True, base_url=base, device_base_url=base,
                    setup={'linux':True}, models=[chat,allowed,wrong,dup,dup,row('claude-absent',['anthropic']),
                    row('claude-denied',['anthropic']),row('claude-twice',['anthropic'])])
        rows = [chat,wrong,row(allowed['id']),row('claude-undeclared'),dup,row('claude-denied',[]),
                row('claude-twice'),row('claude-twice')]
        for partial in (False, True):
            messages = []
            def run():
                return prepare('demo','demo',Mock(side_effect=[meta,dict(data=rows,has_more=partial)]),
                               lambda _: 'ar-line-demo-' + '1'*32,platform='linux',on_messages=messages.extend)
            if partial:
                with self.assertRaises(SetupError):
                    run()
                self.assertEqual(messages, [])
            else:
                self.assertEqual(run()[1], ['gpt-example'])
                self.assertEqual([m['id'] for m in messages], [allowed['id']])

    def test_new_sessions_keep_user_choice(self):
        entries = [{'name': 'claude-aurelis-astra'}]
        doc = coexist.build_claude_desktop_config_doc(Path('helper'), entries, True)
        self.assertIs(doc['alwaysStartWithDefaultModel'], False)
        self.assertIs(doc['modelDiscoveryEnabled'], False)
        self.assertEqual(doc['inferenceModels'], entries)

"""Authenticated device catalogs and generated profiles, without live credentials."""
import json
from pathlib import Path
import tempfile
import tomllib
import unittest
from unittest.mock import Mock, patch

import engine
import fleet
import linux_profiles
import profiles
from build import merge_source

BASE = 'https://aurelisapi.com/connect/tenant/v1'
KEY = 'ar-line-tenant-' + '0' * 32
IDS = ['@cf/openai/gpt-oss-120b', 'qwen/qwen4-max', 'tencent/hy4-flash:free',
       'gpt-6.3-astra', 'gpt-5.6-luna']
META = dict(id='tenant', base_url=BASE, device_base_url=BASE, setup=dict(windows=True, linux=True),
            access=True, egress=True, models=[dict(id=x, supported_endpoint_types=['openai','openai-response']) for x in IDS])
ROWS = [dict(id=x, owned_by='openai') for x in IDS]


def prepare(rows=ROWS, info=META, **kwargs):
    return engine.prepare('tenant','tenant', Mock(side_effect=[info, dict(data=rows,has_more=False)]), lambda _:KEY, **kwargs)


class DeviceModelTests(unittest.TestCase):
    def test_intersection_and_default(self):
        spec, ids = prepare(ROWS[:-1]+[{'id':'other/private'}, {'id':'claude-only','owned_by':'anthropic'}])
        self.assertEqual(set(ids), set(IDS[:-1]))
        self.assertEqual(ids[0], 'gpt-6.3-astra')
        self.assertEqual(tomllib.loads(spec)['model'], ids[0])
        self.assertNotIn(KEY, spec)
        self.assertEqual(prepare(ROWS, {**META, 'models': []})[1], IDS[-2:])

    def test_malformed_and_incompatible(self):
        rows = ROWS + [{'id': IDS[0]}]
        rows[1] = {**rows[1], 'supported_endpoint_types': ['anthropic']}
        info = {**META, 'models': META['models'] + [{'id': IDS[2], 'supported_endpoint_types': ['anthropic']}]}
        self.assertEqual(prepare(rows, info)[1], IDS[-2:])
        with self.assertRaises(engine.SetupError):
            prepare([{'id':'../escaped'}])

    def test_official_and_isolated_outputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            spec, ids = prepare()
            engine.apply(root/'codex','tenant',merge_source(),route='tenant',source=lambda *_:(spec,ids))
            cfg = tomllib.loads((root/'codex/config.toml').read_text())
            slugs = [m['slug'] for m in json.loads(Path(cfg['model_catalog_json']).read_bytes())['models']]
            self.assertCountEqual(slugs, IDS)
            self.assertEqual(slugs[0], 'gpt-6.3-astra')
            var = engine.variable('tenant')
            profiles_out = linux_profiles.plan(root, BASE,ids,var,'tenant',{'pi':'pi','dsh':'dsh'},[])
            for client in ('pi', 'dsh'):
                payload = b''.join(profiles_out[client].values())
                for model in IDS:
                    self.assertIn(model.encode(), payload)
            with patch('profiles._command',return_value=True),patch('profiles._desktop',return_value=False):
                out = profiles.plan(root,BASE,ids,var,'tenant')
            self.assertTrue(out)
            for _, files in out:
                self.assertIn(b'qwen/qwen4-max', b''.join(files.values()))

    def test_device_genai_restricted(self):
        reply = {'models':[dict(name='models/'+x,supportedGenerationMethods=['generateContent']) for x in IDS]}
        self.assertEqual(fleet.genai_ids('tenant',KEY,IDS,fetch=Mock(return_value=reply)), IDS[-2:])
        self.assertEqual(fleet.genai_ids(None,KEY,IDS,fetch=Mock(return_value=reply)), IDS)

    def test_direct_responses_require_explicit_route_bound_metadata(self):
        capture = Mock()
        public = {**META, 'models': META['models'][:-1] + [
            {'id': IDS[0], 'supported_endpoint_types': ['openai-response']}]}
        rows = ROWS[:]
        rows[1] = {**rows[1], 'supported_endpoint_types': ['openai']}
        rows += [{'id': 'unlisted', 'owned_by': 'openai'},
                 {'id': 'claude-not-authorized', 'owned_by': 'anthropic',
                  'supported_endpoint_types': ['openai-response']}]
        prepare(rows, public, on_responses=capture)
        self.assertCountEqual(capture.call_args.args[0], [IDS[2], IDS[3]])
        live = [{**ROWS[3], 'supported_endpoint_types': ['openai-response']}, ROWS[4]]
        prepare(live, {**META, 'models': []}, on_responses=capture)
        self.assertEqual(capture.call_args.args[0], [IDS[3]])

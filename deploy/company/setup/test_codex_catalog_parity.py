"""Offline model metadata for fresh and existing Codex installs."""
import base64
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import tomllib
import unittest

from build import merge_source
import engine


ASTRA = 'gpt-6.3-astra'
UNKNOWN = 'example/unknown-model'


class CodexCatalogParityTests(unittest.TestCase):
    def generate(self, cache=None):
        ids = [ASTRA, UNKNOWN]
        spec = engine.specification('tenant', 'https://aurelisapi.com/connect/tenant/v1', ids)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / 'config.toml'
            if cache is not None:
                (root / 'models_cache.json').write_text(json.dumps({'models': cache}))
            subprocess.run([
                sys.executable, '-I', '-', str(config),
                base64.b64encode(spec.encode()).decode(),
                base64.b64encode(','.join(ids).encode()).decode(),
            ], input=merge_source(), text=True, check=True, capture_output=True)
            catalog = Path(tomllib.loads(config.read_text(encoding='utf-8'))['model_catalog_json'])
            rows = json.loads(catalog.read_text(encoding='utf-8'))['models']
            self.assertEqual([row['slug'] for row in rows], ids)
            return {row['slug']: row for row in rows}

    def test_managed_picker_label_preserves_wire_slug_and_effort(self):
        for cache in (None, [dict(slug=ASTRA, display_name="Astra", base_instructions="test")]):
            row = self.generate(cache)[ASTRA]
            self.assertEqual(row["display_name"], "AURELIS · " + ASTRA)
            self.assertEqual(row["slug"], ASTRA)
            self.assertEqual(row["default_reasoning_level"], "medium")

    def test_clean_install_has_exact_astra_modalities_and_context(self):
        rows = self.generate()
        astra = rows[ASTRA]
        self.assertEqual(astra['input_modalities'], ['text', 'image'])
        self.assertTrue(astra['supports_image_detail_original'])
        self.assertTrue(astra['supports_search_tool'])
        self.assertEqual(astra['web_search_tool_type'], 'text_and_image')
        self.assertEqual(astra['context_window'], 272000)
        self.assertEqual(astra['max_context_window'], 872000)
        self.assertEqual(astra['effective_context_window_percent'], 95)
        for field in ('tool_mode', 'max_output_tokens', 'auto_compact_token_limit'):
            self.assertNotIn(field, astra)
        for field in ('input_modalities', 'supports_image_detail_original', 'web_search_tool_type',
                      'supports_search_tool', 'context_window', 'max_context_window'):
            self.assertNotIn(field, rows[UNKNOWN])

    def test_exact_cache_has_priority_and_audio_is_not_advertised(self):
        cache = [{'slug': ASTRA, 'base_instructions': 'cached instructions',
                  'input_modalities': ['text', 'image', 'audio'],
                  'supports_image_detail_original': False, 'web_search_tool_type': 'text',
                  'context_window': 128000, 'max_context_window': 256000,
                  'effective_context_window_percent': 90, 'tool_mode': 'direct'},
                 {'slug': 'example/other', 'base_instructions': 'other instructions',
                  'input_modalities': ['text', 'image']}]
        rows = self.generate(cache)
        a = rows[ASTRA]
        self.assertEqual(a['input_modalities'], ['text', 'image'])
        for field in ('base_instructions', 'supports_image_detail_original', 'web_search_tool_type',
                      'context_window', 'max_context_window', 'effective_context_window_percent',
                      'tool_mode'):
            self.assertEqual(a[field], cache[0][field])
        self.assertNotIn('input_modalities', rows[UNKNOWN])

    def test_cached_text_only_is_preserved(self):
        a = self.generate([{'slug': ASTRA, 'base_instructions': 'cached',
                            'input_modalities': ['text']}])[ASTRA]
        self.assertEqual(a['input_modalities'], ['text'])


if __name__ == '__main__':
    unittest.main()

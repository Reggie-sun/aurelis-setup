import unittest
from unittest.mock import Mock, call

import codex_handoff_catalog as catalog
import engine


UNIFIED_KEY = 'test-codex-catalog-key'
LINE = 'test-line'
ROUTE = 'test-route'
BASE = f'https://aurelisapi.com/connect/{ROUTE}/v1'
DEVICE_KEY = f'ar-line-{LINE}-' + '0' * 32


def listing(*rows):
    return {'object': 'list', 'data': list(rows)}


def model(name, *endpoints):
    return {'id': name, 'owned_by': 'openai',
            'supported_endpoint_types': list(endpoints)}


class CodexDesktopCatalogTests(unittest.TestCase):
    def test_image_grant_is_bound_to_the_same_complete_responses_listing(self):
        chat = model('gpt-6.3-astra', 'openai-response')
        image = model('gpt-image-2', 'image-generation')
        for reply, expected in (
            (listing(chat, image), (['gpt-6.3-astra'], True)),
            (listing(chat, dict(image, object='invalid-type')), (['gpt-6.3-astra'], False)),
            (listing(chat), (['gpt-6.3-astra'], False)),
            (listing(chat, image, image), (['gpt-6.3-astra'], False)),
            (listing(chat, model('gpt-image-2', 'openai')), (['gpt-6.3-astra'], False)),
            (dict(listing(chat, image), has_more=True), ([], False)),
            (listing(image), ([], False)),
        ):
            fetch = Mock(return_value=reply)
            with self.subTest(reply=reply):
                self.assertEqual(catalog.refresh_capabilities(
                    engine.UNIFIED_BASE, engine.UNIFIED_KEY_ENV, UNIFIED_KEY,
                    platform='linux', fetch=fetch), expected)
                fetch.assert_called_once_with('/v1/models', UNIFIED_KEY)

    def test_device_image_requires_grant_and_matching_metadata(self):
        image = model('gpt-image-2', 'image-generation')
        public = dict(id=LINE, base_url=BASE, device_base_url=BASE, access=True,
                      setup={'linux': True}, models=[image])
        for grant, ok in (([], False), ([{'id': 'gpt-image-2'}], True),
                          ([model('gpt-image-2', 'openai')], False)):
            fetch = Mock(side_effect=[public, listing(model('astra', 'openai-response'), *grant)])
            self.assertEqual(catalog.refresh_capabilities(
                BASE, engine.variable(LINE), DEVICE_KEY, platform='linux', fetch=fetch),
                (['astra'], ok))

    def test_unified_replaces_old_roster_and_only_selects_responses(self):
        fetch = Mock(side_effect=[
            listing(model('gpt-6.3-astra', 'openai-response')),
            listing(model('fresh/model', 'openai-response'),
                    model('chat-only', 'openai'),
                    model('duplicate', 'openai-response'),
                    model('duplicate', 'openai')),
        ])
        self.assertEqual(catalog.refresh(engine.UNIFIED_BASE, engine.UNIFIED_KEY_ENV,
                                         UNIFIED_KEY, platform='windows', fetch=fetch), ['gpt-6.3-astra'])
        self.assertEqual(catalog.refresh(engine.UNIFIED_BASE, engine.UNIFIED_KEY_ENV,
                                         UNIFIED_KEY, platform='linux', fetch=fetch), ['fresh/model'])
        self.assertEqual(fetch.call_args_list, [call('/v1/models', UNIFIED_KEY)] * 2)

    def test_only_bound_route_receives_device_key(self):
        public = {'id': LINE, 'base_url': BASE, 'device_base_url': BASE,
                  'access': True, 'setup': {'linux': True},
                  'models': [model('gpt-both', 'openai-response'),
                             model('gpt-public-only', 'openai-response'),
                             model('gpt-chat', 'openai')]}
        grants = listing({'id': 'gpt-both', 'owned_by': 'openai'},
                         model('gpt-new', 'openai-response'),
                         model('gpt-chat', 'openai-response'))
        fetch = Mock(side_effect=[public, grants])
        self.assertEqual(catalog.refresh(BASE, engine.variable(LINE),
                                         DEVICE_KEY, platform='linux', fetch=fetch), ['gpt-both', 'gpt-new'])
        self.assertEqual(fetch.call_args_list, [call(f'/subscription-catalogs/{LINE}.json'),
                                                call(f'/connect/{ROUTE}/v1/models', DEVICE_KEY)])
        fetch = Mock(return_value=dict(public, device_base_url=BASE.replace(ROUTE, 'different-route')))
        self.assertEqual(catalog.refresh(BASE, engine.variable(LINE),
                                         DEVICE_KEY, platform='linux', fetch=fetch), [])
        fetch.assert_called_once_with(f'/subscription-catalogs/{LINE}.json')

    def test_mismatched_host_key_scope_never_sends_request(self):
        fetch = Mock()
        for base, variable, key in (
            (None, engine.UNIFIED_KEY_ENV, UNIFIED_KEY),
            (BASE, {}, DEVICE_KEY),
            ('https://other.test/v1', engine.UNIFIED_KEY_ENV, UNIFIED_KEY),
            (engine.UNIFIED_BASE + '?altered=1', engine.UNIFIED_KEY_ENV, UNIFIED_KEY),
            (BASE, engine.UNIFIED_KEY_ENV, UNIFIED_KEY),
            (BASE, engine.variable('wrong-line'), DEVICE_KEY),
            (engine.UNIFIED_BASE, engine.UNIFIED_KEY_ENV, 'wrong key'),
        ):
            self.assertEqual(catalog.refresh(base, variable, key, platform='linux', fetch=fetch), [])
        fetch.assert_not_called()

    def test_offline_empty_denied_and_partial_cannot_supply_old_models(self):
        for result in (
            TimeoutError(),
            OSError('offline'),
            ValueError('invalid proxy'),
            engine.SetupError('NETWORK'),
            engine.SetupError('AUTH_DENIED', http_status=403),
            listing(),
            listing(model('chat-only', 'openai')),
            dict(listing(model('partial', 'openai-response')), has_more=True),
            dict(listing(model('partial', 'openai-response')), success=False),
        ):
            with self.subTest(result=result):
                fetch = (Mock(side_effect=result) if isinstance(result, Exception)
                         else Mock(return_value=result))
                self.assertEqual(catalog.refresh(engine.UNIFIED_BASE, engine.UNIFIED_KEY_ENV,
                                                 UNIFIED_KEY, platform='linux', fetch=fetch), [])
                fetch.assert_called_once_with('/v1/models', UNIFIED_KEY)


if __name__ == '__main__':
    unittest.main()

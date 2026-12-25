"""Tests for BCP-47 locale validation and egress timezone/locale resolution."""
from __future__ import annotations

import unittest

import clock_sync


class ClockSyncLocaleTests(unittest.TestCase):
    def test_validate_bcp47_locale_accepts_and_normalizes_valid_tags(self):
        cases = {
            'en-US': 'en-US',
            'en-us': 'en-US',
            'ja-JP': 'ja-JP',
            'ja-jp': 'ja-JP',
            'en-GB': 'en-GB',
            'en-SG': 'en-SG',
            'ko-KR': 'ko-KR',
            'de-DE': 'de-DE',
            'fr-FR': 'fr-FR',
            'nl-NL': 'nl-NL',
            'en-AU': 'en-AU',
            'zh-TW': 'zh-TW',
            'zh-HK': 'zh-HK',
            'en': 'en',
            'EN': 'en',
            'zh-hant-tw': 'zh-Hant-TW',
            'zh-Hans-CN': 'zh-Hans-CN',
            'es-419': 'es-419',
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(clock_sync.validate_bcp47_locale(raw), expected)

    def test_validate_bcp47_locale_rejects_invalid_and_injection_values(self):
        bad_values = [
            None,
            '',
            '   ',
            123,
            True,
            'en US',
            'en-US ',
            ' en-US',
            'en-US\n',
            'en-US\t',
            'en_US',
            'en-US; rm -rf /',
            'en-US&calc',
            '../etc/passwd',
            'e',
            '123',
            'en-USA',
            'en--US',
            '-en-US',
            'en-US-',
            'en-US-x-extra',
            'a' * 25,
        ]
        for raw in bad_values:
            with self.subTest(raw=raw):
                self.assertIsNone(clock_sync.validate_bcp47_locale(raw))

    def test_resolve_egress_locale_explicit_and_timezone_mappings(self):
        self.assertEqual(
            clock_sync.resolve_egress_locale({'locale': 'fr-fr', 'timezone': 'Asia/Tokyo'}),
            'fr-FR',
        )
        # Invalid explicit locale safely falls back to timezone mapping.
        self.assertEqual(
            clock_sync.resolve_egress_locale({'locale': 'en-US;id', 'timezone': 'Asia/Tokyo'}),
            'ja-JP',
        )
        tz_cases = {
            'America/Los_Angeles': 'en-US',
            'America/New_York': 'en-US',
            'America/Chicago': 'en-US',
            'America/Denver': 'en-US',
            'America/Toronto': 'en-US',
            'Asia/Tokyo': 'ja-JP',
            'Asia/Seoul': 'ko-KR',
            'Asia/Singapore': 'en-SG',
            'Asia/Hong_Kong': 'zh-HK',
            'Asia/Taipei': 'zh-TW',
            'Europe/London': 'en-GB',
            'Europe/Berlin': 'de-DE',
            'Europe/Paris': 'fr-FR',
            'Europe/Amsterdam': 'nl-NL',
            'Australia/Sydney': 'en-AU',
        }
        for tz_name, expected in tz_cases.items():
            with self.subTest(tz=tz_name):
                self.assertEqual(clock_sync.resolve_egress_locale({'timezone': tz_name}), expected)

        # Region hint fallback
        self.assertEqual(clock_sync.resolve_egress_locale({'region': '东京专线'}), 'ja-JP')
        self.assertEqual(clock_sync.resolve_egress_locale({'name': 'us-losangeles-01'}), 'en-US')

        # Unmapped or empty inputs return None
        self.assertIsNone(clock_sync.resolve_egress_locale({'timezone': 'Etc/UTC'}))
        self.assertIsNone(clock_sync.resolve_egress_locale({}))
        self.assertIsNone(clock_sync.resolve_egress_locale(None))


if __name__ == '__main__':
    unittest.main()

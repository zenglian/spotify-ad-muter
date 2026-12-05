# -*- coding: utf-8 -*-
"""离线自测：标题解析 + 静音状态机（不依赖真实 Spotify）。"""
import unittest

import spotify_ad_muter as m


class FakeAudio:
    def __init__(self, has_session=True):
        self.muted = False
        self.calls = []
        self.has_session = has_session

    def mute(self):
        if self.has_session and not self.muted:
            self.muted = True
            self.calls.append("mute")
            return True
        return False

    def unmute(self):
        if self.has_session:
            self.muted = False
            self.calls.append("unmute")
            return True
        return False

    def volume_percent(self):
        return 55


class TitleTests(unittest.TestCase):
    def setUp(self):
        self.cfg = dict(m.DEFAULT_CONFIG)

    def cases(self, pairs):
        for title, expected in pairs:
            with self.subTest(title=title):
                got, _ = m.TitleDetector.parse_title(title, self.cfg)
                self.assertEqual(got, expected)

    def test_songs(self):
        self.cases([
            ("Blinding Lights - The Weeknd", m.MUSIC),
            ("Blinding Lights • The Weeknd", m.MUSIC),
            ("Blinding Lights – The Weeknd - Spotify", m.MUSIC),
            ("Madonna - Material Girl • Spotify", m.MUSIC),
        ])

    def test_ads(self):
        self.cases([
            ("Advertisement", m.AD),
            ("Spotify Ad", m.AD),
            ("Advertisement • Geico", m.AD),
            ("GEICO - 广告", m.AD),
            ("Some Random Brand", m.AD),
        ])

    def test_neutral(self):
        self.cases([
            ("Spotify", m.UNKNOWN),
            ("Spotify Free", m.UNKNOWN),
            ("-", m.UNKNOWN),
            ("", m.UNKNOWN),
        ])

    def test_single_phrase_toggle(self):
        self.cfg["single_phrase_as_ad"] = False
        got, _ = m.TitleDetector.parse_title("Some Random Brand", self.cfg)
        self.assertEqual(got, m.UNKNOWN)


class StateMachineTests(unittest.TestCase):
    def make_app(self, has_session=True):
        app = m.App(dict(m.DEFAULT_CONFIG))
        app.audio = FakeAudio(has_session)
        app._refresh_ui = lambda: None
        return app

    def test_mute_and_restore(self):
        app = self.make_app()
        app._apply(m.AD)
        self.assertTrue(app.audio.muted)
        app._apply(m.MUSIC)
        self.assertFalse(app.audio.muted)
        self.assertEqual(app.audio.calls, ["mute", "unmute"])

    def test_no_duplicate_mute(self):
        app = self.make_app()
        app._apply(m.AD)
        app._apply(m.AD)
        self.assertEqual(app.audio.calls, ["mute"])

    def test_unknown_keeps_state(self):
        app = self.make_app()
        app._apply(m.AD)
        app._apply(m.UNKNOWN)
        self.assertTrue(app.audio.muted)

    def test_no_session(self):
        app = self.make_app(has_session=False)
        app._apply(m.AD)
        self.assertFalse(app.muted)


class MiscTests(unittest.TestCase):
    def test_pkce_challenge(self):
        api = m.ApiDetector(dict(m.DEFAULT_CONFIG))
        verifier = api._b64url(b"x" * 48)
        challenge = api._b64url(__import__("hashlib").sha256(verifier.encode()).digest())
        self.assertEqual(len(challenge), 43)
        self.assertNotEqual(verifier, challenge)

    def test_icon(self):
        for kind in ("on", "muted", "off"):
            self.assertEqual(m.make_icon(kind).size, (64, 64))


if __name__ == "__main__":
    unittest.main(verbosity=2)

"""Translations: messages stay English for the diagnostic log and show in
the chosen language in the window; every language has every text, with
the same placeholders."""

import json
import os
import sys
import unittest
from unittest import mock

TESTS = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(TESTS)
sys.path.insert(0, os.path.join(ROOT, "src"))
sys.path.insert(0, os.path.join(ROOT, "tools"))

import i18n  # noqa: E402


class FakeCatalog:
    def __init__(self, entries):
        self.entries = {i18n.key(k): v for k, v in entries.items()}

    def __enter__(self):
        self._saved = (i18n._current, i18n._catalog)
        i18n._current, i18n._catalog = "xx", self.entries
        return self

    def __exit__(self, *exc):
        i18n._current, i18n._catalog = self._saved


class MessageTests(unittest.TestCase):
    def test_a_message_is_english_and_shows_translated(self):
        with FakeCatalog({"Keeping: {fish}": "Guardando: {fish}"}):
            msg = i18n.T("Keeping: {fish}", fish="Salmon")
            self.assertEqual(msg, "Keeping: Salmon")
            self.assertEqual(i18n.local(msg), "Guardando: Salmon")

    def test_values_that_are_messages_are_translated_too(self):
        with FakeCatalog({"Drop failed: {why}": "Falhou: {why}", "no dialog": "sem diálogo"}):
            msg = i18n.T("Drop failed: {why}", why=i18n.T("no dialog"))
            self.assertEqual(msg, "Drop failed: no dialog")
            self.assertEqual(i18n.local(msg), "Falhou: sem diálogo")

    def test_the_window_tag_survives(self):
        with FakeCatalog({"Bot stopped": "Bot parado"}):
            msg = i18n.prefixed("[W2] ", i18n.T("Bot stopped"))
            self.assertEqual(msg, "[W2] Bot stopped")
            self.assertEqual(i18n.local(msg), "[W2] Bot parado")
            self.assertEqual(i18n.local(i18n.untagged(msg)), "Bot parado")
            self.assertEqual(i18n.untagged("[W1] plain"), "plain")

    def test_formats_and_braces(self):
        msg = i18n.T("waited {s:.1f}s, {{literal}}", s=1.234)
        self.assertEqual(msg, "waited 1.2s, {literal}")

    def test_a_broken_translation_falls_back_without_raising(self):
        with FakeCatalog({"Page {n}": "Página {n} {oops"}):
            self.assertEqual(i18n.tr("Page {n}", n=2), "Página {n} {oops")
        with FakeCatalog({"Page {n}": "Página {m}"}):
            self.assertEqual(i18n.tr("Page {n}", n=2), "Página {m}")

    def test_messages_survive_pickling(self):
        import pickle
        msg = pickle.loads(pickle.dumps(i18n.T("Keeping: {fish}", fish="Carp")))
        self.assertEqual((msg, msg.template), ("Keeping: Carp", "Keeping: {fish}"))

    def test_the_diagnostic_log_gets_english(self):
        with FakeCatalog({"Bot stopped": "Bot parado"}):
            self.assertEqual(f"{i18n.T('Bot stopped')}", "Bot stopped")
            self.assertEqual(str(i18n.T("Bot stopped")), "Bot stopped")


class LanguageChoiceTests(unittest.TestCase):
    def test_the_system_language_is_found(self):
        with mock.patch.dict(os.environ, {"LC_ALL": "", "LC_MESSAGES": "", "LANG": "pt_BR.UTF-8",
                                          "LANGUAGE": ""}):
            self.assertEqual(i18n.system_language(), "pt")
        with mock.patch.dict(os.environ, {"LC_ALL": "tr_TR", "LANG": "en_US"}):
            self.assertEqual(i18n.system_language(), "tr")

    def test_an_unknown_language_is_english(self):
        with mock.patch.dict(os.environ, {"FISHBOT_LANGUAGE": ""}):
            saved = (i18n._current, i18n._catalog)
            try:
                self.assertEqual(i18n.set_language("xx"), "en")
                self.assertEqual(i18n.tr("Start"), "Start")
            finally:
                i18n._current, i18n._catalog = saved

    def test_every_language_loads(self):
        for code in i18n.LANGUAGES:
            if code != i18n.SOURCE:
                self.assertTrue(i18n.load_catalog(code), f"{code}.json missing or empty")


class CatalogTests(unittest.TestCase):
    """tools/i18n_catalog.py check: every marked text in every language."""

    @classmethod
    def setUpClass(cls):
        import importlib.util
        spec = importlib.util.spec_from_file_location("i18n_catalog_tool", os.path.join(ROOT, "tools", "i18n_catalog.py"))
        cls.tool = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.tool)
        cls.texts = cls.tool.extract()

    def test_texts_are_found(self):
        self.assertGreater(len(self.texts), 500)
        self.assertIn("Stopped by user", self.texts)

    def test_every_language_is_complete(self):
        report = []
        for code in i18n.LANGUAGES:
            if code == i18n.SOURCE:
                continue
            missing, broken = self.tool.problems(code, self.texts)
            if missing or broken:
                report.append(f"{code}: {len(missing)} missing (first: {missing[:2]}), {len(broken)} broken "
                              f"(first: {broken[:1]})")
        self.assertEqual(report, [], "run: .venv/bin/python tools/i18n_catalog.py check")

    def test_catalog_files_are_valid_json_with_known_keys(self):
        keys = {i18n.key(t) for t in self.texts}
        for code in i18n.LANGUAGES:
            if code == i18n.SOURCE:
                continue
            with open(os.path.join(ROOT, "src", "locales", f"{code}.json"), encoding="utf-8") as f:
                data = json.load(f)
            stale = [k for k in data if k not in keys]
            self.assertLess(len(stale), 50, f"{code}: {len(stale)} stale entries: run tools/i18n_catalog.py prune")


if __name__ == "__main__":
    unittest.main()

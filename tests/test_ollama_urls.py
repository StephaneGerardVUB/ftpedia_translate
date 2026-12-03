"""Tests for the Ollama URL masking/re-injection layer (no network)."""

from __future__ import annotations

import re
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import split_ftpedia as s


class ProtectTests(unittest.TestCase):
    def test_mask_and_reinject(self) -> None:
        text = (
            "Un [lien](https://example.org/a) et "
            "[deux](https://example.org/a).\n\n"
            "[doc](https://example.org/Foo_(bar).pdf) "
            '[titre](https://example.org/x "le titre (v2)").\n\n'
            "![image](images/fig.png)\n\n"
            "```\n[code](https://code.example/x)\n```\n\n"
            "Inline `[code](https://inline.example/y)`.\n"
        )
        protect = s._OllamaProtect()
        masked = protect(text)
        self.assertNotIn("https://example.org/a", masked)
        self.assertNotIn("https://code.example/x", masked)
        self.assertNotIn("https://inline.example/y", masked)
        self.assertIn("![image](images/fig.png)", protect.saved.values())

        # Mistral invents a target, drops another, and reorders two tokens.
        out = masked.replace("@@U1@@", "https://wrong.example/1")
        out = out.replace("@@U2@@", "")
        out = out.replace("@@U3@@", "@@TMP@@")
        out = out.replace("@@U4@@", "@@U3@@")
        out = out.replace("@@TMP@@", "@@U4@@")
        result = protect.restore(protect.reinject(out))
        self.assertEqual(result.count("https://example.org/a"), 2)
        self.assertIn("https://example.org/Foo_(bar).pdf", result)
        self.assertIn('https://example.org/x "le titre (v2)"', result)
        self.assertIn("https://code.example/x", result)
        self.assertIn("https://inline.example/y", result)
        self.assertNotIn("https://wrong.example/1", result)

    def test_repair_broken_and_missing_links(self) -> None:
        text = (
            "A [lien A](https://a.example) et [lien B](https://b.example).\n\n"
            "C [lien C](https://c.example)."
        )
        protect = s._OllamaProtect()
        masked = protect(text)
        # Link B is broken (token alone in brackets), link C is lost.
        out = "A [lien A](@@U1@@) et [@@U2@@].\n\nC ."
        repaired = protect.repair_broken_links(
            out, lambda anchors: [anchor.upper() for anchor in anchors])
        result = protect.reinject(repaired)
        self.assertEqual(result.count("]("), 3)
        self.assertIn("https://a.example", result)
        self.assertIn("https://b.example", result)
        self.assertIn("https://c.example", result)
        self.assertIn("LIEN B", result)
        self.assertIn("LIEN C", result)

    def test_reinject_rejects_extra_link(self) -> None:
        protect = s._OllamaProtect()
        protect("A [lien](https://a.example).")
        with self.assertRaises(RuntimeError):
            protect.reinject(
                "A [lien](https://a.example) [extra](https://b.example).")

    def test_url_missing_ignores_tokens(self) -> None:
        protect = s._OllamaProtect()
        masked = protect("A [lien](https://a.example).")
        self.assertEqual(s._url_missing(masked, masked), [])


class IntegrationTests(unittest.TestCase):
    def test_document_translation_restores_urls(self) -> None:
        calls = []

        def fake_generate(config, prompt, system):
            calls.append(prompt)
            out = re.sub(r"@@U\d+@@", "https://inventee.example/x", prompt)
            return {"response": out, "done_reason": "stop", "eval_count": 1}

        original = s._ollama_generate
        s._ollama_generate = fake_generate
        try:
            with tempfile.TemporaryDirectory() as folder:
                md = Path(folder) / "article.md"
                md.write_text(
                    "**Kategorie:** Test\n**Autor:** Moi\n\n"
                    "# Titre\n\n"
                    "Un [lien](https://example.org/a) et "
                    "[deux](https://example.org/a).\n",
                    encoding="utf-8")
                config = {
                    "to_lang": "fr", "from_lang": "de", "_auto_lang": False,
                    "_block_chars": 5000, "endpoint": "http://localhost",
                    "model": "fake", "ctx": 4096, "num_predict": 1000,
                    "timeout": 10, "_engine": "ollama",
                    "_document_mode": True, "temperature": 0.0,
                }
                out = Path(s.translate_markdown_ollama(
                    str(md), config, force=True)).read_text(encoding="utf-8")
                self.assertEqual(out.count("https://example.org/a"), 2)
                self.assertNotIn("https://inventee.example/x", out)
                self.assertEqual(len(calls), 1)
        finally:
            s._ollama_generate = original


if __name__ == "__main__":
    unittest.main()

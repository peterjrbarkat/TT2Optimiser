"""Real Alchemy Lab screenshots with their correct counts.

To cover a new event, add tests/screenshots/<version>.png and a .json next to it
listing the ingredients in on-screen order, which is also the recipe tab's order.

The Gemini test needs a key and is skipped without one:
    GOOGLE_CLOUD_API_KEY=... uv run python -m unittest tests.test_screenshots -v
"""

from __future__ import annotations

import json
import os
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from src.genai_client import extract_counts_from_image

CASES = sorted((Path(__file__).parent / "screenshots").glob("*.png"))


def expected(path: Path) -> dict[str, int]:
    return json.loads(path.with_suffix(".json").read_text(encoding="utf-8"))


class ScreenshotTests(unittest.TestCase):
    def test_prompt_lists_each_events_ingredients_in_order(self):
        self.assertTrue(CASES)
        for path in CASES:
            counts = expected(path)
            stream = mock.Mock(return_value=[SimpleNamespace(text=json.dumps(counts))])
            client = SimpleNamespace(models=SimpleNamespace(generate_content_stream=stream))
            with self.subTest(path.name), mock.patch("google.genai.Client", return_value=client):
                _model, result = extract_counts_from_image(path.read_bytes(), "image/png", list(counts), "key")
                image, prompt = stream.call_args.kwargs["contents"][0].parts
                self.assertIn(f"exact order:\n{', '.join(counts)}\n", prompt.text)
                self.assertEqual(image.inline_data.data, path.read_bytes())
                self.assertEqual(result, counts)

    @unittest.skipUnless(os.environ.get("GOOGLE_CLOUD_API_KEY"), "needs GOOGLE_CLOUD_API_KEY")
    def test_gemini_reads_the_counts(self):
        for path in CASES:
            with self.subTest(path.name):
                counts = expected(path)
                model, result = extract_counts_from_image(path.read_bytes(), "image/png", list(counts))
                print(f"{path.name} read by {model}")
                self.assertEqual(result, counts)


if __name__ == "__main__":
    unittest.main()

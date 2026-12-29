import os
import tempfile

from django.test import SimpleTestCase

from translation.document_processors import TxtProcessor


class TxtProcessorTests(SimpleTestCase):
    def test_round_trip_keeps_blank_and_numeric_lines(self):
        with tempfile.TemporaryDirectory() as d:
            src, out = os.path.join(d, "in.txt"), os.path.join(d, "out.txt")
            with open(src, "w", encoding="utf-8") as f:
                f.write("Hello world\n\n2024\nGood night\n")
            blocks = TxtProcessor.extract_text(src)
            self.assertEqual([b["text"] for b in blocks], ["Hello world", "Good night"])
            for b in blocks:
                b["translated_text"] = b["text"].upper()
            TxtProcessor.replace_text(src, blocks, out)
            with open(out, encoding="utf-8") as f:
                self.assertEqual(f.read(), "HELLO WORLD\n\n2024\nGOOD NIGHT\n")

import os
import tempfile
import zipfile

from django.test import SimpleTestCase
from lxml import etree

from translation.document_processors import EpubProcessor

CONTAINER = ('<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
             '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>'
             '</rootfiles></container>')
OPF = '''<?xml version="1.0" encoding="utf-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="id">
<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:identifier id="id">x</dc:identifier>
<dc:title>The River</dc:title><dc:language>en</dc:language></metadata>
<manifest><item id="c1" href="ch1.xhtml" media-type="application/xhtml+xml"/>
<item id="i1" href="img/a.png" media-type="image/png"/></manifest>
<spine><itemref idref="c1"/></spine></package>'''
CH1 = '''<?xml version="1.0" encoding="utf-8"?>
<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="en"><head><title>One</title></head><body>
<h1>Chapter one</h1>
<p>Hello <em>dear</em> <a href="#x">friend</a> &amp; welcome.</p>
<figure><img src="img/a.png" alt="A river"/><figcaption>The river.</figcaption></figure>
<pre><code>keep_this()</code></pre>
</body></html>'''
PNG = b"\x89PNG\r\n\x1a\n-not-really-but-bytes-must-survive"


def build(path, ch1=CH1, extra=None):
    with zipfile.ZipFile(path, "w") as z:
        z.writestr(zipfile.ZipInfo("mimetype"), "application/epub+zip")
        z.writestr("META-INF/container.xml", CONTAINER)
        z.writestr("OEBPS/content.opf", OPF)
        z.writestr("OEBPS/ch1.xhtml", ch1)
        z.writestr("OEBPS/img/a.png", PNG)
        for name, data in (extra or {}).items():
            z.writestr(name, data)


def fake_translate(blocks):
    """Upper-case only the text between tags, as a well-behaved translator would."""
    import re
    for b in blocks:
        upper = lambda m: ">" + re.sub(r"&\w+;|[^&]+", lambda t: t.group(0) if t.group(0).startswith("&") else t.group(0).upper(), m.group(1)) + "<"
        b["translated_text"] = re.sub(r">([^<]+)<", upper, f">{b['text']}<")[1:-1]
    return blocks


class EpubProcessorTests(SimpleTestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.src = os.path.join(self.dir.name, "in.epub")
        self.out = os.path.join(self.dir.name, "out.epub")

    def test_round_trip_keeps_structure_images_and_markup(self):
        build(self.src)
        blocks = EpubProcessor.extract_text(self.src)
        texts = [b["text"] for b in blocks]
        self.assertIn("The River", texts)                      # book title
        self.assertIn("A river", texts)                        # alt text of a figure image
        self.assertIn('Hello <em>dear</em> <a href="#x">friend</a> &amp; welcome.', texts)
        self.assertFalse(any("keep_this" in t for t in texts))  # code is not translated

        EpubProcessor.replace_text(self.src, fake_translate(blocks), self.out, target_language="yo")
        with zipfile.ZipFile(self.out) as z:
            first = z.infolist()[0]
            self.assertEqual((first.filename, first.compress_type), ("mimetype", zipfile.ZIP_STORED))
            self.assertEqual(z.read("OEBPS/img/a.png"), PNG)
            doc = etree.fromstring(z.read("OEBPS/ch1.xhtml"))
            opf = z.read("OEBPS/content.opf").decode()
        ns = {"h": "http://www.w3.org/1999/xhtml"}
        p = doc.find(".//h:p", ns)
        self.assertEqual(etree.tostring(p, encoding="unicode", with_tail=False).split(">", 1)[1].rsplit("</", 1)[0],
                         'HELLO <em>DEAR</em> <a href="#x">FRIEND</a> &amp; WELCOME.')
        self.assertEqual(doc.find(".//h:img", ns).get("alt"), "A RIVER")
        self.assertEqual(doc.find(".//h:title", ns).text, "ONE")
        self.assertEqual(doc.find(".//h:code", ns).text, "keep_this()")
        self.assertEqual(doc.get("{http://www.w3.org/XML/1998/namespace}lang"), "yo")
        self.assertIn("<dc:language>yo</dc:language>", opf)
        self.assertIn("<dc:title>THE RIVER</dc:title>", opf)

    def test_broken_markup_from_model_falls_back_without_losing_images(self):
        build(self.src, ch1=CH1.replace("<p>Hello", '<p><img src="img/a.png" alt=""/>Hello'))
        blocks = EpubProcessor.extract_text(self.src)
        for b in blocks:
            b["translated_text"] = "Bawo <em>ni" if b["text"].startswith("<img") else b["text"]
        EpubProcessor.replace_text(self.src, blocks, self.out)
        with zipfile.ZipFile(self.out) as z:
            doc = etree.fromstring(z.read("OEBPS/ch1.xhtml"))
        p = doc.find(".//{http://www.w3.org/1999/xhtml}p")
        self.assertEqual(p.text, "Bawo ni")
        self.assertEqual(len(p.findall("{http://www.w3.org/1999/xhtml}img")), 1)

    def test_drm_protected_books_are_rejected(self):
        build(self.src, extra={"META-INF/encryption.xml": "<encryption/>"})
        with self.assertRaisesMessage(ValueError, "DRM"):
            EpubProcessor.extract_text(self.src)

    def test_external_entities_are_not_resolved(self):
        secret = os.path.join(self.dir.name, "secret.txt")
        with open(secret, "w") as f:
            f.write("TOPSECRET")
        evil = CH1.replace('<?xml version="1.0" encoding="utf-8"?>',
                           f'<?xml version="1.0"?><!DOCTYPE html [<!ENTITY x SYSTEM "file://{secret}">]>'
                           ).replace("<h1>Chapter one</h1>", "<h1>Chapter &x;</h1>")
        build(self.src, ch1=evil)
        texts = " ".join(b["text"] for b in EpubProcessor.extract_text(self.src))
        self.assertNotIn("TOPSECRET", texts)

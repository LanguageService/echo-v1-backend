import os
import csv
import html
import fitz  # PyMuPDF
from docx import Document
from typing import List, Dict, Any, Tuple

class DocxProcessor:
    """Processor for DOCX files"""
    
    @staticmethod
    def _build_tagged_text(runs) -> Tuple[str, bool]:
        """Convert a list of runs into a tagged string, e.g. <r id="0">Hello</r>"""
        text = ""
        has_text = False
        for i, run in enumerate(runs):
            if run.text:
                text += f'<r id="{i}">{html.escape(run.text)}</r>'
                if run.text.strip():
                    has_text = True
        return text, has_text

    @staticmethod
    def _parse_tagged_text(tagged_text: str, runs) -> None:
        """Parse the translated tagged string and assign text back to original runs"""
        import re
        
        for run in runs:
            if run.text:
                run.text = ""
                
        pattern = re.compile(r'<r\s+id=["\']?(\d+)["\']?>(.*?)</r>', re.DOTALL)
        matches = pattern.findall(tagged_text)
        
        if not matches and tagged_text.strip():
            clean_text = re.sub(r'<[^>]+>', '', tagged_text)
            clean_text = html.unescape(clean_text)
            if runs:
                runs[0].text = clean_text
            return

        for run_id_str, content in matches:
            try:
                run_id = int(run_id_str)
                if 0 <= run_id < len(runs):
                    runs[run_id].text = html.unescape(content)
            except ValueError:
                continue

    @staticmethod
    def extract_text(file_path: str) -> List[Dict[str, Any]]:
        BATCH_SIZE = 15
        doc = Document(file_path)
        blocks = []

        for p_idx, para in enumerate(doc.paragraphs):
            tagged_text, has_text = DocxProcessor._build_tagged_text(para.runs)
            if has_text:
                blocks.append({
                    'text': tagged_text,
                    'p_idx': p_idx,
                    'type': 'paragraph'
                })

        for t_idx, table in enumerate(doc.tables):
            for r_idx, row in enumerate(table.rows):
                for c_idx, cell in enumerate(row.cells):
                    for p_idx, para in enumerate(cell.paragraphs):
                        tagged_text, has_text = DocxProcessor._build_tagged_text(para.runs)
                        if has_text:
                            blocks.append({
                                'text': tagged_text,
                                't_idx': t_idx,
                                'row_idx': r_idx,
                                'cell_idx': c_idx,
                                'p_idx': p_idx,
                                'type': 'table'
                            })

        for i, block in enumerate(blocks):
            block['page'] = i // BATCH_SIZE

        return blocks

    @staticmethod
    def replace_text(file_path: str, translated_blocks: List[Dict[str, Any]], output_path: str):
        doc = Document(file_path)
        
        for block in translated_blocks:
            if block['type'] == 'paragraph':
                para = doc.paragraphs[block['p_idx']]
                DocxProcessor._parse_tagged_text(block.get('translated_text', ''), para.runs)
            elif block['type'] == 'table':
                table = doc.tables[block['t_idx']]
                cell = table.rows[block['row_idx']].cells[block['cell_idx']]
                para = cell.paragraphs[block['p_idx']]
                DocxProcessor._parse_tagged_text(block.get('translated_text', ''), para.runs)
        
        doc.save(output_path)


class PdfProcessor:
    """Processor for PDF files using PyMuPDF (fitz)"""

    @staticmethod
    def extract_text(file_path: str) -> List[Dict[str, Any]]:
        """
        Extract text blocks from PDF with coordinates
        """
        doc = fitz.open(file_path)
        blocks = []

        for page_num in range(len(doc)):
            page = doc[page_num]
            text_dict = page.get_text("dict")
            for b_idx, block in enumerate(text_dict["blocks"]):
                if block["type"] == 0:  # text block
                    block_text = ""
                    for line in block["lines"]:
                        for span in line["spans"]:
                            block_text += span["text"]
                        block_text += " "

                    block_text = block_text.strip()
                    if block_text:
                        first_span = block["lines"][0]["spans"][0]
                        blocks.append({
                            'text': block_text,
                            'page': page_num,
                            'bbox': block["bbox"],
                            'font': first_span["font"],
                            'size': first_span["size"],
                            'color': first_span["color"],
                            'origin': first_span["origin"],
                            'b_idx': b_idx,
                            'type': 'block'
                        })
        doc.close()
        return blocks

    @staticmethod
    def _process_page(args) -> None:
        """Process a single PDF page: redact original text then insert translated text."""
        page, blocks = args
        for block in blocks:
            page.add_redact_annot(block['bbox'], fill=None)
        # Remove only the original text. The defaults also blank image pixels and delete
        # line art under each text box, which punched white holes in covers and any
        # picture with text on it, and hid the (often white) translated text.
        page.apply_redactions(
            images=fitz.PDF_REDACT_IMAGE_NONE,
            graphics=fitz.PDF_REDACT_LINE_ART_NONE,
        )

        for block in blocks:
            try:
                color_int = block.get('color', 0)
                if isinstance(color_int, int):
                    r = ((color_int >> 16) & 255) / 255.0
                    g = ((color_int >> 8) & 255) / 255.0
                    b = (color_int & 255) / 255.0
                    color_tuple = (r, g, b)
                else:
                    color_tuple = (0, 0, 0)

                rect = fitz.Rect(block['bbox'])
                rect.x1 += 30
                rect.y1 += 10

                css_color = f"rgb({int(color_tuple[0]*255)}, {int(color_tuple[1]*255)}, {int(color_tuple[2]*255)})"
                escaped_text = html.escape(block.get('translated_text', ''))
                
                font_name = block.get('font', 'sans-serif')
                font_weight = "bold" if "bold" in font_name.lower() else "normal"
                font_style = "italic" if "italic" in font_name.lower() else "normal"
                
                # Try to clean up font name (e.g., 'TimesNewRomanPSMT' -> 'Times New Roman')
                clean_font = font_name.replace("PSMT", "").replace("MT", "").split("-")[0]
                
                html_content = f"""
                <div style="font-family: '{clean_font}', '{font_name}', sans-serif; font-weight: {font_weight}; font-style: {font_style}; font-size: {block['size']}pt; color: {css_color}; line-height: 1.2;">
                    {escaped_text}
                </div>
                """
                page.insert_htmlbox(rect, html_content, archive=None, rotate=0)
            except Exception as e:
                print(f"Error inserting text on page {block['page']}: {e}")

    @staticmethod
    def replace_text(file_path: str, translated_blocks: List[Dict[str, Any]], output_path: str):
        """
        Create a new PDF where original text is replaced with translations.
        Pages are processed in parallel for speed.
        """
        from concurrent.futures import ThreadPoolExecutor

        doc = fitz.open(file_path)

        # Group blocks by page
        pages: Dict[int, list] = {}
        for block in translated_blocks:
            pages.setdefault(block['page'], []).append(block)

        # Build (page_object, blocks) pairs
        page_jobs = [(doc[page_num], blocks) for page_num, blocks in pages.items()]

        # PyMuPDF page objects are NOT thread-safe for writing, so we process
        # them sequentially inside the same document but use a pool to overlap
        # CPU-bound work (color math, HTML building). For true parallelism we
        # iterate sequentially — the main speed gain is from having translated
        # all text in parallel already.
        for args in page_jobs:
            PdfProcessor._process_page(args)

        doc.save(output_path)
        doc.close()


class CsvProcessor:
    """Processor for CSV files"""

    BATCH_SIZE = 20  # cells per virtual page

    @staticmethod
    def _is_translatable(value: str) -> bool:
        """Return True if the cell value looks like natural-language text."""
        if not value or not value.strip():
            return False
        stripped = value.strip()
        # Skip pure numbers, percentages, and short codes
        try:
            float(stripped.replace(',', '').replace('%', ''))
            return False
        except ValueError:
            pass
        # Keep anything with at least one alphabetic character
        return any(c.isalpha() for c in stripped)

    @staticmethod
    def extract_text(file_path: str) -> List[Dict[str, Any]]:
        encodings = ['utf-8-sig', 'utf-8', 'latin-1', 'cp1252']
        rows = None
        for enc in encodings:
            try:
                with open(file_path, newline='', encoding=enc) as f:
                    rows = list(csv.reader(f))
                break
            except (UnicodeDecodeError, Exception):
                continue
        if rows is None:
            raise ValueError("Could not decode CSV file with supported encodings")

        blocks = []
        for r_idx, row in enumerate(rows):
            for c_idx, cell in enumerate(row):
                if CsvProcessor._is_translatable(cell):
                    blocks.append({
                        'text': cell,
                        'row': r_idx,
                        'col': c_idx,
                        'type': 'csv_cell',
                    })

        for i, block in enumerate(blocks):
            block['page'] = i // CsvProcessor.BATCH_SIZE

        return blocks

    @staticmethod
    def replace_text(file_path: str, translated_blocks: List[Dict[str, Any]], output_path: str):
        encodings = ['utf-8-sig', 'utf-8', 'latin-1', 'cp1252']
        rows = None
        for enc in encodings:
            try:
                with open(file_path, newline='', encoding=enc) as f:
                    rows = list(csv.reader(f))
                break
            except (UnicodeDecodeError, Exception):
                continue
        if rows is None:
            raise ValueError("Could not decode CSV file with supported encodings")

        for block in translated_blocks:
            r, c = block['row'], block['col']
            if r < len(rows) and c < len(rows[r]):
                rows[r][c] = block.get('translated_text', rows[r][c])

        with open(output_path, 'w', newline='', encoding='utf-8-sig') as f:
            csv.writer(f).writerows(rows)


class TxtProcessor:
    """Processor for plain-text files (.txt, .md): each non-blank line is one block."""

    BATCH_SIZE = 20  # lines per virtual page
    ENCODINGS = ['utf-8-sig', 'utf-8', 'latin-1', 'cp1252']

    @staticmethod
    def _read_lines(file_path: str) -> List[str]:
        for enc in TxtProcessor.ENCODINGS:
            try:
                with open(file_path, encoding=enc, newline='') as f:
                    return f.read().splitlines()
            except UnicodeDecodeError:
                continue
        raise ValueError("Could not decode text file with supported encodings")

    @staticmethod
    def extract_text(file_path: str) -> List[Dict[str, Any]]:
        blocks = [
            {'text': line, 'line': i, 'type': 'txt_line'}
            for i, line in enumerate(TxtProcessor._read_lines(file_path))
            if any(c.isalpha() for c in line)
        ]
        for i, block in enumerate(blocks):
            block['page'] = i // TxtProcessor.BATCH_SIZE
        return blocks

    @staticmethod
    def replace_text(file_path: str, translated_blocks: List[Dict[str, Any]], output_path: str):
        lines = TxtProcessor._read_lines(file_path)
        for block in translated_blocks:
            i = block['line']
            if i < len(lines):
                lines[i] = block.get('translated_text', lines[i])
        with open(output_path, 'w', encoding='utf-8') as f:
            f.write("\n".join(lines) + "\n")


class ExcelProcessor:
    """Processor for Excel files (.xlsx / .xls via openpyxl)"""

    BATCH_SIZE = 20  # cells per virtual page

    @staticmethod
    def _is_translatable(value) -> bool:
        if value is None:
            return False
        if not isinstance(value, str):
            return False
        stripped = value.strip()
        if not stripped:
            return False
        return any(c.isalpha() for c in stripped)

    @staticmethod
    def extract_text(file_path: str) -> List[Dict[str, Any]]:
        try:
            import openpyxl
        except ImportError:
            raise ImportError("openpyxl is required for Excel support: pip install openpyxl")

        wb = openpyxl.load_workbook(file_path, data_only=True)
        blocks = []

        for s_idx, sheet in enumerate(wb.worksheets):
            for r_idx, row in enumerate(sheet.iter_rows()):
                for c_idx, cell in enumerate(row):
                    if ExcelProcessor._is_translatable(cell.value):
                        blocks.append({
                            'text': str(cell.value),
                            'sheet': s_idx,
                            'row': r_idx,
                            'col': c_idx,
                            'type': 'excel_cell',
                        })

        for i, block in enumerate(blocks):
            block['page'] = i // ExcelProcessor.BATCH_SIZE

        wb.close()
        return blocks

    @staticmethod
    def replace_text(file_path: str, translated_blocks: List[Dict[str, Any]], output_path: str):
        try:
            import openpyxl
        except ImportError:
            raise ImportError("openpyxl is required for Excel support: pip install openpyxl")

        wb = openpyxl.load_workbook(file_path)
        sheets = wb.worksheets

        for block in translated_blocks:
            s, r, c = block['sheet'], block['row'], block['col']
            if s < len(sheets):
                sheet = sheets[s]
                # openpyxl uses 1-based indexing
                cell = sheet.cell(row=r + 1, column=c + 1)
                cell.value = block.get('translated_text', cell.value)

        wb.save(output_path)
        wb.close()


class EpubProcessor:
    """Processor for EPUB e-books (EPUB 2 and 3).

    An EPUB is a zip of XHTML chapters plus an OPF package file. We translate, in reading
    order, every innermost block element (paragraphs, headings, list items, captions, ...)
    keeping its inline markup (<em>, <a>, <span>, inline <img>), plus the table of contents
    and the book title. Images, CSS and fonts are copied through untouched, and the language
    tags are switched to the target language.
    """

    BATCH_SIZE = 20  # blocks per translation batch, in reading order
    XHTML_NS = "http://www.w3.org/1999/xhtml"
    OPF_NS = "http://www.idpf.org/2007/opf"
    DC_NS = "http://purl.org/dc/elements/1.1/"
    NCX_NS = "http://www.daisy.org/z3986/2005/ncx/"
    BLOCK_TAGS = {"p", "h1", "h2", "h3", "h4", "h5", "h6", "li", "td", "th", "dt", "dd",
                  "figcaption", "caption", "blockquote", "div", "pre", "address", "summary",
                  "section", "article", "aside", "header", "footer", "body"}
    SKIP_TAGS = {"script", "style", "code", "math", "svg"}

    # ---------- helpers ----------
    @staticmethod
    def _parser():
        # No DTDs, entities or network: uploaded books must not be able to read server files (XXE).
        from lxml import etree
        return etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False,
                               recover=True, huge_tree=True, remove_blank_text=False)

    @staticmethod
    def _local(tag) -> str:
        return tag.rsplit("}", 1)[-1].lower() if isinstance(tag, str) else ""

    @staticmethod
    def _package(zf):
        """Return (opf_path, opf_tree, ordered list of XHTML paths, ncx path or None)."""
        import posixpath
        from lxml import etree

        if "META-INF/encryption.xml" in zf.namelist():
            raise ValueError("This EPUB is DRM-protected or encrypted and cannot be translated")
        container = etree.fromstring(zf.read("META-INF/container.xml"), EpubProcessor._parser())
        rootfile = container.find(".//{urn:oasis:names:tc:opendocument:xmlns:container}rootfile")
        opf_path = rootfile.get("full-path")
        opf = etree.fromstring(zf.read(opf_path), EpubProcessor._parser())
        base = posixpath.dirname(opf_path)
        ns = {"opf": EpubProcessor.OPF_NS}
        items = {it.get("id"): it for it in opf.findall(".//opf:manifest/opf:item", ns)}

        def full(href):
            from urllib.parse import unquote
            return posixpath.normpath(posixpath.join(base, unquote(href.split("#")[0])))

        docs = []
        for ref in opf.findall(".//opf:spine/opf:itemref", ns):
            it = items.get(ref.get("idref"))
            if it is not None and "html" in (it.get("media-type") or ""):
                docs.append(full(it.get("href")))
        for it in items.values():  # nav document and any other XHTML not in the spine
            p = full(it.get("href"))
            if "html" in (it.get("media-type") or "") and p not in docs:
                docs.append(p)
        ncx = next((full(it.get("href")) for it in items.values()
                    if it.get("media-type") == "application/x-dtbncx+xml"), None)
        names = set(zf.namelist())
        return opf_path, opf, [d for d in docs if d in names], (ncx if ncx in names else None)

    @staticmethod
    def _has_text(el) -> bool:
        return bool("".join(el.itertext()).strip())

    @classmethod
    def _translatable_blocks(cls, root):
        """Innermost block elements that contain text (outside script/style/code)."""
        out = []
        for el in root.iter():
            name = cls._local(el.tag)
            if name not in cls.BLOCK_TAGS or not cls._has_text(el):
                continue
            if any(cls._local(a.tag) in cls.SKIP_TAGS for a in el.iterancestors()):
                continue
            # Containers with text-bearing child blocks are skipped: the children are taken.
            if any(cls._local(d.tag) in cls.BLOCK_TAGS and cls._has_text(d) for d in el.iterdescendants()):
                continue
            # Skip blocks whose only text is code (e.g. <pre><code>...</code></pre>).
            code = "".join("".join(d.itertext()) for d in el.iterdescendants()
                           if cls._local(d.tag) in cls.SKIP_TAGS)
            if not "".join(el.itertext()).replace(code, "", 1).strip():
                continue
            out.append(el)
        return out

    @staticmethod
    def _inner_xml(el) -> str:
        from lxml import etree
        s = etree.tostring(el, encoding="unicode", with_tail=False)
        return s[s.index(">") + 1:s.rindex("</")]  # el has text, so it is never self-closing

    @staticmethod
    def _set_inner_xml(el, fragment: str, root_nsmap) -> bool:
        """Replace el's content with the translated fragment; False if it can't be used safely."""
        from lxml import etree
        decls = " ".join(f'xmlns:{k}="{v}"' if k else f'xmlns="{v}"' for k, v in root_nsmap.items())
        try:
            wrap = etree.fromstring(f"<wrap {decls}>{fragment}</wrap>", etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False))
        except etree.XMLSyntaxError:
            return False
        # never lose inline images or links
        for tag in ("img", "image", "a"):
            if len([e for e in el.iter() if EpubProcessor._local(e.tag) == tag]) != len(
                    [e for e in wrap.iter() if EpubProcessor._local(e.tag) == tag]):
                return False
        for child in list(el):
            el.remove(child)
        el.text = wrap.text
        for child in list(wrap):
            el.append(child)
        return True

    @staticmethod
    def _set_plain_text(el, text: str) -> None:
        """Fallback: keep non-text children (images, line breaks), put the translation as text."""
        keep = [c for c in el if not "".join(c.itertext()).strip()]
        for c in list(el):
            el.remove(c)
        el.text = text
        for c in keep:
            c.tail = None
            el.append(c)

    # ---------- public API ----------
    @staticmethod
    def extract_text(file_path: str) -> List[Dict[str, Any]]:
        import zipfile
        from lxml import etree

        blocks: List[Dict[str, Any]] = []
        with zipfile.ZipFile(file_path) as zf:
            opf_path, opf, docs, ncx = EpubProcessor._package(zf)
            title = opf.find(f".//{{{EpubProcessor.DC_NS}}}title")
            if title is not None and (title.text or "").strip():
                blocks.append({"text": title.text.strip(), "file": opf_path, "kind": "opf_title", "type": "epub"})
            for path in docs:
                root = etree.fromstring(zf.read(path), EpubProcessor._parser())
                if root is None:
                    continue
                tree = root.getroottree()
                selected = EpubProcessor._translatable_blocks(root)
                inside = set()
                for el in selected:
                    inside.update(el.iter())
                # Page <title> and alt text of images outside translated blocks (screen readers).
                for el in root.iter():
                    name = EpubProcessor._local(el.tag)
                    if name == "title" and (el.text or "").strip():
                        blocks.append({"text": el.text.strip(), "file": path, "xpath": tree.getpath(el),
                                       "kind": "text", "type": "epub"})
                    elif name == "img" and el not in inside and (el.get("alt") or "").strip():
                        blocks.append({"text": el.get("alt").strip(), "file": path, "xpath": tree.getpath(el),
                                       "kind": "alt", "type": "epub"})
                for el in selected:
                    blocks.append({"text": EpubProcessor._inner_xml(el).strip(), "file": path,
                                   "xpath": tree.getpath(el), "kind": "xhtml", "type": "epub"})
            if ncx:
                root = etree.fromstring(zf.read(ncx), EpubProcessor._parser())
                tree = root.getroottree()
                for el in root.iter(f"{{{EpubProcessor.NCX_NS}}}text"):
                    if (el.text or "").strip():
                        blocks.append({"text": el.text.strip(), "file": ncx, "xpath": tree.getpath(el),
                                       "kind": "text", "type": "epub"})
        for i, b in enumerate(blocks):
            b["page"] = i // EpubProcessor.BATCH_SIZE
        return blocks

    @staticmethod
    def replace_text(file_path: str, translated_blocks: List[Dict[str, Any]], output_path: str,
                     target_language: str = None):
        import zipfile
        from lxml import etree

        by_file: Dict[str, list] = {}
        for b in translated_blocks:
            by_file.setdefault(b["file"], []).append(b)

        with zipfile.ZipFile(file_path) as zin:
            opf_path, _, docs, _ = EpubProcessor._package(zin)
            changed: Dict[str, bytes] = {}
            for path in set(by_file) | set(docs) | {opf_path}:
                root = etree.fromstring(zin.read(path), EpubProcessor._parser())
                if root is None:
                    continue
                tree = root.getroottree()
                # Text/attribute edits first: replacing block content can shift xpaths below it.
                for b in sorted(by_file.get(path, []), key=lambda b: b["kind"] == "xhtml"):
                    new = b.get("translated_text")
                    if not new:
                        continue
                    if b["kind"] == "opf_title":
                        el = root.find(f".//{{{EpubProcessor.DC_NS}}}title")
                        if el is not None:
                            el.text = new
                        continue
                    found = tree.xpath(b["xpath"])
                    if not found:
                        continue
                    el = found[0]
                    if b["kind"] == "text":
                        el.text = new
                    elif b["kind"] == "alt":
                        el.set("alt", new)
                    elif not EpubProcessor._set_inner_xml(el, new, root.nsmap):
                        import re
                        EpubProcessor._set_plain_text(el, html.unescape(re.sub(r"<[^>]+>", "", new)))
                if target_language:
                    if path == opf_path:
                        for el in root.iter(f"{{{EpubProcessor.DC_NS}}}language"):
                            el.text = target_language
                    elif EpubProcessor._local(root.tag) == "html":
                        root.set("{http://www.w3.org/XML/1998/namespace}lang", target_language)
                        if root.get("lang") is not None:
                            root.set("lang", target_language)
                changed[path] = etree.tostring(tree, xml_declaration=True, encoding="utf-8")

            with zipfile.ZipFile(output_path, "w") as zout:
                # The EPUB spec requires an uncompressed "mimetype" entry first.
                zout.writestr(zipfile.ZipInfo("mimetype"), b"application/epub+zip", compress_type=zipfile.ZIP_STORED)
                for info in zin.infolist():
                    if info.filename == "mimetype":
                        continue
                    data = changed.get(info.filename, zin.read(info.filename))
                    zout.writestr(info.filename, data, compress_type=zipfile.ZIP_DEFLATED)

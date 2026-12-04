#!/usr/bin/env python3
"""Split an ft:pedia PDF into single-article PDFs and extract their content.

For every article (bookmark of level 1) the script:

1. writes a standalone PDF containing only the pages of that article;
2. writes a Markdown file with the article text (two-column aware);
3. renders every figure to a PNG inside an ``images/`` sub-folder and inserts
   a Markdown reference at the right position in the text.

The category ("Kategorie") and the author ("Autor") printed on the first page
are detected and written as metadata lines at the top of the Markdown file and
into the PDF metadata. Paragraphs cut by a page break, a column break or an
illustration are stitched back together (when the first part does not end with
sentence punctuation) so that a sentence is never translated in two pieces. The
italic standfirst is written as a Markdown blockquote (the article abstract), tables are re-flowed as Markdown tables,
lists are kept as Markdown lists and footnotes become Markdown footnotes
(``[^n]`` references plus ``[^n]:`` definitions). Mathematical formulas set in
the CambriaMath font are rebuilt as LaTeX (``$$ ... $$``), including
super/subscripts, square roots and fractions; their equation numbers are kept
as ``\\tag{n}``. The optional ``--math-engine pix2tex`` runs
LaTeX-OCR on the detected formula regions instead (falls back to the geometric
reconstruction when the OCR result looks unreliable). Inline bold/italic and
external (URI) hyperlinks are preserved. When translating, the author name is
never translated, the labels become language specific (e.g. "Auteur :") and the
Markdown syntax (links, emphasis, tables, code, footnotes, maths) is protected.

Figures that are stored as several adjacent image tiles ("parts") inside the
PDF are re-assembled automatically: the tiles are grouped and the whole figure
is exported in one piece.

If ``--translate`` is given, an additional ``<article>.<lang>.md`` file is
written for every article. The translation engine is chosen with ``--engine``:
``azure`` (default; needs only ``azurekey.txt``, endpoint/location have
built-in defaults and can be overridden with ``--azure-params``),
``deepl`` (``deeplkey.txt``; several key files may be given for automatic
fallback), ``argos`` (offline, no key) or ``libre``
(``--libre-url`` + optional ``librekey.txt``). Translation can be postponed:
run once to extract the German Markdown, then run again with
``--translate-only`` to translate the existing ``.md`` files (no PDF/image
work; already-translated files are reused).

Free-tier notes (Azure F0): the free allowance is 2 million characters per
month (exhaustion -> HTTP 403 / 403001) on top of a throughput limit of
2 million characters per hour (too fast -> HTTP 429 / 429001).

Usage:
    python3 split_ftpedia.py                       # uses ./ftpedia-*.pdf
    python3 split_ftpedia.py --pdf file.pdf --out out --dpi 300
    python3 split_ftpedia.py --translate           # French, Azure engine
    python3 split_ftpedia.py --translate-only --engine deepl   # later pass
    python3 split_ftpedia.py --translate --engine argos --to en

The results go into one folder per magazine::

    <out>/<magazine>/
        pdf/            # one PDF per article
        articles/       # one folder per article (Markdown + images/)
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import io
import json
import os
import re
import sys
import time
import unicodedata
from collections import Counter

import fitz  # PyMuPDF
import requests


# ---------------------------------------------------------------------------
# Tuning constants
# ---------------------------------------------------------------------------
TILE_TOL = 2.0        # points: tolerance when detecting contiguous image tiles
COLUMN_GAP = 20.0     # points: half-width of the shield around the column axis
TOP_MARGIN = 72.0     # points: everything above is a running header
BOTTOM_MARGIN = 774.0 # points: everything below is a page number / footer

MAX_BATCH_ITEMS = 100    # Azure Translator: max 100 strings per request
MAX_BATCH_CHARS = 45000  # Azure Translator: max 50000 characters per request
MIN_REQUEST_INTERVAL = 1.2  # seconds between two Azure requests (F0 friendly)

# Default Azure Translator settings (no parameters file required).
AZURE_ENDPOINT = "https://api.cognitive.microsofttranslator.com/"
AZURE_LOCATION = "westeurope"

# Fonts used for code listings and inline code. ``Courier`` covers the
# Courier/CourierNew family; ``Consolas`` appears in some ft:pedia listings.
CODE_FONTS = (
    "Courier", "Consolas", "DejaVuSansMono", "LiberationMono",
    "LucidaConsole", "Menlo", "Monaco", "Inconsolata", "SourceCodePro",
    "RobotoMono", "FiraMono", "JetBrainsMono", "UbuntuMono", "CascadiaMono",
)


def is_code_font(font: str) -> bool:
    """True if a PDF font name denotes a monospaced/code font."""
    name = font.lower()
    return any(code.lower() in name for code in CODE_FONTS)

_last_request = 0.0


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def slugify(value: str) -> str:
    value = unicodedata.normalize("NFKD", value)
    value = value.encode("ascii", "ignore").decode("ascii")
    value = re.sub(r"[^A-Za-z0-9]+", "_", value)
    return value.strip("_") or "article"


def normalize(value: str) -> str:
    value = unicodedata.normalize("NFKD", value)
    value = value.encode("ascii", "ignore").decode("ascii").lower()
    return re.sub(r"[^a-z0-9]+", " ", value).strip()


def title_key(value: str) -> str:
    """Normalise a title, ignoring hyphenation/spacing differences.

    The table of contents title and the printed title often differ by
    hyphenation across line breaks (e.g. "Linear-antrieben" vs
    "Linearantrieben"), so comparing the space-free form is more robust.
    """
    return re.sub(r"\s+", "", normalize(value))


def approx(a: float, b: float, tol: float = TILE_TOL) -> bool:
    return abs(a - b) <= tol


CONJUNCTIONS = {"und", "oder", "sowie", "bzw", "bzw.", "beziehungsweise"}
UNITS = {"mm", "cm", "m", "km", "kg", "g", "mg", "v", "a", "w", "kw",
         "hz", "khz", "mhz", "ω", "kω", "µf", "nf", "pf", "l", "ml",
         "s", "ms", "µs", "%", "°", "°c"}
URL_RE = re.compile(r"(?:www\.|/|\.(?:de|com|org|net|fr|ch|at|eu|io)(?:\b|$|/))",
                    re.IGNORECASE)


def hyphen_parts(prev: str, nxt: str) -> tuple[bool, bool]:
    """Decide how to join at a hyphen: (keep the hyphen, add a space)."""
    head = nxt.split(None, 1)[0] if nxt.split() else ""
    tail = prev.rsplit(None, 1)[-1] if prev.split() else prev
    segment = tail[:-1].rsplit("-", 1)[-1]
    keep = (head[:1].isupper()
            or any(ch.isdigit() for ch in segment)
            or segment.lower() in UNITS
            or URL_RE.search(tail) is not None
            or URL_RE.search(head) is not None)
    space = head.strip(",.;:!?\"'“”„").lower() in CONJUNCTIONS
    return keep, space


def hyphen_join(prev: str, nxt: str) -> str:
    """Join two fragments where ``prev`` ends with a hyphen.

    A hyphen at a line break is either a soft hyphen (syllable break, to be
    dropped) or a real hyphen (compound, unit, path or URL, to be kept). A
    spaced dash (``100 -`` / ``400``) keeps its spaces.
    """
    tail = prev.rsplit(None, 1)[-1] if prev.split() else prev
    if tail == "-":
        return prev + " " + nxt
    keep, space = hyphen_parts(prev, nxt)
    if keep:
        return prev + nxt
    if space:
        return prev + " " + nxt
    return prev[:-1] + nxt


def join_fragments(prev: str, nxt: str) -> str:
    """Join two text fragments, handling the hyphen at the break."""
    prev, nxt = prev.rstrip(), nxt.lstrip()
    if not prev:
        return nxt
    if not nxt:
        return prev
    if prev.endswith("-"):
        return hyphen_join(prev, nxt)
    return prev + " " + nxt


def join_lines(lines: list[str]) -> str:
    """Join the lines of a text block, removing soft hyphens at line breaks."""
    out = ""
    for i, line in enumerate(lines):
        line = line.rstrip()
        out = line if i == 0 else join_fragments(out, line)
    return re.sub(r"\s+", " ", out).strip()


# Emphasis runs split over several lines: ``**a** **b**`` -> ``**a b**``.
ADJACENT_EMPH_RE = re.compile(r"(\*{1,3})([^*]+?)\1[ \t]+\1(?=[^*])")


def merge_emphasis(text: str) -> str:
    """Merge emphasis markers that a line break left on both sides.

    A bold (or italic) sentence wrapped over several PDF lines becomes one
    run; a trailing hyphen inside the run is handled like a line-break hyphen.
    """
    def repl(match: re.Match) -> str:
        marker, body = match.group(1), match.group(2)
        if body.endswith("-"):
            rest = match.string[match.end():]
            keep, space = hyphen_parts(body, rest)
            if keep:
                return f"{marker}{body}"
            if space:
                return f"{marker}{body} "
            return f"{marker}{body[:-1]}"
        return f"{marker}{body} "

    previous = None
    while previous != text:
        previous = text
        text = ADJACENT_EMPH_RE.sub(repl, text)
    return text


# ---------------------------------------------------------------------------
# Article detection / splitting
# ---------------------------------------------------------------------------
def parse_printed_toc(doc: fitz.Document) -> list[tuple[str, int]]:
    """Parse the printed "Inhalt" page when the PDF has no bookmarks.

    Entries look like ``Title .... 12``; a long title may wrap onto the next
    line, with the dot leader and page number alone on the following line.
    """
    dot_line = re.compile(r"^(.*?)\s*\.{3,}\s*(\d{1,3})$")
    for page_index in range(min(8, doc.page_count)):
        text = doc[page_index].get_text()
        if "Inhalt" not in text or text.count("...") < 3:
            continue
        entries: list[tuple[str, int]] = []
        buffer = ""
        for raw in text.splitlines():
            line = raw.strip()
            if not line:
                continue
            if line == "Termine":
                break
            if line in ("Inhalt", "ft:pedia") or line.startswith("Inhalt •"):
                continue
            if re.fullmatch(r"\d{1,3}", line):
                continue
            match = dot_line.match(line)
            if match:
                title = (buffer + " " + match.group(1)).strip()
                title = re.sub(r"\s+", " ", title)
                if title:
                    entries.append((title, int(match.group(2))))
                buffer = ""
                continue
            buffer = (buffer + " " + line).strip()
        if entries:
            return entries
    return []


def find_articles(doc: fitz.Document, min_page: int) -> list[dict]:
    """Return one entry per top-level bookmark on/after ``min_page`` (1-based).

    When the PDF has no level-1 bookmarks, fall back to the printed table of
    contents on the "Inhalt" page.
    """
    toc = doc.get_toc()
    if not any(level == 1 for level, _title, _page in toc):
        toc = [(1, title, page) for title, page in parse_printed_toc(doc)]
    groups: list[dict] = []
    for level, title, page in toc:
        if level != 1 or page < min_page:
            continue
        if groups and groups[-1]["start"] == page:
            groups[-1]["titles"].append(title)
        else:
            groups.append({"titles": [title], "start": page})

    articles = []
    for i, group in enumerate(groups):
        end = groups[i + 1]["start"] - 1 if i + 1 < len(groups) else doc.page_count
        articles.append({
            "title": group["titles"][0],
            "start": group["start"],
            "end": end,
        })
        articles[-1]["name"] = f"{i + 1:02d}_{slugify(group['titles'][0])}"
    return articles


def split_pdfs(doc: fitz.Document, articles: list[dict], out_dir: str) -> None:
    os.makedirs(out_dir, exist_ok=True)
    for art in articles:
        out = fitz.open()
        out.insert_pdf(doc, from_page=art["start"] - 1, to_page=art["end"] - 1)
        category = art.get("category", "")
        title = art["title"]
        out.set_metadata({
            "title": f"{category}: {title}" if category else title,
            "author": art.get("author", ""),
            "subject": "ft:pedia",
        })
        target = os.path.join(out_dir, art["name"] + ".pdf")
        out.save(target, garbage=3, deflate=True)
        out.close()
        art["pdf"] = target


# ---------------------------------------------------------------------------
# Figure grouping (re-assembling tiled images)
# ---------------------------------------------------------------------------
def find_figures(page: fitz.Page) -> list[dict]:
    """Group the image placements of a page into logical, contiguous figures."""
    placements: list[tuple[int, fitz.Rect]] = []
    for img in page.get_images(full=True):
        for rect in page.get_image_rects(img[0]):
            placements.append((img[0], fitz.Rect(rect)))
    rects = [rect for _xref, rect in placements]
    n = len(rects)
    if n == 0:
        return []

    parent = list(range(n))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for i in range(n):
        a = rects[i]
        for j in range(i + 1, n):
            b = rects[j]
            vertical = (approx(a.x0, b.x0) and approx(a.x1, b.x1)
                        and (approx(a.y1, b.y0) or approx(b.y1, a.y0)))
            horizontal = (approx(a.y0, b.y0) and approx(a.y1, b.y1)
                          and (approx(a.x1, b.x0) or approx(b.x1, a.x0)))
            if vertical or horizontal:
                union(i, j)

    grouped: dict[int, list[fitz.Rect]] = {}
    for i, rect in enumerate(rects):
        grouped.setdefault(find(i), []).append(rect)

    figures = []
    for members in grouped.values():
        union_rect = members[0]
        for part in members[1:]:
            union_rect = union_rect | part
        xrefs = [(xref, rect) for xref, rect in placements if rect in members]
        figures.append({"rect": union_rect, "parts": members, "xrefs": xrefs})
    return figures


def render_flow_figure(doc: fitz.Document, figure: dict, dpi: int,
                       text_rects: list[tuple[float, float, float, float]] | None = None):
    """Render a figure from its image XObjects, without the text drawn on top.

    The source PDF sometimes stores the whole wrapped area as a raster image,
    German text included: the text lines are painted white so that only the
    model remains.
    """
    from PIL import Image, ImageDraw
    import io

    rect = figure["rect"]
    zoom = dpi / 72.0
    width = max(1, int(round(rect.width * zoom)))
    height = max(1, int(round(rect.height * zoom)))
    canvas = Image.new("RGB", (width, height), "white")
    for xref, part in figure.get("xrefs", []):
        info = doc.extract_image(xref)
        if not info:
            continue
        tile = Image.open(io.BytesIO(info["image"])).convert("RGB")
        left = int(round((part.x0 - rect.x0) * zoom))
        top = int(round((part.y0 - rect.y0) * zoom))
        tile_width = max(1, int(round(part.width * zoom)))
        tile_height = max(1, int(round(part.height * zoom)))
        tile = tile.resize((tile_width, tile_height), Image.LANCZOS)
        canvas.paste(tile, (left, top))

    if text_rects:
        draw = ImageDraw.Draw(canvas)
        for x0, y0, x1, y1 in text_rects:
            left = max(0, int(round((x0 - rect.x0) * zoom)) + 1)
            top = max(0, int(round((y0 - rect.y0) * zoom)) - 1)
            right = min(width, int(round((min(x1, rect.x1) - rect.x0) * zoom)) + 2)
            bottom = min(height, int(round((y1 - rect.y0) * zoom)) + 1)
            if right > left and bottom > top:
                draw.rectangle([left, top, right, bottom], fill="white")
    return canvas


def render_figure(page: fitz.Page, rect: fitz.Rect, dpi: int) -> fitz.Pixmap:
    zoom = dpi / 72.0
    return page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), clip=rect, alpha=False)


def flow_profile(boxes: list[tuple[float, float]], rect: fitz.Rect,
                 baselineskip: float = 15.0, margin: float = 2.0) -> list[float]:
    """Return the per-line indent (pt) that keeps text clear of a figure.

    ``boxes`` holds ``(y, x)`` for the source text lines: they describe the
    silhouette the text follows. The indent of each line of the new layout is
    interpolated from them, relative to the figure's left edge.
    """
    if not boxes:
        return [0.0]
    # Several fragments may share a baseline: keep the leftmost one.
    grouped: dict[float, float] = {}
    for y, x in boxes:
        key = round(y, 1)
        grouped[key] = min(grouped.get(key, x), x)
    boxes = sorted(grouped.items())
    lines = max(1, int(rect.height / baselineskip) + 1)
    indents: list[float] = []
    for index in range(lines):
        y = rect.y0 + index * baselineskip + baselineskip / 2
        if y <= boxes[0][0]:
            x = boxes[0][1]
        elif y >= boxes[-1][0]:
            x = boxes[-1][1]
        else:
            x = boxes[-1][1]
            for (y0, x0), (y1, x1) in zip(boxes, boxes[1:]):
                if y0 <= y <= y1:
                    ratio = (y - y0) / (y1 - y0) if y1 > y0 else 0.0
                    x = x0 + ratio * (x1 - x0)
                    break
        indents.append(round(max(0.0, x - rect.x0 + margin), 1))
    # Two lines stay beside the caption, which sits under the figure.
    if indents:
        indents.append(indents[-1])
        indents.append(indents[-1])
    indents.append(0.0)  # below the figure the text is full width again
    return indents


def is_flow_figure(figure: dict, blocks: list[dict], left: float) -> bool:
    """True if the figure starts at the left margin and text runs over it."""
    rect = figure["rect"]
    if rect.x0 > left + 12:
        return False
    if rect.y0 > 130:  # only figures at the top of the text area (prototype)
        return False
    for block in blocks:
        if block["type"] != 0:
            continue
        other = fitz.Rect(block["bbox"])
        overlap_w = min(other.x1, rect.x1) - max(other.x0, rect.x0)
        overlap_h = min(other.y1, rect.y1) - max(other.y0, rect.y0)
        if overlap_w <= 0 or overlap_h <= 0:
            continue
        if overlap_w * overlap_h > 0.10 * other.get_area():
            return True
    return False



# ---------------------------------------------------------------------------
# Math (CambriaMath) reconstruction to LaTeX
# ---------------------------------------------------------------------------
MATH_FONT = "Math"
RADICAL_CHARS = "\u0da5\u221a"  # CambriaMath radical glyph, plain sqrt sign
_MATH_INDICATOR = re.compile(r"[0-9=+\-−∙<>≈≤≥√()^]")
_EQ_NUMBER = re.compile(r"\(\d{1,3}[a-z]?\)")
_GREEK = {"𝛽": "\\beta", "𝛾": "\\gamma", "𝛼": "\\alpha", "𝛿": "\\delta",
          "𝜃": "\\theta", "𝜔": "\\omega", "𝜋": "\\pi", "𝜇": "\\mu"}
# Large delimiter glyphs from CambriaMath that map to stray code points.
_DELIMS = {"\u0d6c": "\\left(", "\u0d70": "\\right)"}


def _math_char(char: str) -> str:
    if char in _DELIMS:
        return _DELIMS[char]
    code = ord(char)
    if 0x1D44E <= code <= 0x1D467:              # mathematical italic a..z
        return chr(ord("a") + code - 0x1D44E)
    if 0x1D434 <= code <= 0x1D44D:              # mathematical italic A..Z
        return chr(ord("A") + code - 0x1D434)
    if code == 0x210E:                          # Planck h
        return "h"
    return _GREEK.get(char, char)


def _math_text(text: str) -> str:
    # Function names first, while Greek/italic chars are still single code
    # points (so "ωtan" is not blocked by the letters of a later "\omega").
    for name in ("arccos", "arcsin", "arctan", "cos", "sin", "tan", "cot", "log"):
        text = re.sub(r"(?<![A-Za-z\\])" + name + r"(?![A-Za-z])",
                      "\\\\" + name + " ", text)
    out = "".join(_math_char(c) for c in text)
    out = (out.replace("∙", "\\cdot ").replace("−", "-").replace("·", "\\cdot ")
           .replace("≈", "\\approx ").replace("≤", "\\le ").replace("≥", "\\ge ")
           .replace("°", "^{\\circ}"))
    for sup, value in (("⁰", "0"), ("¹", "1"), ("²", "2"), ("³", "3"),
                       ("⁴", "4"), ("⁵", "5"), ("⁶", "6"), ("⁷", "7"),
                       ("⁸", "8"), ("⁹", "9")):
        out = out.replace(sup, f"^{{{value}}}")
    return out


def is_math_block(block: dict) -> bool:
    """True for a block that is essentially a maths expression.

    The equation number (e.g. "(9)") is usually set in the body font, so it is
    ignored when checking that the remaining spans all use the maths font.
    """
    spans = [s for line in block["lines"] for s in line["spans"] if s["text"].strip()]
    if not spans:
        return False
    core = [s for s in spans if not _EQ_NUMBER.fullmatch(s["text"].strip())]
    if not core or not all(MATH_FONT in s["font"] for s in core):
        return False
    text = "".join(s["text"] for s in core)
    return bool(_MATH_INDICATOR.search(text)) or any(c in text for c in RADICAL_CHARS)


def _split_span_at_x(span: dict, end_x: float) -> tuple[dict | None, dict | None]:
    """Split a span whose bounding box straddles ``end_x`` (approx. by width)."""
    x0, y0, x1, y1 = span["bbox"]
    if x1 <= end_x:
        return span, None
    if x0 >= end_x:
        return None, span
    text = span["text"]
    ratio = (end_x - x0) / max(x1 - x0, 1e-6)
    index = min(max(round(len(text) * ratio), 1), len(text) - 1)
    for offset in range(0, 4):
        for candidate in (index - offset, index + offset):
            if 0 < candidate < len(text) and text[candidate] == " ":
                index = candidate
                break
        else:
            continue
        break

    def piece(value: str, left: float, right: float) -> dict | None:
        if not value.strip():
            return None
        clone = dict(span)
        clone["text"] = value
        clone["bbox"] = (left, y0, right, y1)
        return clone

    return piece(text[:index], x0, end_x), piece(text[index:], end_x, x1)


def render_math(spans: list[dict], sqrt_end: dict | None = None) -> str:
    """Render a list of spans as a LaTeX fragment (super/subscripts, roots)."""
    spans = [s for s in spans if s["text"].strip()]
    if not spans:
        return ""
    sqrt_end = sqrt_end or {}
    base = max(s["size"] for s in spans)
    centres = [(s["bbox"][1] + s["bbox"][3]) / 2 for s in spans
               if s["size"] >= base - 1.5]
    base_y = sum(centres) / len(centres) if centres else 0
    parts: list[str] = []
    index = 0
    while index < len(spans):
        span = spans[index]
        raw = span["text"]
        if any(c in raw for c in RADICAL_CHARS):
            end_x = sqrt_end.get(id(span))
            if end_x is not None:
                radicand = []
                j = index + 1
                while j < len(spans):
                    candidate = spans[j]
                    cx0 = candidate["bbox"][0]
                    cx1 = candidate["bbox"][2]
                    if cx1 <= end_x + 4:
                        radicand.append(candidate)
                        j += 1
                        continue
                    if cx0 < end_x + 4:  # straddles the end of the vinculum
                        inside, outside = _split_span_at_x(candidate, end_x)
                        if inside:
                            radicand.append(inside)
                        if outside:
                            spans = spans[:j] + [outside] + spans[j + 1:]
                    break
                parts.append("\\sqrt{" + render_math(radicand, sqrt_end) + "}")
                index = j
                continue
            # No vinculum: wrap the next token as radicand.
            if index + 1 < len(spans):
                parts.append("\\sqrt{" + render_math([spans[index + 1]],
                                                      sqrt_end) + "}")
                index += 2
            else:
                parts.append("\\sqrt{}")
                index += 1
            continue
        if span["size"] < base - 1.5:
            centre = (span["bbox"][1] + span["bbox"][3]) / 2
            mark = "^" if centre < base_y else "_"
            parts.append(f"{mark}{{{_math_text(raw.strip())}}}")
        else:
            parts.append(_math_text(raw))
        index += 1
    return re.sub(r"\s+", " ", "".join(parts)).strip()


def extract_math(page: fitz.Page, drawings: list,
                 blocks: list[dict]) -> list[dict]:
    """Build LaTeX items from maths blocks, merging fractions (bar + two lines)."""
    lines: list[dict] = []
    for block in blocks:
        for line in block["lines"]:
            spans = [s for s in line["spans"]
                     if s["text"].strip()
                     and not _EQ_NUMBER.fullmatch(s["text"].strip())]
            if spans:
                lines.append({"bbox": fitz.Rect(line["bbox"]), "spans": spans})

    def centre_x(span: dict) -> float:
        return (span["bbox"][0] + span["bbox"][2]) / 2

    def centre_y(span: dict) -> float:
        return (span["bbox"][1] + span["bbox"][3]) / 2

    all_spans = [s for line in lines for s in line["spans"]]

    # Radical signs carry a vinculum (thin horizontal rule) that tells where
    # the radicand ends; collect it and keep those rules out of the fraction
    # detection below.
    sqrt_end: dict[int, float] = {}
    radical_bars: set[tuple] = set()
    for span in all_spans:
        if not any(c in span["text"] for c in RADICAL_CHARS):
            continue
        best = None
        for drawing in drawings:
            rect = drawing["rect"]
            if (rect.height < 2.5 and rect.width > 2
                    and abs(rect.x0 - span["bbox"][2]) < 5
                    and abs(rect.y0 - span["bbox"][1]) < 8):
                if best is None or rect.x1 > best.x1:
                    best = rect
        if best is not None:
            sqrt_end[id(span)] = best.x1
            radical_bars.add((round(best.x0, 1), round(best.y0, 1),
                              round(best.x1, 1)))

    bars = [fitz.Rect(d["rect"]) for d in drawings
            if d["rect"].height < 2.5 and 4 < d["rect"].width < 260
            and (round(d["rect"].x0, 1), round(d["rect"].y0, 1),
                 round(d["rect"].x1, 1)) not in radical_bars]
    bars.sort(key=lambda r: (round(r.y0), r.x0))
    items: list[dict] = []
    consumed: set[int] = set()

    def strip_operators(spans: list[dict]) -> list[dict]:
        cleaned = []
        for position, span in enumerate(spans):
            text = span["text"]
            if position == 0:  # only drop a leading operator at the very start
                text = text.lstrip("∙·⋅×")
            if text.strip():
                clone = dict(span)
                clone["text"] = text
                cleaned.append(clone)
        return cleaned

    for bar in bars:
        y_mid = (bar.y0 + bar.y1) / 2
        near = [s for s in all_spans if id(s) not in consumed
                and bar.y0 - 18 <= centre_y(s) <= bar.y1 + 14]
        prefix = [s for s in near if centre_x(s) < bar.x0 - 1]
        numerator = [s for s in near if bar.x0 - 1 <= centre_x(s) <= bar.x1 + 2
                     and centre_y(s) < y_mid]
        denominator = [s for s in near if bar.x0 - 1 <= centre_x(s) <= bar.x1 + 2
                       and centre_y(s) >= y_mid]
        if not strip_operators(numerator) or not strip_operators(denominator):
            continue
        for group in (prefix, numerator, denominator):
            group.sort(key=centre_x)
        consumed.update(id(s) for s in prefix + numerator + denominator)
        numerator = strip_operators(numerator)
        denominator = strip_operators(denominator)
        rect = fitz.Rect(min(s["bbox"][0] for s in numerator + denominator),
                         min(s["bbox"][1] for s in numerator + denominator),
                         max(s["bbox"][2] for s in numerator + denominator),
                         max(s["bbox"][3] for s in numerator + denominator))
        items.append({"kind": "math", "rect": rect,
                      "latex": (render_math(prefix, sqrt_end)
                                + f"\\frac{{{render_math(numerator, sqrt_end)}}}"
                                  f"{{{render_math(denominator, sqrt_end)}}}")})

    for line in lines:
        remaining = [s for s in line["spans"] if id(s) not in consumed]
        if not remaining:
            continue
        text = "".join(s["text"] for s in remaining)
        if not _MATH_INDICATOR.search(text):
            continue
        latex = render_math(remaining, sqrt_end)
        if latex:
            items.append({"kind": "math", "rect": line["bbox"], "latex": latex})
    return merge_math_items(items)


def merge_math_items(items: list[dict]) -> list[dict]:
    """Merge maths fragments that share a baseline (same formula line)."""
    def centre_y(item: dict) -> float:
        return (item["rect"].y0 + item["rect"].y1) / 2

    items.sort(key=lambda it: (round(centre_y(it) / 4), it["rect"].x0))
    merged: list[dict] = []
    for item in items:
        if merged:
            prev = merged[-1]
            same_line = abs(centre_y(prev) - centre_y(item)) < 11
            close = item["rect"].x0 - prev["rect"].x1 < 25
            if same_line and close:
                prev["latex"] = f"{prev['latex']} {item['latex']}".strip()
                prev["rect"] = prev["rect"] | item["rect"]
                continue
        merged.append({"kind": "math", "rect": item["rect"],
                       "latex": item["latex"]})
    return merged


def attach_equation_labels(items: list[dict], page_blocks: list[dict]) -> list[dict]:
    """Attach equation numbers "(n)" to their formula using LaTeX ``\\tag{n}``.

    Labels that sit to the right of a formula on the same line are turned into
    ``\\tag{n}``; the corresponding standalone "(n)" text items are removed.
    """
    labels: list[tuple[fitz.Rect, str]] = []
    for block in page_blocks:
        if block["type"] != 0:
            continue
        for line in block["lines"]:
            for span in line["spans"]:
                if _EQ_NUMBER.fullmatch(span["text"].strip()):
                    labels.append((fitz.Rect(span["bbox"]), span["text"].strip()))

    attached: list[fitz.Rect] = []
    for rect, text in labels:
        centre = (rect.y0 + rect.y1) / 2
        best, best_dy = None, 1e9
        for item in items:
            if item.get("kind") != "math" or "\\tag{" in item["latex"]:
                continue
            r = item["rect"]
            dy = abs(centre - (r.y0 + r.y1) / 2)
            if dy <= 12 and rect.x0 >= r.x1 - 6 and dy < best_dy:
                best, best_dy = item, dy
        if best is not None:
            number = text.strip("()")
            best["latex"] = f"{best['latex']} \\tag{{{number}}}"
            best["rect"] = best["rect"] | rect
            attached.append(rect)

    if not attached:
        return items

    def is_attached_label(item: dict) -> bool:
        if item.get("kind") != "text" or not _EQ_NUMBER.fullmatch(item["text"].strip()):
            return False
        r = item["rect"]
        return any(abs(r.x0 - a.x0) < 4 and abs(r.y0 - a.y0) < 4 for a in attached)

    return [it for it in items if not is_attached_label(it)]


# Maths OCR (pix2tex / LaTeX-OCR) used on the detected formula regions.
_MATH_ENGINE = "heuristic"
_LATEX_OCR = None
# pix2tex sometimes hallucinates on dense/nested formulas; such results are
# rejected in favour of the geometric reconstruction.
_OCR_DENYLIST = ("\\mathcal", "\\underline", "\\I", "\\l_", "\\boldsymbol")


def set_math_engine(name: str) -> str:
    """Select the maths engine: 'heuristic', 'pix2tex' or 'auto'."""
    global _MATH_ENGINE
    name = (name or "heuristic").lower()
    if name == "auto":
        import importlib.util
        name = "pix2tex" if importlib.util.find_spec("pix2tex") else "heuristic"
    if name not in ("heuristic", "pix2tex"):
        raise ValueError(f"unknown maths engine: {name}")
    _MATH_ENGINE = name
    return name


def ocr_math(page: fitz.Page, rect: fitz.Rect, dpi: int = 300) -> str | None:
    """Run LaTeX-OCR on a formula region and return LaTeX (or None)."""
    global _LATEX_OCR
    os.environ.setdefault("NO_ALBUMENTATIONS_UPDATE", "1")
    if _LATEX_OCR is None:
        from pix2tex.cli import LatexOCR
        _LATEX_OCR = LatexOCR()
    pad = 3.0
    clip = fitz.Rect(rect.x0 - pad, rect.y0 - pad,
                     rect.x1 + pad, rect.y1 + pad) & page.rect
    pix = page.get_pixmap(matrix=fitz.Matrix(dpi / 72, dpi / 72), clip=clip)
    from PIL import Image
    image = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
    guess = _LATEX_OCR(image).strip()
    if not guess or len(guess) < 3:
        return None
    if any(bad in guess for bad in _OCR_DENYLIST):
        return None
    return guess


# ---------------------------------------------------------------------------
# Content extraction
# ---------------------------------------------------------------------------
def page_links(page: fitz.Page) -> list[tuple[fitz.Rect, str]]:
    """Return the external (URI) hyperlinks of a page as (rect, uri) pairs."""
    links = []
    for link in page.get_links():
        if link.get("kind") == 2 and link.get("uri"):
            links.append((fitz.Rect(link["from"]), link["uri"]))
    return links


def link_for_span(rect: fitz.Rect, links: list[tuple[fitz.Rect, str]]) -> str | None:
    """Return the URI covering ``rect`` (largest overlap), if any."""
    best_uri, best_area = None, 0.0
    span_area = max(rect.width, 0) * max(rect.height, 0) or 1.0
    for link_rect, uri in links:
        overlap = rect & link_rect
        if overlap.is_empty:
            continue
        area = max(overlap.width, 0) * max(overlap.height, 0)
        center_inside = link_rect.contains(fitz.Point((rect.x0 + rect.x1) / 2,
                                                      (rect.y0 + rect.y1) / 2))
        if (area > 0.45 * span_area or center_inside) and area > best_area:
            best_uri, best_area = uri, area
    return best_uri


def markdown_link(text: str, uri: str) -> str:
    """Wrap ``text`` in a Markdown link, keeping the original spacing."""
    stripped = text.strip()
    if not stripped:
        return text
    lead = text[:len(text) - len(text.lstrip())]
    trail = text[len(text.rstrip()):]
    return f"{lead}[{stripped}]({uri}){trail}"


def _wrap_marker(parts: list[str], marker: str) -> str:
    """Wrap a run of spans in a Markdown marker, keeping the spacing."""
    joined = "".join(parts)
    stripped = joined.strip()
    if not stripped:
        return joined
    lead = joined[:len(joined) - len(joined.lstrip())]
    trail = joined[len(joined.rstrip()):]
    return f"{lead}{marker}{stripped}{marker}{trail}"


# Characters used as bullet points in the magazine (Symbol font included).
BULLETS = "\uf0b7\u2022\u25aa\u25e6\u2023\u00b7\u25cf\u25a0"
ORDERED_RE = re.compile(r"^(\d{1,2})[.)]\s+\S")


def _looks_like_code(line: str) -> bool:
    """True if a code line starts a statement instead of continuing a comment."""
    text = line.strip()
    if not text:
        return False
    if text.startswith(("#", "//", "/*", "*", "}", "{")):
        return True
    if any(token in text for token in (";", "=", "{", "}")):
        return True
    if re.match(r"^[A-Za-z_][A-Za-z0-9_.]*\s*\(", text):
        return True
    if re.match(r"^(?:if|for|while|switch|case|else|return|void|int|char"
                r"|float|double|long|unsigned|const|static|struct|typedef"
                r"|class|public|private|def|import|from|print|echo|end"
                r"|begin|function|var|let)\b", text):
        return True
    return False


def _has_comment(line: str) -> bool:
    """True if the line contains a ``//`` comment (and not a URL scheme)."""
    return re.search(r"(?:^|\s)//", line) is not None


def rejoin_code_lines(code: str) -> str:
    """Stitch back comment lines wrapped by the narrow PDF column.

    In the magazine a long ``//`` comment is wrapped onto the next line; the
    continuation has no statement marker, so it is appended to the comment.
    """
    lines: list[str] = []
    for raw in code.split("\n"):
        line = raw.rstrip()
        if (lines and _has_comment(lines[-1]) and line.strip()
                and not _looks_like_code(line)):
            lines[-1] = lines[-1].rstrip() + " " + line.strip()
        else:
            lines.append(line)
    return "\n".join(lines)


def _segment_runs(records: list[dict]) -> list[dict]:
    """Group records into code runs, list items and prose runs.

    A bullet starts a list item; the following prose lines belong to it until
    the next bullet (wrapped list items) or a code line.
    """
    runs: list[dict] = []
    for record in records:
        if record["code"]:
            if runs and runs[-1]["kind"] == "code":
                runs[-1]["records"].append(record)
            else:
                runs.append({"kind": "code", "records": [record]})
        elif record["bullet"] or record["ordered"]:
            # Every bullet / numbered marker starts a new list item.
            runs.append({"kind": "list", "records": [record]})
        elif runs and runs[-1]["kind"] == "list":
            runs[-1]["records"].append(record)  # continuation of a list item
        elif runs and runs[-1]["kind"] == "text":
            runs[-1]["records"].append(record)
        else:
            runs.append({"kind": "text", "records": [record]})
    return runs


def find_footnote_top(page: fitz.Page, drawings: list) -> float | None:
    """Return the y of the short rule that separates footnotes, if any."""
    top = None
    for drawing in drawings:
        rect = drawing["rect"]
        if (rect.height < 2 and 100 < rect.width < 220
                and rect.x0 < page.rect.width * 0.5):
            top = rect.y1 if top is None else max(top, rect.y1)
    return top


def has_footnote_marker(page: fitz.Page, footnote_top: float) -> bool:
    """True if a numbered footnote block exists below the separator rule."""
    for block in page.get_text("dict")["blocks"]:
        if block["type"] != 0 or block["bbox"][1] < footnote_top - 2:
            continue
        spans = [s for s in block["lines"][0]["spans"] if s["text"].strip()]
        if (spans and spans[0]["size"] <= 9
                and re.fullmatch(r"\d{1,2}", spans[0]["text"].strip())):
            return True
    return False


def flow_figure_for(block: dict, flow_figures: list[dict]) -> int | None:
    """Return the id of the flow figure a text block belongs to, if any."""
    rect = fitz.Rect(block["bbox"])
    size = max((s["size"] for line in block["lines"]
                for s in line["spans"] if s["text"].strip()), default=0)
    if size > 13:  # a heading is not part of the wrapped paragraph
        return None
    for figure in flow_figures:
        other = figure["rect"]
        overlap_w = min(rect.x1, other.x1) - max(rect.x0, other.x0)
        overlap_h = min(rect.y1, other.y1) - max(rect.y0, other.y0)
        if overlap_w > 0 and overlap_h > 0:
            return id(figure)
        if (other.x0 <= rect.x0 <= other.x1 + 12
                and other.y0 - 2 <= rect.y0 and rect.y1 <= other.y1 + 2):
            return id(figure)
    return None


def page_items(page: fitz.Page) -> list[dict]:
    """Return text, code, lists, footnotes, figures and tables of a page."""
    figures = find_figures(page)
    links = page_links(page)
    drawings = page.get_drawings()
    footnote_top = find_footnote_top(page, drawings)
    # A short rule may be a fraction bar or a decorative line; only treat it as
    # a footnote separator when a numbered note actually follows it.
    if footnote_top is not None and not has_footnote_marker(page, footnote_top):
        footnote_top = None
    tables = []
    # Tables are rare and only occur on pages with many drawn grid lines.
    if len(drawings) > 50:
        try:
            with contextlib.redirect_stderr(io.StringIO()):
                found = page.find_tables()
        except Exception:
            found = None
        if found:
            for table in found.tables:
                info = extract_table(page, fitz.Rect(table.bbox))
                if info and len(info["rows"]) >= 2:
                    tables.append({
                        "kind": "table", "rect": info["rect"],
                        "markdown": table_to_markdown(info["rows"],
                                                      info["columns"]),
                    })
    items: list[dict] = []
    footnote_blocks: list[dict] = []

    page_blocks = page.get_text("dict")["blocks"]
    math_ids = {i for i, b in enumerate(page_blocks)
                if b["type"] == 0 and is_math_block(b)}
    math_items = (extract_math(page, drawings, [page_blocks[i] for i in math_ids])
                  if math_ids else [])

    # Figures whose left edge is on the margin and over which text is set: the
    # text follows the model's silhouette and must be laid out as one block.
    text_left = min((b["bbox"][0] for b in page_blocks if b["type"] == 0),
                    default=0.0)
    flow_figures = [fig for fig in figures
                    if is_flow_figure(fig, page_blocks, text_left)]
    flow_ids = {id(fig) for fig in flow_figures}
    flow_records: dict[int, list[dict]] = {id(fig): [] for fig in flow_figures}

    last_ordered_no = 0  # to accept numbered lists only as 1, 2, 3, ...

    for index, block in enumerate(page_blocks):
        if block["type"] != 0 or index in math_ids:
            continue
        x0, y0, x1, y1 = block["bbox"]
        if y1 < TOP_MARGIN or y0 > BOTTOM_MARGIN:
            continue
        center = fitz.Point((x0 + x1) / 2, (y0 + y1) / 2)
        if any(t["rect"].contains(center) for t in tables):
            continue
        block_size = max((s["size"] for line in block["lines"]
                          for s in line["spans"] if s["text"].strip()), default=0)
        is_footnote = (footnote_top is not None and y0 >= footnote_top - 2
                       and block_size <= 10.5)

        records: list[dict] = []
        for line in block["lines"]:
            spans = [s for s in line["spans"] if s["text"].strip()]
            if not spans:
                continue
            raw_line = "".join(s["text"] for s in line["spans"])
            if all(is_code_font(s["font"]) for s in spans):
                records.append({
                    "code": True, "bullet": False, "ordered": False,
                    "bbox": fitz.Rect(line["bbox"]),
                    "raw": raw_line,
                })
                continue

            # A line that is entirely italic (caption, standfirst) or entirely
            # bold-italic (subtitle) is not wrapped with inline markers.
            all_italic = all("Italic" in s["font"] for s in spans)
            bullet = raw_line.strip()[:1] in BULLETS

            parts: list[str] = []
            fonts: list[str] = []
            line_size = 0.0
            line_bold = line_italic = False
            current_kind = None
            buffer: list[str] = []

            def flush_run() -> None:
                if current_kind == "code":
                    parts.append(_wrap_marker(buffer, "`"))
                elif current_kind == "bi":
                    parts.append(_wrap_marker(buffer, "***"))
                elif current_kind == "bold":
                    parts.append(_wrap_marker(buffer, "**"))
                elif current_kind == "italic":
                    parts.append(_wrap_marker(buffer, "*"))
                else:
                    parts.append("".join(buffer))

            for span in line["spans"]:
                is_code = is_code_font(span["font"])
                if (not is_code and not is_footnote and footnote_top is not None
                        and span["size"] <= 9
                        and re.fullmatch(r"\d{1,2}", span["text"].strip())):
                    # Superscript footnote reference in the body text. Only on
                    # pages that actually have a footnote zone, so that maths
                    # exponents (also small digits) are not mistaken for notes.
                    if current_kind is not None:
                        flush_run()
                    current_kind, buffer = "plain", []
                    buffer.append(f"[[FN:{span['text'].strip()}]]")
                    continue
                is_bold = not is_code and "Bold" in span["font"]
                is_italic = (not is_code and "Italic" in span["font"]
                             and not all_italic)
                if is_code:
                    kind = "code"
                elif is_bold and is_italic:
                    kind = "bi"
                elif is_bold:
                    kind = "bold"
                elif is_italic:
                    kind = "italic"
                else:
                    kind = "plain"
                span_text = span["text"]
                if not is_code:
                    uri = link_for_span(fitz.Rect(span["bbox"]), links)
                    if uri:
                        span_text = markdown_link(span_text, uri)
                    fonts.append(span["font"])
                    line_size = max(line_size, span["size"])
                    line_bold = line_bold or "Bold" in span["font"]
                    line_italic = line_italic or "Italic" in span["font"]
                if kind != current_kind:
                    if current_kind is not None:
                        flush_run()
                    current_kind, buffer = kind, []
                buffer.append(span_text)
            if current_kind is not None:
                flush_run()
            line_text = "".join(parts)
            ordered = False
            match = ORDERED_RE.match(line_text)
            if match and int(match.group(1)) in (1, last_ordered_no + 1):
                # Only treat "N." as a list marker when it fits a 1,2,3...
                # sequence, so that stray references like "15)" are ignored.
                ordered = True
                last_ordered_no = int(match.group(1))
            records.append({
                "code": False, "bullet": bullet, "ordered": ordered,
                "bbox": fitz.Rect(line["bbox"]),
                "text": line_text, "size": line_size,
                "bold": line_bold, "italic": line_italic,
                "font": Counter(fonts).most_common(1)[0][0] if fonts else "",
            })

        if is_footnote:
            first_spans = [s for s in block["lines"][0]["spans"] if s["text"].strip()]
            marker = None
            if (first_spans and first_spans[0]["size"] <= 9
                    and re.fullmatch(r"\d{1,2}", first_spans[0]["text"].strip())):
                marker = first_spans[0]["text"].strip()
            text_lines = [r.get("text", r.get("raw", "")) for r in records]
            if marker and text_lines:
                text_lines[0] = re.sub(r"^\s*" + re.escape(marker) + r"\s*", "",
                                       text_lines[0], count=1)
            footnote_blocks.append({
                "number": marker, "y0": y0, "x0": x0,
                "rect": fitz.Rect(x0, y0, x1, y1),
                "text": join_lines([t for t in text_lines if t.strip()]),
            })
            continue

        flow_id = flow_figure_for(block, flow_figures)
        if flow_id is not None and records:
            flow_records[flow_id].extend(records)
            continue

        for run in _segment_runs(records):
            group = run["records"]
            rect = group[0]["bbox"]
            for record in group[1:]:
                rect = rect | record["bbox"]

            if run["kind"] == "code":
                code = rejoin_code_lines(
                    "\n".join(r["raw"].rstrip() for r in group))
                if code.strip():
                    items.append({"kind": "code", "rect": rect, "text": code})
                continue

            if run["kind"] == "list":
                if group[0].get("ordered"):
                    text = join_lines([r["text"] for r in group])
                else:
                    first = group[0]["text"].lstrip(BULLETS).lstrip()
                    lines = ([first] if first else []) + [r["text"] for r in group[1:]]
                    text = "- " + join_lines([l for l in lines if l.strip()]).strip()
                if text.strip():
                    items.append({"kind": "list", "rect": rect, "text": text.strip()})
                continue

            text = join_lines([r["text"] for r in group])
            if not text:
                continue
            items.append({
                "kind": "text", "rect": rect, "text": text,
                "size": max(r["size"] for r in group),
                "bold": any(r["bold"] for r in group),
                "italic": any(r["italic"] for r in group),
                "font": Counter(r["font"] for r in group if r["font"])
                        .most_common(1)[0][0] if any(r["font"] for r in group) else "",
                "lines": [{"text": r["text"], "size": r["size"],
                           "bold": r["bold"], "italic": r["italic"]}
                          for r in group],
            })

    for figure in figures:
        if id(figure) in flow_ids:
            continue
        items.append({"kind": "figure", "rect": figure["rect"],
                      "parts": figure["parts"]})

    for figure in flow_figures:
        records = flow_records[id(figure)]
        if not records:
            continue
        records.sort(key=lambda r: (round(r["bbox"].y0, 1), r["bbox"].x0))
        text = merge_emphasis(join_lines([r["text"] for r in records]))
        if not text:
            continue
        items.append({
            "kind": "flow", "rect": figure["rect"], "text": text,
            "figure_rect": figure["rect"], "figure_parts": figure["parts"],
            "xrefs": figure["xrefs"],
            "size": max(r["size"] for r in records),
            "bold": any(r["bold"] for r in records),
            "italic": any(r["italic"] for r in records),
            "font": Counter(r["font"] for r in records if r["font"])
                    .most_common(1)[0][0] if any(r["font"] for r in records) else "",
            "lines": [{"text": r["text"], "size": r["size"],
                       "bold": r["bold"], "italic": r["italic"]}
                      for r in records],
            "line_boxes": [(r["bbox"].y0, r["bbox"].x0) for r in records],
            "line_rects": [(r["bbox"].x0, r["bbox"].y0,
                            r["bbox"].x1, r["bbox"].y1) for r in records],
        })

    items.extend(tables)
    items.extend(math_items)
    items = attach_equation_labels(items, page_blocks)

    # Assemble footnote blocks in reading order (left column, then right):
    # a marked block starts a note, the following unmarked block(s) continue it.
    current = None
    for block in sorted(footnote_blocks,
                        key=lambda f: (0 if f["x0"] < page.rect.width / 2 else 1,
                                       f["y0"])):
        if block["number"] is not None:
            if current:
                items.append(current)
            current = {"kind": "footnote", "number": block["number"],
                       "text": block["text"], "rect": block["rect"]}
        elif current:
            current["text"] = join_lines([current["text"], block["text"]])
    if current:
        items.append(current)

    # Drop markers that do not match an actual footnote on the page: revert
    # them to the plain digit (e.g. a maths exponent such as a^2).
    defined = {block["number"] for block in footnote_blocks if block["number"]}
    for item in items:
        if item.get("kind") in ("text", "list") and "[[FN:" in item["text"]:
            item["text"] = re.sub(
                r"\[\[FN:(\d+)\]\]",
                lambda m: m.group(0) if m.group(1) in defined else m.group(1),
                item["text"])

    attach_captions(items)
    return [it for it in items if not it.get("_caption")]


CAPTION_RE = re.compile(
    r"^\s*(Abb\.|Bild|Fig\.|Tab\.|Tabelle|Foto|Quelle)(?=\s|:|\d|$)")


def is_caption(item: dict) -> bool:
    if item["kind"] != "text":
        return False
    return bool(CAPTION_RE.match(item["text"])) or (
        item["italic"] and item["size"] <= 11.5)


def attach_captions(items: list[dict]) -> None:
    """Attach a caption sitting under a figure/table to that host."""
    hosts = [it for it in items if it["kind"] in ("figure", "table", "flow")]
    for item in items:
        if item["kind"] != "text" or not is_caption(item):
            continue
        caption = item["rect"]
        best, best_gap = None, 1e9
        for host in hosts:
            rect = host["rect"]
            if caption.x1 < rect.x0 - 5 or caption.x0 > rect.x1 + 5:
                continue
            gap = caption.y0 - rect.y1
            if -5 <= gap <= 60 and gap < best_gap:
                best, best_gap = host, gap
        if best is not None:
            best.setdefault("captions", []).append(item)
            item["_caption"] = True


def _group_rows(words: list) -> list[dict]:
    """Group words into visual rows (clustered by their vertical centre)."""
    rows: list[dict] = []
    for word in sorted(words, key=lambda w: (w[1], w[0])):
        y_center = (word[1] + word[3]) / 2
        for row in rows:
            if abs(row["y"] - y_center) <= 4:
                row["words"].append(word)
                break
        else:
            rows.append({"y": y_center, "words": [word]})
    rows.sort(key=lambda r: r["y"])
    return rows


def extract_table(page: fitz.Page, rect: fitz.Rect) -> dict | None:
    """Reconstruct a table that has no reliable grid lines.

    Words are grouped into rows and the columns are derived from the
    horizontal whitespace gaps between words; this copes with merged header
    cells (e.g. "TOP Oktave") that a geometric table finder mis-splits.
    """
    words = page.get_text("words", clip=rect)
    if not words:
        return None

    data_rows, caption_rows = [], []
    for group in _group_rows(words):
        text = " ".join(w[4] for w in sorted(group["words"], key=lambda w: w[0]))
        (caption_rows if CAPTION_RE.match(text.strip()) else data_rows).append(
            group["words"])

    data_words = [w for group in data_rows for w in group]
    if not data_words:
        return None

    intervals = sorted((w[0], w[2]) for w in data_words)
    columns: list[list[float]] = []
    for x0, x1 in intervals:
        if columns and x0 - columns[-1][1] <= 6:
            columns[-1][1] = max(columns[-1][1], x1)
        else:
            columns.append([x0, x1])

    def column_of(x: float) -> int:
        best, best_dist = 0, 1e9
        for i, (x0, x1) in enumerate(columns):
            dist = 0.0 if x0 <= x <= x1 else min(abs(x - x0), abs(x - x1))
            if dist < best_dist:
                best, best_dist = i, dist
        return best

    rows = []
    for group in data_rows:
        cells = [""] * len(columns)
        for word in sorted(group, key=lambda w: w[0]):
            index = column_of(word[0])
            cells[index] = (cells[index] + " " + word[4]).strip()
        rows.append(cells)

    table_rect = fitz.Rect(
        min(w[0] for w in data_words), min(w[1] for w in data_words),
        max(w[2] for w in data_words), max(w[3] for w in data_words))
    return {"rows": rows, "columns": len(columns), "rect": table_rect}


def table_to_markdown(rows: list[list[str]], columns: int) -> str:
    def line(cells: list[str]) -> str:
        padded = cells + [""] * (columns - len(cells))
        return "| " + " | ".join((c or "").replace("|", "\\|")
                                 for c in padded) + " |"

    output = [line(rows[0]), "| " + " | ".join("---" for _ in range(columns)) + " |"]
    output.extend(line(cells) for cells in rows[1:])
    return "\n".join(output)


def order_items(items: list[dict], mid_x: float) -> list[dict]:
    """Order items in two-column reading order.

    Items that really span the whole text width (headlines, full-width
    figures) act as separators; inside each band all left-column items are read
    top-to-bottom and then all right-column items.
    """
    text_items = [it for it in items if it["kind"] == "text"]
    if text_items:
        content_left = min(it["rect"].x0 for it in text_items)
        content_right = max(it["rect"].x1 for it in text_items)
    else:
        content_left, content_right = 0.0, 2.0 * mid_x

    def is_full(item: dict) -> bool:
        rect = item["rect"]
        return (rect.x0 < content_left + COLUMN_GAP
                and rect.x1 > content_right - COLUMN_GAP)

    def column(item: dict) -> int:
        rect = item["rect"]
        return 0 if (rect.x0 + rect.x1) / 2.0 < mid_x else 1

    fulls = sorted((it for it in items if is_full(it)),
                   key=lambda it: it["rect"].y0)
    rest = [it for it in items if not is_full(it)]

    ordered: list[dict] = []
    prev_y = -1e9
    for full in fulls:
        band = [it for it in rest if prev_y <= it["rect"].y0 < full["rect"].y0]
        band.sort(key=lambda it: (column(it), it["rect"].y0))
        ordered.extend(band)
        ordered.append(full)
        prev_y = full["rect"].y0
    band = [it for it in rest if it["rect"].y0 >= prev_y]
    band.sort(key=lambda it: (column(it), it["rect"].y0))
    ordered.extend(band)
    return ordered


def body_font_size(pages: list[tuple]) -> float:
    sizes: list[float] = []
    for _, _, items in pages:
        sizes.extend(it["size"] for it in items if it["kind"] == "text")
    if not sizes:
        return 12.0
    return Counter(round(s, 1) for s in sizes).most_common(1)[0][0]


def detect_metadata(doc: fitz.Document, article: dict) -> tuple[str, str]:
    """Return the (category, author) shown on the first page of an article.

    The category is the small non-bold line inside the title block; the author
    is the short sans-serif block sitting between the title and the italic
    standfirst. Either value is empty when it cannot be found.
    """
    page = doc[article["start"] - 1]
    items = page_items(page)
    target = title_key(article["title"])
    page_height = page.rect.height

    title_item = None
    for item in items:
        if (item["kind"] == "text" and item["size"] >= 18 and item["bold"]
                and target and target in title_key(item["text"])):
            title_item = item
            break

    category = ""
    title_bottom = 0.0
    if title_item:
        title_bottom = title_item["rect"].y1
        title_size = title_item["size"]
        parts = [line["text"].strip() for line in title_item["lines"]
                 if line["size"] < title_size - 3 and line["text"].strip()]
        category = " ".join(parts).strip()
        if not category:
            # The category may have been split into its own block (different
            # font weight than the title): look for a short non-bold sans-serif
            # line sitting just above the title, left aligned with it.
            candidates = []
            for item in items:
                if item is title_item or item["kind"] != "text":
                    continue
                if item["bold"] or "Arial" not in item.get("font", ""):
                    continue
                if item["size"] >= title_size - 1:
                    continue
                text = item["text"].strip()
                if not text or len(text) > 40:
                    continue
                if abs(item["rect"].x0 - title_item["rect"].x0) > 25:
                    continue
                if (title_item["rect"].y0 - 60 <= item["rect"].y0
                        and item["rect"].y1 <= title_item["rect"].y0 + 6):
                    candidates.append(item)
            if candidates:
                candidates.sort(key=lambda it: it["rect"].y1)
                category = candidates[-1]["text"].strip()

    intro_top = page_height
    for item in items:
        if (item["kind"] == "text" and item.get("italic")
                and "Times" in item.get("font", "") and item["rect"].width > 300):
            intro_top = item["rect"].y0
            break

    author = ""
    for item in items:
        if item is title_item or item["kind"] != "text":
            continue
        if len(item["lines"]) != 1:
            continue
        if not (11 <= item["size"] <= 13 and not item["bold"] and not item["italic"]):
            continue
        if "Arial" not in item.get("font", ""):
            continue
        text = item["text"].strip()
        if not text or len(text) > 100:
            continue
        if (item["rect"].y0 >= title_bottom - 5
                and item["rect"].y1 < intro_top
                and item["rect"].y0 < page_height * 0.45):
            author = text
            break

    return category, author


# ---------------------------------------------------------------------------
# Per-article processing
# ---------------------------------------------------------------------------
def process_article(doc: fitz.Document, article: dict, out_root: str, dpi: int) -> dict:
    pages = []
    for pno in range(article["start"] - 1, article["end"]):
        page = doc[pno]
        items = order_items(page_items(page), page.rect.width / 2.0)
        pages.append((pno, page, items))

    body_size = body_font_size(pages)

    folder = os.path.join(out_root, article["name"])
    image_dir = os.path.join(folder, "images")
    os.makedirs(image_dir, exist_ok=True)

    category = article.get("category", "")
    author = article.get("author", "")

    lines: list[str] = [f"# {article['title']}"]
    if category:
        lines.append(f"**Kategorie:** {category}")
        lines.append("")
    if author:
        lines.append(f"**Autor:** {author}")
        lines.append("")
    if not category and not author:
        lines.append("")

    # The italic standfirst on the first page is the article abstract.
    abstract_id = None
    if pages:
        for item in pages[0][2]:
            if (item["kind"] == "text" and item.get("italic")
                    and "Times" in item.get("font", "")
                    and item["rect"].width > 300):
                abstract_id = id(item)
                break

    figure_no = 0
    title_skipped = False
    author_skipped = False
    target_title = title_key(article["title"])
    paragraph_index = None  # index in ``lines`` of the last open paragraph
    para_page = None        # page / column where that paragraph started
    para_col = None
    illustration_since = False  # an image/table interrupted the open paragraph

    def append_paragraph(text: str, pno: int, col: int,
                         gap: float | None = None) -> None:
        """Append a paragraph, joining it to the previous one when it clearly
        continues it across a page break, a column break or an illustration.

        ``gap`` is the vertical distance (in points) between the previous text
        block and this one on the same page and in the same column. Text
        wrapped around an illustration is split into several blocks by the PDF
        extractor; those blocks touch each other, so a very small gap marks a
        continuation even when the next word is capitalised.
        """
        nonlocal paragraph_index, para_page, para_col, illustration_since
        if paragraph_index is not None:
            previous = lines[paragraph_index]
            core = previous.rstrip().rstrip("*").rstrip()
            terminal = ".!?:;…\"»)]”’"
            continuation = ((pno != para_page) or (col != para_col)
                            or illustration_since)
            tight = gap is not None and gap < 2.0
            if (core and core[-1] not in terminal
                    and (text[:1].islower() or continuation or tight)):
                if previous.endswith("-"):
                    if (text[:1].isdigit() or text[:1].isupper()
                            or "/" in previous or "/" in text):
                        joined = previous + text
                    else:
                        joined = previous[:-1] + text
                    lines[paragraph_index] = merge_emphasis(joined)
                else:
                    lines[paragraph_index] = merge_emphasis(
                        previous + " " + text)
                para_page, para_col, illustration_since = pno, col, False
                return
        lines.append(merge_emphasis(text))
        lines.append("")
        paragraph_index = len(lines) - 2
        para_page, para_col, illustration_since = pno, col, False

    code_buffer: list[str] = []

    def merge_code_line_numbers(block: list[str]) -> list[str]:
        """Attach a bare PDF line number to the statement that follows it."""
        flat = [part for line in block for part in line.split("\n")]
        merged: list[str] = []
        index = 0
        while index < len(flat):
            line = flat[index]
            if (re.fullmatch(r"\d{1,3}", line.strip())
                    and index + 1 < len(flat)):
                merged.append(f"{line.strip():>3}  {flat[index + 1]}")
                index += 2
            else:
                merged.append(line)
                index += 1
        # In a line-numbered listing, a line without a number continues the
        # previous statement (the PDF column is narrower than the source).
        numbered = sum(1 for line in merged
                       if re.match(r"^\s*\d{1,3}\s{2}", line))
        content = sum(1 for line in merged if line.strip())
        if numbered >= 2 and numbered * 2 >= content:
            joined: list[str] = []
            for line in merged:
                if (line.strip() and not re.match(r"^\s*\d{1,3}\s{2}", line)
                        and joined):
                    joined[-1] = joined[-1].rstrip() + " " + line.strip()
                else:
                    joined.append(line)
            merged = joined
        return merged

    def flush_code() -> None:
        nonlocal paragraph_index, illustration_since
        if code_buffer:
            lines.append("```")
            lines.append("\n".join(merge_code_line_numbers(code_buffer)))
            lines.append("```")
            lines.append("")
            code_buffer.clear()
            paragraph_index = None
            illustration_since = False

    fn_ids: dict = {}
    fn_defs: list = []
    fn_counter = [0]

    def resolve_refs(text: str, pno: int) -> str:
        """Replace page-local footnote markers by unique Markdown labels."""
        def repl(match: re.Match) -> str:
            key = (pno, match.group(1))
            if key not in fn_ids:
                fn_counter[0] += 1
                fn_ids[key] = fn_counter[0]
            return f"[^{fn_ids[key]}]"
        return re.sub(r"\[\[FN:(\d+)\]\]", repl, text)

    # Last text block seen, used to detect blocks that the PDF extractor split
    # only because the text wraps around an illustration.
    prev_text_rect = None
    prev_text_page = None
    prev_text_col = None

    for _pno, page, items in pages:
        for item in items:
            mid = page.rect.width / 2
            col = 0 if (item["rect"].x0 + item["rect"].x1) / 2 < mid else 1
            gap = None
            if (prev_text_rect is not None and prev_text_page == _pno
                    and prev_text_col == col):
                gap = item["rect"].y0 - prev_text_rect.y1
            if item["kind"] == "code":
                code_buffer.append(item["text"])
                prev_text_rect = None
                continue
            flush_code()

            if item["kind"] == "footnote":
                key = (_pno, item["number"])
                if key not in fn_ids:
                    fn_counter[0] += 1
                    fn_ids[key] = fn_counter[0]
                fn_defs.append((fn_ids[key], item["text"]))
                paragraph_index = None
                illustration_since = False
                prev_text_rect = None
                continue

            if item["kind"] == "math":
                latex = item["latex"]
                if _MATH_ENGINE == "pix2tex":
                    try:
                        guess = ocr_math(page, item["rect"])
                        if guess:
                            latex = guess
                    except Exception:  # keep the heuristic result on failure
                        pass
                lines.append(f"$$ {latex} $$")
                lines.append("")
                paragraph_index = None
                illustration_since = False
                prev_text_rect = None
                continue

            if item["kind"] == "list":
                lines.append(resolve_refs(item["text"], _pno))
                lines.append("")
                paragraph_index = None
                illustration_since = False
                prev_text_rect = None
                continue

            if item["kind"] == "table":
                lines.append(item["markdown"])
                lines.append("")
                for caption in sorted(item.get("captions", []),
                                      key=lambda c: c["rect"].y0):
                    lines.append(caption["text"])
                    lines.append("")
                # A table can interrupt a paragraph: keep it open so the rest
                # of the sentence, if any, is still joined.
                illustration_since = True
                prev_text_rect = None
                continue

            if item["kind"] == "flow":
                figure_no += 1
                filename = f"fig_{figure_no:02d}.png"
                rect = item["figure_rect"]
                canvas = render_flow_figure(page.parent, item, dpi,
                                            item.get("line_rects"))
                canvas.save(os.path.join(image_dir, filename), dpi=(dpi, dpi))
                profile = ",".join(
                    f"{value:.1f}pt"
                    for value in flow_profile(item["line_boxes"], rect))
                caption = " ".join(
                    c["text"] for c in sorted(item.get("captions", []),
                                              key=lambda c: c["rect"].y0))
                lines.append(
                    f'<!-- ftpedia-flow: image=images/{filename} '
                    f'width={rect.width:.1f}pt height={rect.height:.1f}pt '
                    f'indent={profile} caption="{caption}" -->')
                lines.append(item["text"])
                lines.append("")
                paragraph_index = None
                illustration_since = False
                prev_text_rect = None
                continue

            if item["kind"] == "figure":
                figure_no += 1
                filename = f"fig_{figure_no:02d}.png"
                pix = render_figure(page, item["rect"], dpi)
                pix.save(os.path.join(image_dir, filename))
                lines.append(f"![{filename}](images/{filename})")
                lines.append("")
                for caption in sorted(item.get("captions", []),
                                      key=lambda c: c["rect"].y0):
                    lines.append(caption["text"])
                    lines.append("")
                # An illustration can interrupt a paragraph: keep it open.
                illustration_since = True
                prev_text_rect = None
                continue

            text = resolve_refs(item["text"], _pno)
            is_heading = item["bold"] and item["size"] >= body_size + 1.5
            is_subheading = (not is_heading and item["bold"]
                             and "Arial" in item.get("font", "")
                             and len(item.get("lines", [])) == 1
                             and len(text) <= 80)

            if id(item) == abstract_id:
                lines.append("> " + text)
                lines.append("")
                paragraph_index = None
                illustration_since = False
                continue
            if (is_heading and not title_skipped
                    and target_title and target_title in title_key(text)):
                title_skipped = True
                continue
            if not is_heading and not author_skipped and author and text.strip() == author:
                author_skipped = True
                continue
            if is_heading:
                lines.append("## " + re.sub(r"\*+", "", text))
                lines.append("")
                paragraph_index = None
                illustration_since = False
                prev_text_rect = None
            elif is_subheading:
                lines.append("### " + re.sub(r"\*+", "", text))
                lines.append("")
                paragraph_index = None
                illustration_since = False
                prev_text_rect = None
            else:
                append_paragraph(text, _pno, col, gap)
                prev_text_rect = item["rect"]
                prev_text_page = _pno
                prev_text_col = col

    flush_code()

    if fn_defs:
        lines.append("")
        for label, definition in sorted(fn_defs):
            lines.append(f"[^{label}]: {definition}")
            lines.append("")

    markdown = "\n".join(lines).strip() + "\n"
    md_path = os.path.join(folder, article["name"] + ".md")
    with open(md_path, "w", encoding="utf-8") as handle:
        handle.write(markdown)

    return {"figures": figure_no, "md": md_path, "images": figure_no}


# ---------------------------------------------------------------------------
# Translation engines
# ---------------------------------------------------------------------------
IMAGE_REF_RE = re.compile(r"^!\[[^\]]*\]\([^)]*\)\s*$")
FLOW_LINE_RE = re.compile(
    r'^(<!--\s*ftpedia-flow:.*?caption=")([^"]*)(".*-->)$')
HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
BLOCKQUOTE_RE = re.compile(r"^>\s?(.*)$")
META_RE = re.compile(r"^\*\*(Kategorie|Autor):\*\*\s*(.*)$")
ORDERED_ITEM_RE = re.compile(r"^(\d{1,2}[.)])\s+(.*)$")
LEADING_NUM_RE = re.compile(r"^(\d{1,2})\s+")
LINK_RE = re.compile(r"\[([^\]]*)\]\(((?:[^()]|\([^)]*\))*)\)")
INLINE_RE = re.compile(
    r"(?P<code>`[^`]*`)"
    r"|(?P<fn>\[\^[^\]]+\])"
    r"|(?P<bi>\*\*\*[^*]+\*\*\*)"
    r"|(?P<bold>\*\*[^*]+\*\*)"
    r"|(?P<ital>\*[^*]+\*)"
    r"|(?P<link>\[[^\]]*\]\((?:[^()]|\([^)]*\))*\))")
FN_DEF_RE = re.compile(r"^(\[\^[^\]]+\]:\s*)(.*)$")
TABLE_ROW_RE = re.compile(r"^\|.*\|\s*$")
TABLE_SEP_RE = re.compile(r"^\|?[\s:|-]+\|?\s*$")

# Language specific labels for the article metadata lines (bold to stand out).
META_LABELS = {
    "de": {"Kategorie": "**Kategorie:**", "Autor": "**Autor:**"},
    "fr": {"Kategorie": "**Catégorie :**", "Autor": "**Auteur :**"},
    "en": {"Kategorie": "**Category:**", "Autor": "**Author:**"},
}


def meta_label(kind: str, lang: str) -> str:
    return META_LABELS.get(lang, {}).get(kind, f"**{kind}:**")


class QuotaExceededError(RuntimeError):
    """Raised when a translation provider reports an exhausted free quota."""


# Characters / requests actually accepted by the provider during this run.
_USAGE = {"requests": 0, "characters": 0}


def usage_snapshot() -> dict:
    return dict(_USAGE)


def _read_key(path: str, label: str) -> str:
    if not os.path.isfile(path):
        raise FileNotFoundError(f"{label} key file not found: {path}")
    with open(path, encoding="utf-8") as handle:
        key = handle.read().strip()
    if not key:
        raise ValueError(f"{label} key file is empty: {path}")
    return key


def _read_azure_params(params_file: str) -> dict:
    config: dict = {}
    if not os.path.isfile(params_file):
        raise FileNotFoundError(f"Azure parameters file not found: {params_file}")
    with open(params_file, encoding="utf-8") as handle:
        for raw in handle:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            name, _, value = line.partition("=")
            name, value = name.strip(), value.strip()
            try:
                config[name] = ast.literal_eval(value)
            except (ValueError, SyntaxError):
                config[name] = value.strip("'\"")
    if "endpoint" not in config:
        raise ValueError(f"'endpoint' missing from {params_file}")
    return config


def build_translation_config(engine: str, azure_params: str = "",
                             azure_key: str = "", *, to_lang: str | None = None,
                             from_lang: str | None = "de",
                             deepl_key_file: str = "deeplkey.txt",
                             deepl_key_files: list[str] | None = None,
                             libre_url: str | None = None,
                             libre_key_file: str | None = None,
                             ollama_url: str | None = None,
                             ollama_model: str | None = None,
                             ollama_ctx: int | None = None,
                             ollama_timeout: int | None = None,
                             ollama_num_predict: int | None = None,
                             ollama_block_chars: int | None = None) -> dict:
    """Build the settings for the requested translation engine."""
    engine = engine.lower()
    auto = (from_lang or "de").lower() == "auto"
    config: dict = {"_engine": engine,
                    "from_lang": None if auto else (from_lang or "de"),
                    "to_lang": to_lang or "fr"}
    if auto:
        config["_auto_lang"] = True
    if engine == "azure":
        config["endpoint"] = AZURE_ENDPOINT
        config["location"] = AZURE_LOCATION
        if azure_params and os.path.isfile(azure_params):
            config.update(_read_azure_params(azure_params))
        config["_key"] = _read_key(azure_key, "Azure")
        config["_max_items"], config["_max_chars"] = MAX_BATCH_ITEMS, MAX_BATCH_CHARS
        config["_label"] = "Azure Translator"
        if to_lang:
            config["to_lang"] = to_lang
    elif engine == "deepl":
        key_files = deepl_key_files or [deepl_key_file]
        keys = [_read_key(path, "DeepL") for path in key_files]
        config["_keys"] = keys
        config["_key"] = keys[0]
        config["_key_index"] = 0
        free = any(key.endswith(":fx") for key in keys)
        config["endpoint"] = ("https://api-free.deepl.com/v2/translate" if free
                              else "https://api.deepl.com/v2/translate")
        config["_max_items"], config["_max_chars"] = 50, 120000
        config["_label"] = "DeepL"
    elif engine == "libre":
        config["endpoint"] = libre_url or "https://libretranslate.com/translate"
        if libre_key_file and os.path.isfile(libre_key_file):
            with open(libre_key_file, encoding="utf-8") as handle:
                config["_key"] = handle.read().strip()
        config["_max_items"], config["_max_chars"] = 50, 10000
        config["_label"] = "LibreTranslate"
    elif engine == "argos":
        try:
            import argostranslate.translate  # noqa: F401
        except ImportError as error:
            raise ValueError("argostranslate is not installed "
                             "(pip install argostranslate)") from error
        config["_max_items"], config["_max_chars"] = 100, 45000
        config["_label"] = "Argos Translate"
    elif engine == "ollama":
        config["endpoint"] = ollama_url or "http://127.0.0.1:11434"
        config["model"] = ollama_model or "mistral-small3.1:24b"
        config["ctx"] = ollama_ctx or 24576
        config["timeout"] = ollama_timeout or 1800
        config["num_predict"] = ollama_num_predict or 12000
        config["_block_chars"] = ollama_block_chars or 5000
        config["temperature"] = 0.0
        config["_max_items"], config["_max_chars"] = 1, 10**9
        config["_label"] = f"Ollama {config['model']}"
        config["_document_mode"] = True
    else:
        raise ValueError(f"unknown translation engine: {engine}")
    return config


def _azure_translate(batch: list[str], config: dict) -> list[str]:
    global _last_request
    url = config["endpoint"].rstrip("/") + "/translate"
    params = {"api-version": "3.0", "to": config.get("to_lang", "fr")}
    if config.get("from_lang"):
        params["from"] = config["from_lang"]
    headers = {"Ocp-Apim-Subscription-Key": config["_key"],
               "Content-Type": "application/json"}
    if config.get("location"):
        headers["Ocp-Apim-Subscription-Region"] = config["location"]
    body = [{"text": text} for text in batch]

    last_error = "unknown error"
    for attempt in range(8):
        delay = MIN_REQUEST_INTERVAL - (time.time() - _last_request)
        if delay > 0:
            time.sleep(delay)
        response = requests.post(url, params=params, headers=headers,
                                 data=json.dumps(body), timeout=60)
        _last_request = time.time()
        if response.status_code == 200:
            return [item["translations"][0]["text"] for item in response.json()]

        code, message = None, response.text[:200]
        try:
            error = response.json().get("error", {})
            code = error.get("code")
            message = error.get("message", message)
        except (ValueError, AttributeError):
            pass
        last_error = f"HTTP {response.status_code} (code {code}): {message}"

        if response.status_code == 403 and str(code) == "403001":
            raise QuotaExceededError(
                "quota gratuit Azure Translator épuisé (403 / 403001): " + message)
        if response.status_code == 429 or response.status_code >= 500:
            wait = response.headers.get("Retry-After")
            wait = int(wait) if wait else min(5 * 2 ** attempt, 60)
            print(f"      ... Azure busy (HTTP {response.status_code}), "
                  f"waiting {wait}s", file=sys.stderr)
            time.sleep(wait)
            continue
        break
    raise RuntimeError(f"Azure translation failed ({last_error})")


def _deepl_translate(batch: list[str], config: dict) -> list[str]:
    global _last_request
    keys = config.get("_keys") or [config["_key"]]
    body = {"text": list(batch), "target_lang": config.get("to_lang", "fr").upper()}
    if config.get("from_lang"):
        body["source_lang"] = config["from_lang"].upper()

    while True:
        index = config.get("_key_index", 0)
        key = keys[index]
        endpoint = ("https://api-free.deepl.com/v2/translate"
                    if key.endswith(":fx") else
                    "https://api.deepl.com/v2/translate")
        headers = {"Authorization": f"DeepL-Auth-Key {key}",
                   "Content-Type": "application/json"}
        rotate = False
        last_error = "unknown error"
        for attempt in range(6):
            delay = MIN_REQUEST_INTERVAL - (time.time() - _last_request)
            if delay > 0:
                time.sleep(delay)
            response = requests.post(endpoint, headers=headers,
                                     json=body, timeout=60)
            _last_request = time.time()
            if response.status_code == 200:
                return [item["text"] for item in response.json()["translations"]]
            last_error = f"HTTP {response.status_code}: {response.text[:200]}"
            if (response.status_code in (401, 403, 456)
                    or "quota" in response.text.lower()):
                rotate = True  # exhausted / invalid key: try the next one
                break
            if response.status_code == 429 or response.status_code >= 500:
                wait = response.headers.get("Retry-After")
                wait = int(wait) if wait else min(5 * 2 ** attempt, 60)
                print(f"      ... DeepL busy (HTTP {response.status_code}), "
                      f"waiting {wait}s", file=sys.stderr)
                time.sleep(wait)
                continue
            break
        if rotate and index + 1 < len(keys):
            config["_key_index"] = index + 1
            print(f"      ... clé DeepL #{index + 1} indisponible, "
                  f"bascule sur la suivante", file=sys.stderr)
            continue
        if rotate:
            raise QuotaExceededError(
                "aucune clé DeepL disponible (quota/clé invalide): " + last_error)
        raise RuntimeError(f"DeepL translation failed ({last_error})")


def _libre_translate(batch: list[str], config: dict) -> list[str]:
    global _last_request
    body = {"q": list(batch), "target": config.get("to_lang", "fr"),
            "format": "text"}
    if config.get("from_lang"):
        body["source"] = config["from_lang"]
    if config.get("_key"):
        body["api_key"] = config["_key"]

    last_error = "unknown error"
    for attempt in range(6):
        delay = MIN_REQUEST_INTERVAL - (time.time() - _last_request)
        if delay > 0:
            time.sleep(delay)
        response = requests.post(config["endpoint"], json=body, timeout=60)
        _last_request = time.time()
        if response.status_code == 200:
            result = response.json()["translatedText"]
            return result if isinstance(result, list) else [result]
        last_error = f"HTTP {response.status_code}: {response.text[:200]}"
        if response.status_code == 429:
            wait = response.headers.get("Retry-After")
            wait = int(wait) if wait else min(5 * 2 ** attempt, 60)
            print(f"      ... LibreTranslate busy (HTTP 429), waiting {wait}s",
                  file=sys.stderr)
            time.sleep(wait)
            continue
        break
    raise RuntimeError(f"LibreTranslate translation failed ({last_error})")


def _argos_translate(batch: list[str], config: dict) -> list[str]:
    import argostranslate.translate as argos
    source = config.get("from_lang") or "de"
    target = config.get("to_lang", "fr")
    return [argos.translate(text, source, target) for text in batch]


# ---------------------------------------------------------------------------
# Ollama (local model) — whole-document translation
# ---------------------------------------------------------------------------
OLLAMA_GLOSSARY = (
    "Baustein → brique ; Grundbaustein → brique de base ; Baukasten → kit de "
    "construction ; Getriebe → transmission ; Zahnrad → roue dentée ; Ritzel → "
    "pignon ; Achse → axe ; Welle → arbre ; Lager → palier ; Widerstand → "
    "résistance ; Spannung → tension ; Stromstärke → intensité"
)

OLLAMA_RULES = """- Traduis le document ENTIER et fidèlement. Ne résume pas, n'ajoute rien, ne commente pas, ne mets ni préambule ni conclusion.
- Conserve exactement la structure Markdown : titres (#, ##), listes, gras/italique, citations (>), tableaux, lignes vides.
- Recopie les tableaux ligne par ligne : ne supprime, ne fusionne et ne réordonne aucune ligne, même si une cellule est vide.
- Recopie les jetons de protection @@…@@ tels quels, au même endroit, sans les traduire ni les modifier.
- Dans un lien `[texte](@@U12@@)`, traduis seulement `texte` et recopie le jeton entre parenthèses, sans le déplacer.
- Conserve les unités, les nombres, les formules, les références de pièces (ex. 038, 1000-0) et les noms propres.
- Conserve les URL exactement, sans les modifier.
- « Abb. » → « Fig. » ; « Bild » → « figure » ; « Tabelle » → « tableau ».
- Vouvoiement systématique. Registre technique soutenu, phrases naturelles en français.
- Typographie française : espace avant : ; ! ? et à l'intérieur des guillemets « ».
- Corrige les erreurs OCR évidentes (mots collés, caractères parasites) sans changer le sens.
- Ne produis ni glossaire ni explication de termes : traduis uniquement le document."""

OLLAMA_SYSTEM = {
    "de": ("Tu es un traducteur technique professionnel allemand → français, "
           "spécialisé dans les documents fischertechnik (revue ft:pedia).\n\n"
           "Règles impératives :\n" + OLLAMA_RULES
           + "\n\nTerminologie (à appliquer, sans l'expliquer) : " + OLLAMA_GLOSSARY + "."),
    "en": ("Tu es un traducteur technique professionnel anglais → français, "
           "spécialisé dans les documents fischertechnik (revue ft:pedia).\n\n"
           "Règles impératives :\n" + OLLAMA_RULES
           + "\n\nTerminologie (à appliquer, sans l'expliquer) : " + OLLAMA_GLOSSARY + "."),
}

OLLAMA_SEGMENT_SYSTEM = (
    "Tu es un traducteur technique professionnel. Traduis en français le texte "
    "fourni, sans commentaire ni préambule. Conserve les nombres, les unités et "
    "les références. « Abb. » → « Fig. » ; « Tab. » → « Tableau ». Réponds "
    "uniquement par la traduction."
)

OLLAMA_PREAMBLE_RE = re.compile(
    r"^\s*(voici|ci-dessous|traduction)\b[^\n]*:\s*\n+", re.IGNORECASE)


# Markdown inline link, with one level of balanced parentheses in the target
# (URLs such as ``.../Foo_(bar)``) and an optional title. Group 1 is the
# ``[text](`` prefix, group 2 the target and group 3 the closing parenthesis.
LINK_TARGET_RE = re.compile(
    r"(\[[^\]\n]*\]\()((?:[^()\n]|\([^()\n]*\))*)(\))")


class _OllamaProtect:
    """Replace fragile Markdown elements by stable ``@@K<n>@@`` tokens.

    Link targets use a separate ``@@U<n>@@`` namespace: a missing URL token is
    not fatal, because :meth:`reinject` rebuilds every link target from the
    ordered table. The model therefore only has to preserve the number and
    order of links, not the URL itself.
    """

    PATTERNS = [
        ("B", re.compile(r"```.*?```", re.S)),            # fenced code
        ("M", re.compile(r"\$\$.*?\$\$", re.S)),          # display maths
        ("H", re.compile(r"<!--.*?-->", re.S)),           # ftpedia directives
        ("I", re.compile(r"!\[[^\]]*\]\([^)]+\)")),       # images
        ("N", re.compile(r"\[\^\d+\]")),                  # footnotes
        ("C", re.compile(r"`[^`\n]+`")),                  # inline code
    ]

    def __init__(self):
        self.saved: dict[str, str] = {}
        self.count = 0
        self.urls: dict[str, str] = {}
        self.url_order: list[str] = []
        self.url_count = 0
        self.link_anchors: dict[str, str] = {}

    def add(self, value: str) -> str:
        self.count += 1
        token = f"@@K{self.count}@@"
        self.saved[token] = value
        return token

    def add_url(self, target: str) -> str:
        self.url_count += 1
        token = f"@@U{self.url_count}@@"
        self.urls[token] = target
        self.url_order.append(token)
        return token

    def _mask_link(self, match: re.Match) -> str:
        token = self.add_url(match.group(2))
        self.link_anchors[token] = match.group(1)[1:-2]
        return match.group(1) + token + match.group(3)

    def __call__(self, text: str) -> str:
        for _kind, pattern in self.PATTERNS:
            text = pattern.sub(lambda m: self.add(m.group(0)), text)
        return LINK_TARGET_RE.sub(self._mask_link, text)

    def repair_broken_links(self, text: str, translate) -> str:
        """Rebuild links whose URL token lost its Markdown syntax.

        Mistral sometimes keeps the token but moves it out of ``](…)`` (for
        example ``[texte](@@U1@@) [@@U2@@]``), and sometimes drops the token
        with the whole link. Broken tokens are wrapped in a link again; a
        missing token is re-inserted at the end of the line of its predecessor.
        The anchor is freshly translated in both cases, and the link keeps its
        token so that :meth:`reinject` can restore the exact URL by identity.
        ``translate`` receives a list of anchors and returns their translations
        in the same order.
        """
        matches = list(LINK_TARGET_RE.finditer(text))
        linked = {match.group(2).strip() for match in matches}
        broken = [token for token in self.url_order
                  if token not in linked and token in text]
        absent = [token for token in self.url_order if token not in text]
        # Only recreate the links that are really missing. If the model wrote
        # a link with an invented URL, the link count already matches and
        # ``reinject`` will overwrite that URL positionally.
        budget = len(self.url_order) - len(matches) - len(broken)
        missing = absent[:max(0, budget)]
        if not broken and not missing:
            return text
        print(f"      ... réparation de {len(broken)} lien(s) cassé(s), "
              f"{len(missing)} lien(s) perdu(s)", file=sys.stderr)
        tokens = broken + missing
        anchors = [self.link_anchors[token] for token in tokens]
        # Anchors containing protected content (code/maths tokens, inline
        # maths, backslashes) are kept verbatim: the short-segment translator
        # has no protection layer and could drop those tokens.
        unsafe = ("@@", "$", "`", "\\")
        plain = [anchor for anchor in anchors
                 if not any(mark in anchor for mark in unsafe)]
        rendered = list(translate(plain)) if plain else []
        if len(rendered) != len(plain):
            raise RuntimeError(
                f"traduction d'ancres incomplète ({len(rendered)}/"
                f"{len(plain)})")
        rendered_iter = iter(rendered)
        translated = {}
        for token, anchor in zip(tokens, anchors):
            translated[token] = (anchor if any(mark in anchor for mark in unsafe)
                                 else next(rendered_iter))

        for token in broken:
            link = f"[{translated[token]}]({token})"
            spaced = re.compile(r"\]\s*\(\s*" + re.escape(token) + r"\s*\)")
            if spaced.search(text):
                text = spaced.sub("](" + token + ")", text, count=1)
                continue
            # ``[ancre] [@@U1@@]`` : le modèle a détaché le jeton de son
            # ancre. On remplace l'ensemble par un lien complet.
            stranded = re.compile(
                r"\[[^\]\n]*\]\s*\[" + re.escape(token) + r"\]")
            if stranded.search(text):
                text = stranded.sub(link, text, count=1)
                continue
            alone = re.compile(r"\[" + re.escape(token) + r"\]")
            if alone.search(text):
                text = alone.sub(link, text, count=1)
                continue
            fragment = re.compile(
                r"\[[^\]\n]*" + re.escape(token) + r"[^\]\n]*\]")
            if fragment.search(text):
                text = fragment.sub(link, text, count=1)
                continue
            text = text.replace(token, link, 1)

        for token in missing:
            link = f"[{translated[token]}]({token})"
            position = None
            for previous in reversed(self.url_order[:self.url_order.index(token)]):
                match = re.search(
                    r"\[[^\]\n]*\]\(\s*" + re.escape(previous) + r"\s*\)",
                    text)
                if match:
                    position = text.find("\n", match.end())
                    if position < 0:
                        position = len(text)
                    break
            if position is None:
                for following in self.url_order[self.url_order.index(token) + 1:]:
                    match = re.search(
                        r"\[[^\]\n]*\]\(\s*" + re.escape(following) + r"\s*\)",
                        text)
                    if match:
                        position = text.rfind("\n", 0, match.start()) + 1
                        break
            if position is None:
                position = len(text)
            prefix = "" if position == 0 or text[position - 1].isspace() else " "
            text = text[:position] + prefix + link + text[position:]

        linked = {match.group(2).strip()
                  for match in LINK_TARGET_RE.finditer(text)}
        left = [token for token in broken + missing if token not in linked]
        if left:
            raise RuntimeError(
                f"liens cassés non réparés : {left[:3]}")
        return text

    def reinject(self, text: str) -> str:
        """Rebuild link targets from the ordered URL table.

        Targets that still contain a known ``@@U<n>@@`` token are matched by
        identity (so a reordered link keeps its own URL); the other targets
        receive the remaining URLs in document order. Any ambiguity is fatal
        and lets the caller retry, split, or fall back to another engine.
        """
        if not self.url_order:
            return text
        matches = list(LINK_TARGET_RE.finditer(text))
        if len(matches) != len(self.url_order):
            raise RuntimeError(
                f"liens incompatibles : {len(matches)} en sortie pour "
                f"{len(self.url_order)} URL")
        replacements: list[str | None] = []
        used: set[str] = set()
        for match in matches:
            target = match.group(2).strip()
            if target in self.urls and target not in used:
                replacements.append(self.urls[target])
                used.add(target)
            else:
                replacements.append(None)
        remaining = [self.urls[token] for token in self.url_order
                     if token not in used]
        pending = [index for index, value in enumerate(replacements)
                   if value is None]
        if len(remaining) != len(pending):
            raise RuntimeError(
                f"réinjection URL impossible ({len(pending)} cible(s) pour "
                f"{len(remaining)} URL restante(s))")
        for index, url in zip(pending, remaining):
            replacements[index] = url
        pieces: list[str] = []
        last = 0
        for match, replacement in zip(matches, replacements):
            pieces.append(text[last:match.start(2)])
            pieces.append(replacement or "")
            last = match.end(2)
        pieces.append(text[last:])
        result = "".join(pieces)
        left = [token for token in self.urls if token in result]
        if left:
            raise RuntimeError(
                f"jetons URL déplacés hors des liens : {left[:3]}")
        return result

    def restore(self, text: str) -> str:
        left = [token for token in self.urls if token in text]
        if left:
            raise RuntimeError(
                f"jetons URL non réinjectés : {left[:3]}")
        for token, original in self.saved.items():
            text = text.replace(token, original)
        return text

    def missing(self, text: str) -> list[str]:
        return [token for token in self.saved if token not in text]


def _ollama_generate(config: dict, prompt: str, system: str) -> dict:
    payload = {
        "model": config["model"],
        "prompt": prompt,
        "system": system,
        "stream": False,
        "options": {
            "num_ctx": config.get("ctx", 24576),
            "num_predict": config.get("num_predict", 12000),
            "temperature": config.get("temperature", 0.2),
            "top_p": 0.9,
            "repeat_penalty": 1.05,
        },
    }
    endpoint = config["endpoint"].rstrip("/") + "/api/generate"
    last_error = None
    for attempt in range(5):
        try:
            response = requests.post(endpoint, json=payload,
                                     timeout=config.get("timeout", 1800))
        except (requests.ConnectionError, requests.Timeout) as error:
            last_error = error
            print(f"      ... connexion Ollama perdue ({attempt + 1}/5), "
                  f"nouvel essai dans 5 s", file=sys.stderr)
            time.sleep(5)
            continue
        if response.status_code != 200:
            raise RuntimeError(
                f"Ollama HTTP {response.status_code}: {response.text[:200]}")
        _USAGE["requests"] += 1
        _USAGE["characters"] += len(prompt)
        return response.json()
    raise RuntimeError(f"Ollama unreachable: {last_error}")


def _ollama_translate(batch: list[str], config: dict) -> list[str]:
    """Translate short fragments (maths words, captions) one by one."""
    system = config.get("_segment_system", OLLAMA_SEGMENT_SYSTEM)
    results = []
    for text in batch:
        data = _ollama_generate(config, text, system)
        out = data.get("response", "").strip()
        if not out:
            if not any(char.isalpha() for char in text) or len(text.strip()) <= 2:
                results.append(text)
                continue
            raise RuntimeError(
                f"Ollama returned an empty translation for {text[:80]!r}")
        if "\n" not in text and "\n" in out:
            out = out.split("\n", 1)[0].strip()
        results.append(out)
    return results


OLLAMA_META_RE = re.compile(
    r"^\*\*(Kategorie|Catégorie|Category|Autor|Auteur|Author)\s*:?\*\*\s*(.*)$")


def _normalise_meta(line: str, source_meta: dict[str, str], lang: str) -> str:
    """Normalise a translated metadata line and restore the author's name."""
    match = OLLAMA_META_RE.match(line.strip())
    if not match:
        return line
    kind = match.group(1)
    value = match.group(2).strip().strip("*").strip()
    if kind in ("Autor", "Auteur", "Author"):
        value = source_meta.get("Autor", value)
        return f"{meta_label('Autor', lang)} {value}".strip()
    return f"{meta_label('Kategorie', lang)} {value}".strip()


def _split_in_two(text: str) -> tuple[str, str]:
    middle = len(text) // 2
    cut = text.find("\n\n", middle)
    if cut < 0:
        cut = text.rfind("\n\n", 0, middle)
    if cut < 0:
        cut = middle
    return text[:cut], text[cut:]


TOKEN_RE = re.compile(r"@@(?:K|U)\d+@@")
URL_TOKEN_RE = re.compile(r"@@U\d+@@")


def _safe_cut(text: str, cut: int) -> int:
    """Move a cut that would fall inside a ``@@K<n>@@`` token."""
    for match in TOKEN_RE.finditer(text, max(0, cut - 30), min(len(text), cut + 30)):
        if match.start() < cut < match.end():
            return match.start()
    return cut


def _split_sections(text: str, max_chars: int) -> list[str]:
    parts = re.split(r"(?m)^(?=## )", text)
    chunks, current = [], ""
    for part in parts:
        if len(current) + len(part) <= max_chars:
            current += part
            continue
        if current:
            chunks.append(current)
        while len(part) > max_chars:
            cut = part.rfind("\n\n", 0, max_chars)
            if cut <= 0:
                cut = _safe_cut(part, max_chars)
            chunks.append(part[:cut])
            part = part[cut:]
        current = part
    if current:
        chunks.append(current)
    return chunks


URL_IN_TEXT_RE = re.compile(r"\]\(([^)\n]+)\)")


def _url_list(text: str) -> list[str]:
    return [match.group(1) for match in URL_IN_TEXT_RE.finditer(text)]


def _url_missing(source: str, out: str) -> list[str]:
    """URLs present in ``source`` but missing (or fewer) in ``out``.

    Masked link targets (``@@U<n>@@``) are ignored here: a lost URL token is
    repaired by :meth:`_OllamaProtect.reinject`, not by a retry. Other URLs
    (empty targets, reference links, bare URLs) are still validated.
    """
    from collections import Counter

    def real_urls(text: str) -> list[str]:
        return [url for url in _url_list(text)
                if not URL_TOKEN_RE.fullmatch(url.strip())]

    return list((Counter(real_urls(source)) - Counter(real_urls(out))).elements())


def _structure_counts(text: str) -> dict[str, int]:
    return {
        "images": len(re.findall(r"!\[[^\]]*\]\([^)]*\)", text)),
        "links": len(re.findall(r"(?<!!)\[[^\]]*\]\([^)]*\)", text)),
        "tables": len(re.findall(r"^\|.*\|$", text, re.M)),
        "notes": len(re.findall(r"\[\^\d+\]", text)),
        "fences": len(re.findall(r"^```", text, re.M)),
        "headings": len(re.findall(r"^#{2,6} ", text, re.M)),
        "bullets": len(re.findall(r"^\s*[-*] ", text, re.M)),
        "numbered": len(re.findall(r"^\s*\d+\. ", text, re.M)),
    }


def translate_markdown_ollama(md_path: str, config: dict,
                              force: bool = False) -> str:
    """Translate a whole Markdown document with a local Ollama model.

    Fragile elements are replaced by ``@@K<n>@@`` tokens, the document is sent
    as one prompt, and the tokens are restored afterwards. A missing token
    triggers a reminder, then a split, then an explicit failure.
    """
    lang = config.get("to_lang", "fr")
    out_path = md_path[:-3] + f".{lang}.md"
    if os.path.isfile(out_path) and not force:
        return out_path

    with open(md_path, encoding="utf-8") as handle:
        text = handle.read()

    source = config.get("from_lang")
    if config.get("_auto_lang"):
        source = detect_source_language(text)
    source = source or "de"
    system = OLLAMA_SYSTEM.get(source, OLLAMA_SYSTEM["de"])

    # The model translates the metadata lines along with the document; the
    # author name is restored afterwards, and the labels are normalised.
    source_meta: dict[str, str] = {}
    for line in text.split("\n"):
        match = META_RE.match(line.strip())
        if match:
            source_meta[match.group(1)] = match.group(2).strip()

    protect = _OllamaProtect()
    protected = protect(text)
    block_chars = config.get("_block_chars", 5000)
    chunks = (_split_sections(protected, block_chars)
              if len(protected) > block_chars else [protected])

    def generate(chunk: str, reminder: str = "") -> str:
        data = _ollama_generate(config, chunk + reminder, system)
        reason = data.get("done_reason")
        if reason and reason != "stop":
            raise RuntimeError(
                f"incomplete generation (done_reason={reason}, "
                f"eval_count={data.get('eval_count')}, "
                f"chunk={chunk[:80]!r})")
        return data.get("response", "")

    def chunk_problems(chunk: str, out: str
                       ) -> tuple[list[str], list[str], dict, list[str]]:
        tokens = [token for token in protect.saved
                  if token in chunk and token not in out]
        # URL tokens are not fatal on their own (``reinject`` can repair a
        # lost target), but they are useful hints when links were dropped.
        url_tokens = [token for token in protect.url_order
                      if token in chunk and token not in out]
        urls = _url_missing(chunk, out)
        source_counts, out_counts = _structure_counts(chunk), _structure_counts(out)
        # Link structure is repaired after the whole document is assembled
        # (``repair_broken_links``/``reinject``), so a link-count mismatch is
        # not fatal here as long as the URL tokens survived.
        structure = {key: (source_counts[key], out_counts[key])
                     for key in source_counts
                     if key != "links" and source_counts[key] != out_counts[key]}
        return tokens, urls, structure, url_tokens

    def generate_safe(chunk: str, depth: int = 0) -> str:
        out = generate(chunk)
        tokens, urls, structure, url_tokens = chunk_problems(chunk, out)
        if not tokens and not urls and not structure:
            return out
        if depth == 0:
            notes = []
            if tokens or url_tokens:
                notes.append("recopie EXACTEMENT ces jetons : "
                             + ", ".join(tokens + url_tokens[:20]))
            if urls:
                notes.append("conserve EXACTEMENT ces URL, sans les modifier : "
                             + ", ".join(urls[:8]))
            if structure:
                notes.append("conserve la structure Markdown, chaque lien "
                             "`[texte](@@U…@@)` (même adjacent ou répété) et "
                             "toutes les lignes de tableau")
            print(f"      ... reprise ciblée ({len(tokens)} jeton(s), "
                  f"{len(url_tokens)} jeton(s) URL, {len(urls)} URL, "
                  f"structure {structure})", file=sys.stderr)
            out = generate(chunk, "\n\nRAPPEL: " + " ; ".join(notes) + ".")
            tokens, urls, structure, url_tokens = chunk_problems(chunk, out)
            if not tokens and not urls and not structure:
                return out
        if len(chunk) > 1500 and depth < 2:
            left, right = _split_in_two(chunk)
            print(f"      ... découpage du morceau en deux (profondeur {depth + 1})",
                  file=sys.stderr)
            return (generate_safe(left, depth + 1) + "\n\n"
                    + generate_safe(right, depth + 1))
        raise RuntimeError(
            f"bloc non conforme (jetons={tokens[:3]}, url={urls[:3]}, "
            f"structure={structure}, jetons URL={url_tokens[:3]}, "
            f"chunk={chunk[:80]!r})")

    try:
        outputs = [generate_safe(chunk).strip() for chunk in chunks]
    except RuntimeError:
        small = _split_sections(protected, max(1500, block_chars // 2))
        if len(small) <= 1:
            raise
        print("      ... découpage forcé en petits morceaux", file=sys.stderr)
        outputs = [generate_safe(chunk).strip() for chunk in small]
    result = "\n\n".join(outputs)
    result = protect.repair_broken_links(
        result, lambda anchors: translate_texts(anchors, config))
    result = protect.reinject(result)
    result = protect.restore(result)
    result = OLLAMA_PREAMBLE_RE.sub("", result).strip() + "\n"

    result_lines = result.split("\n")
    result_lines = [_normalise_meta(line, source_meta, lang)
                    for line in result_lines]
    translate_math_lines(result_lines, config)
    for index, line in enumerate(result_lines):
        flow = FLOW_LINE_RE.match(line.strip())
        if flow and flow.group(2):
            translated = translate_texts([flow.group(2)], config)[0]
            result_lines[index] = flow.group(1) + translated + flow.group(3)
    result = "\n".join(result_lines)

    before = _structure_counts(text)
    after = _structure_counts(result)
    mismatches = {key: (before[key], after[key]) for key in before
                  if before[key] != after[key]}
    if mismatches:
        raise RuntimeError(f"structure altérée: {mismatches}")
    if Counter(_url_list(text)) != Counter(_url_list(result)):
        missing = list((Counter(_url_list(text))
                        - Counter(_url_list(result))).elements())
        extra = list((Counter(_url_list(result))
                      - Counter(_url_list(text))).elements())
        raise RuntimeError(
            f"URL altérées (manquantes={missing[:3]}, en trop={extra[:3]})")

    with open(out_path, "w", encoding="utf-8") as handle:
        handle.write(result)
    return out_path


def _translate_batch(batch: list[str], config: dict) -> list[str]:
    engines = {"azure": _azure_translate, "deepl": _deepl_translate,
               "libre": _libre_translate, "argos": _argos_translate,
               "ollama": _ollama_translate}
    return engines[config["_engine"]](batch, config)


def translate_texts(texts: list[str], config: dict) -> list[str]:
    """Translate a list of strings, batching according to the engine limits."""
    max_items = config.get("_max_items", MAX_BATCH_ITEMS)
    max_chars = config.get("_max_chars", MAX_BATCH_CHARS)
    translated: list[str] = []
    batch: list[str] = []
    batch_chars = 0
    for text in texts:
        if batch and (len(batch) >= max_items
                      or batch_chars + len(text) > max_chars):
            translated.extend(_translate_batch(batch, config))
            _USAGE["requests"] += 1
            _USAGE["characters"] += sum(len(item) for item in batch)
            batch, batch_chars = [], 0
        batch.append(text)
        batch_chars += len(text)
    if batch:
        translated.extend(_translate_batch(batch, config))
        _USAGE["requests"] += 1
        _USAGE["characters"] += sum(len(item) for item in batch)
    return translated


def _append_translatable(segments: list[tuple], text: str) -> None:
    """Append translatable text, keeping leading/trailing spaces literal."""
    core = text.strip()
    if not core:
        segments.append(("lit", text))
        return
    lead = text[:len(text) - len(text.lstrip())]
    trail = text[len(text.rstrip()):]
    if lead:
        segments.append(("lit", lead))
    segments.append(("tr", core))
    if trail:
        segments.append(("lit", trail))


def inline_segments(text: str) -> list[tuple]:
    """Split text into translatable parts, links, emphasis and inline code.

    Bold/italic text is emitted as a ("bold"/"italic"/"bi", inner) segment so
    its wording gets translated while the markers are always restored verbatim.
    """
    segments: list[tuple] = []
    last = 0
    for match in INLINE_RE.finditer(text):
        if match.start() > last:
            _append_translatable(segments, text[last:match.start()])
        if match.group("code") or match.group("fn"):
            # Inline code and footnote references are kept verbatim.
            segments.append(("lit", match.group(0)))
            last = match.end()
            continue
        marker = None
        if match.group("bi") is not None:
            marker, inner = "***", match.group("bi")[3:-3]
        elif match.group("bold") is not None:
            marker, inner = "**", match.group("bold")[2:-2]
        elif match.group("ital") is not None:
            marker, inner = "*", match.group("ital")[1:-1]
        if marker is not None:
            link = LINK_RE.match(inner)
            rest = inner[link.end():] if link else ""
            if link and not re.search(r"[A-Za-z0-9]", rest):
                # Emphasis around a link (optionally followed by punctuation).
                segments.append(("elink", link.group(1), link.group(2), marker))
                if rest:
                    segments.append(("lit", rest))
            else:
                segments.append(("bold" if marker == "**" else
                                 "bi" if marker == "***" else "italic", inner))
            last = match.end()
            continue
        link = LINK_RE.match(match.group("link"))  # Markdown link
        segments.append(("link", link.group(1), link.group(2)))
        last = match.end()
    if last < len(text):
        _append_translatable(segments, text[last:])
    return segments


def table_row_segments(line: str) -> list[tuple]:
    """Split a Markdown table row so that only the cell texts are translated."""
    content = line.strip()
    inner = content[1:-1] if content.startswith("|") else content
    segments: list[tuple] = [("lit", "| ")]
    for i, cell in enumerate(inner.split("|")):
        if i:
            segments.append(("lit", " | "))
        core = cell.strip()
        if core:
            segments.extend(inline_segments(core))
    segments.append(("lit", " |"))
    return segments


# TeX function names and units that must never be translated inside maths.
MATH_KEEP_WORDS = {
    "sin", "cos", "tan", "cot", "sec", "csc", "sinh", "cosh", "tanh",
    "arcsin", "arccos", "arctan", "log", "ln", "lg", "exp", "lim",
    "max", "min", "sup", "inf", "det", "dim", "mod", "gcd", "deg",
    "abs", "sgn", "ker", "arg", "const", "and", "or", "not", "if",
    "else", "for", "ohm", "mm", "cm", "km", "kg", "ms", "hz", "khz",
}

MATH_WORD_RE = re.compile(r"(?<![\\A-Za-z])([A-Za-zÄÖÜäöüß]{3,})(?![A-Za-z])")

# Groups that hold identifiers, units or pre-formatted labels: kept verbatim.
MATH_PROTECT_RE = re.compile(
    r"(?:_|\^|\\text(?:bf|it|rm|sf|tt)?|\\mathrm|\\operatorname"
    r"|\\mathbf|\\mathit|\\mathsf)\s*\{")


def _brace_span(text: str, start: int) -> int:
    """Return the index just after the brace group opening at ``start``."""
    depth = 0
    for index in range(start, len(text)):
        if text[index] == "{":
            depth += 1
        elif text[index] == "}":
            depth -= 1
            if depth == 0:
                return index + 1
    return len(text)


def _protected_spans(latex: str) -> list[tuple[int, int]]:
    spans = []
    for match in MATH_PROTECT_RE.finditer(latex):
        start = latex.index("{", match.start())
        spans.append((start, _brace_span(latex, start)))
    return spans


def math_phrases(latex: str) -> list[tuple[int, int, str]]:
    """Return the plain-language phrases of a maths expression.

    A phrase is a run of words separated by spaces only (``Impulse pro
    Umdrehung``); subscripts, superscripts and ``\\text``-like groups are
    skipped because they hold identifiers or already-formatted labels.
    """
    protected = _protected_spans(latex)

    def is_protected(position: int) -> bool:
        return any(start <= position < end for start, end in protected)

    phrases: list[tuple[int, int, str]] = []
    for match in MATH_WORD_RE.finditer(latex):
        word = match.group(1)
        if is_protected(match.start()):
            continue
        if word.isupper() or any(char.isdigit() for char in word):
            continue
        if word.lower() in MATH_KEEP_WORDS:
            continue
        if not re.search(r"[aeiouyäöü]", word.lower()):
            continue
        if phrases and latex[phrases[-1][1]:match.start()].strip() == "":
            start, _end, text = phrases[-1]
            phrases[-1] = (start, match.end(), latex[start:match.end()])
        else:
            phrases.append((match.start(), match.end(), word))
    return phrases


def translate_math_lines(lines: list[str], config: dict) -> None:
    """Translate the words inside display-maths lines, in place.

    German quantity names (``Drehwinkel``, ``Impulse pro Umdrehung``) are
    common in formulas; they are translated and wrapped in ``\\text{…}`` so
    they typeset upright in the target language.
    """
    indices = [index for index, line in enumerate(lines)
               if line.strip().startswith("$$") and line.strip().endswith("$$")
               and len(line.strip()) > 4]
    if not indices:
        return

    texts: list[str] = []
    for index in indices:
        for _start, _end, phrase in math_phrases(lines[index]):
            if phrase not in texts:
                texts.append(phrase)
    if not texts:
        return

    translated = translate_texts(texts, config)
    mapping = {}
    for source, target in zip(texts, translated):
        target = " ".join(target.split()).strip(" .")
        target = re.sub(r"([%&#_])", r"\\\1", target)
        if target and target.casefold() != source.casefold():
            mapping[source] = target
    if not mapping:
        return

    for index in indices:
        line = lines[index]
        pieces: list[str] = []
        last = 0
        for start, end, phrase in math_phrases(line):
            if phrase not in mapping:
                continue
            pieces.append(line[last:start])
            pieces.append("\\text{" + mapping[phrase] + "}")
            last = end
        pieces.append(line[last:])
        lines[index] = "".join(pieces)


GERMAN_WORDS = {
    "der", "die", "das", "und", "ist", "mit", "von", "den", "sich", "auf",
    "für", "ein", "eine", "einen", "zu", "im", "dem", "nicht", "auch", "als",
    "bei", "wird", "werden", "kann", "man", "dass", "aus", "nach", "wie",
}
ENGLISH_WORDS = {
    "the", "and", "is", "with", "of", "to", "for", "that", "this", "are",
    "was", "were", "be", "by", "on", "in", "it", "as", "at", "from", "an",
    "which", "can", "not", "has", "have", "will", "or", "we", "they",
}


def detect_source_language(text: str) -> str:
    """Return ``en`` or ``de`` for a Markdown document (simple heuristic)."""
    words = re.findall(r"[A-Za-zÄÖÜäöüß]+", text.lower())
    german = sum(1 for word in words if word in GERMAN_WORDS)
    english = sum(1 for word in words if word in ENGLISH_WORDS)
    return "en" if english > german * 1.2 else "de"


def translate_markdown(md_path: str, config: dict, force: bool = False) -> str:
    """Write a translated copy of ``md_path`` next to it.

    The file is split into segments: literal Markdown (markers, image
    references, links' URLs, table pipes) is copied verbatim while prose,
    link anchors and table cells are translated. An existing translation is
    reused unless ``force`` is set.
    """
    if config.get("_engine") == "ollama" and config.get("_document_mode"):
        try:
            return translate_markdown_ollama(md_path, config, force=force)
        except RuntimeError as error:
            fallback = config.get("_fallback")
            if not fallback:
                raise
            print(f"      ... Mistral: {error}", file=sys.stderr)
            print("      ... bascule automatique sur DeepL", file=sys.stderr)
            return translate_markdown(md_path, fallback, force=force)
    lang = config.get("to_lang", "fr")
    out_path = md_path[:-3] + f".{lang}.md"
    if os.path.isfile(out_path) and not force:
        return out_path

    with open(md_path, encoding="utf-8") as handle:
        lines = handle.read().split("\n")

    if config.get("_auto_lang"):
        config = dict(config)
        config["from_lang"] = detect_source_language("\n".join(lines))

    # Each unit is (line index, [segments]); a segment is one of
    # ("lit", text), ("tr", text) or ("link", anchor, url).
    units: list[tuple[int, list[tuple]]] = []
    in_code = False
    for index, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("```"):
            in_code = not in_code
            continue
        if in_code:
            continue
        if not stripped or IMAGE_REF_RE.match(stripped):
            continue
        if stripped.startswith("<!--"):  # HTML directives: keep verbatim
            flow = FLOW_LINE_RE.match(stripped)
            if flow:
                units.append((index, [("lit", flow.group(1)),
                                      ("tr", flow.group(2)),
                                      ("lit", flow.group(3))]))
            continue
        if stripped.startswith("$$"):  # display maths: keep verbatim
            continue
        footnote = FN_DEF_RE.match(stripped)
        if footnote:
            units.append((index, [("lit", footnote.group(1))]
                          + inline_segments(footnote.group(2))))
            continue
        if TABLE_ROW_RE.match(stripped):
            if TABLE_SEP_RE.match(stripped):
                units.append((index, [("lit", line)]))
            else:
                units.append((index, table_row_segments(line)))
            continue
        ordered = ORDERED_ITEM_RE.match(stripped)
        if ordered:
            units.append((index, [("lit", ordered.group(1) + " ")]
                          + inline_segments(ordered.group(2))))
            continue
        lead = LEADING_NUM_RE.match(stripped)
        if lead:
            # Keep a leading line/part number verbatim (avoid "4 abgefragt." ->
            # "4. ..." turning a plain reference into a list item).
            units.append((index, [("lit", lead.group(1) + " ")]
                          + inline_segments(stripped[lead.end():])))
            continue
        meta = META_RE.match(stripped)
        if meta:
            kind, value = meta.group(1), meta.group(2).strip()
            label = meta_label(kind, lang)
            if kind == "Autor":
                # Never translate a person's name: keep the whole line.
                units.append((index, [("lit", f"{label} {value}".strip())]))
            else:
                units.append((index, [("lit", label + " "), ("tr", value)]))
            continue
        quote = BLOCKQUOTE_RE.match(stripped)
        if quote:
            units.append((index, [("lit", "> ")] + inline_segments(quote.group(1))))
            continue
        heading = HEADING_RE.match(stripped)
        if heading:
            units.append((index, [("lit", heading.group(1) + " ")]
                          + inline_segments(heading.group(2))))
        else:
            units.append((index, inline_segments(stripped)))

    if not units:
        return md_path

    # Collect every translatable string (prose, anchors, bold, cells).
    translatable: list[str] = []
    for _index, segments in units:
        for segment in segments:
            if segment[0] in ("tr", "link", "bold", "italic", "bi", "elink"):
                translatable.append(segment[1])
    translated = translate_texts(translatable, config) if translatable else []

    markers = {"bold": "**", "italic": "*", "bi": "***"}
    pointer = 0
    for index, segments in units:
        parts: list[str] = []
        for segment in segments:
            if segment[0] == "lit":
                parts.append(segment[1])
            elif segment[0] == "tr":
                parts.append(translated[pointer])
                pointer += 1
            elif segment[0] in markers:
                mark = markers[segment[0]]
                parts.append(f"{mark}{translated[pointer]}{mark}")
                pointer += 1
            elif segment[0] == "elink":
                mark = segment[3]
                parts.append(f"[{mark}{translated[pointer]}{mark}]({segment[2]})")
                pointer += 1
            else:  # link
                parts.append(f"[{translated[pointer]}]({segment[2]})")
                pointer += 1
        lines[index] = "".join(parts)

    # Formulas are copied verbatim, but their plain words (often German
    # quantity names) are translated and set upright.
    translate_math_lines(lines, config)

    with open(out_path, "w", encoding="utf-8") as handle:
        handle.write("\n".join(lines))
    return out_path


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def translate_existing(out_root: str, name: str | None, config: dict,
                       force: bool) -> int:
    """Translate the German Markdown files already present under ``out_root``."""
    lang = config.get("to_lang", "fr")
    if name:
        roots = [os.path.join(out_root, name)]
    elif os.path.isdir(out_root):
        roots = [os.path.join(out_root, d) for d in sorted(os.listdir(out_root))]
    else:
        roots = []

    documents: list[str] = []
    for root in roots:
        article_dir = os.path.join(root, "articles")
        if not os.path.isdir(article_dir):
            continue
        for folder in sorted(os.listdir(article_dir)):
            folder_path = os.path.join(article_dir, folder)
            if not os.path.isdir(folder_path):
                continue
            for filename in sorted(os.listdir(folder_path)):
                if filename.endswith(".md") and not filename.endswith(f".{lang}.md"):
                    documents.append(os.path.join(folder_path, filename))

    if not documents:
        print(f"No German .md file found under {out_root!r}.", file=sys.stderr)
        return 1

    print(f"Translating {len(documents)} document(s): de -> {lang} "
          f"({config.get('_label', '')})\n")
    stopped = False
    for md_path in documents:
        out_path = md_path[:-3] + f".{lang}.md"
        if os.path.isfile(out_path) and not force:
            print(f"{os.path.basename(os.path.dirname(md_path))}: (déjà traduit)")
            continue
        before = usage_snapshot()["characters"]
        try:
            translated = translate_markdown(md_path, config, force=force)
            sent = usage_snapshot()["characters"] - before
            print(f"{os.path.basename(os.path.dirname(md_path))}: {translated} "
                  f"({sent} caractères)")
        except QuotaExceededError as error:
            print(f"QUOTA ÉPUISÉ : {error}", file=sys.stderr)
            print("-> arrêt des traductions restantes.", file=sys.stderr)
            stopped = True
            break
        except RuntimeError as error:
            print(f"traduction échouée : {error}", file=sys.stderr)

    used = usage_snapshot()
    print(f"\n{config.get('_label', 'Translation')} : {used['requests']} "
          f"requête(s), {used['characters']} caractères envoyés.")
    return 0 if not stopped else 1


def default_pdf() -> str:
    candidates = sorted(name for name in os.listdir(".")
                        if name.lower().endswith(".pdf"))
    if len(candidates) > 1:
        print(f"Several PDFs found, using {candidates[0]!r}. "
              f"Use --pdf to pick another one:", file=sys.stderr)
        for name in candidates:
            print(f"   - {name}", file=sys.stderr)
    return candidates[0] if candidates else ""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--pdf", default=None,
                        help="source PDF (default: the only *.pdf in the folder)")
    parser.add_argument("--out", default="output",
                        help="output root folder (default: ./output)")
    parser.add_argument("--name", default=None,
                        help="magazine folder name (default: from the PDF file name)")
    parser.add_argument("--min-page", type=int, default=4,
                        help="first page (1-based) that is still an article")
    parser.add_argument("--dpi", type=int, default=300,
                        help="resolution used to re-assemble figures")
    parser.add_argument("--math-engine", default="heuristic",
                        choices=["auto", "heuristic", "pix2tex"],
                        help="maths formula extraction (default: heuristic)")
    parser.add_argument("--translate", action="store_true",
                        help="also write translated Markdown")
    parser.add_argument("--translate-only", action="store_true",
                        help="only translate the existing German .md files "
                             "(no PDF/image regeneration)")
    parser.add_argument("--engine", default="azure",
                        choices=["azure", "deepl", "argos", "libre", "ollama"],
                        help="translation engine (default: azure)")
    parser.add_argument("--to", default=None,
                        help="target language for --translate (default: de->fr)")
    parser.add_argument("--from", dest="from_lang", default="de",
                        help="source language (default: de; 'auto' detects it "
                             "for each document)")
    parser.add_argument("--force-translate", action="store_true",
                        help="re-translate even if the output file already exists")
    parser.add_argument("--azure-params", default=None,
                        help="optional Azure parameters file (endpoint/location "
                             "have built-in defaults)")
    parser.add_argument("--azure-key", default="azurekey.txt",
                        help="file containing the Azure subscription key")
    parser.add_argument("--deepl-key", nargs="+", default=["deeplkey.txt"],
                        metavar="FILE",
                        help="DeepL API key file(s); several may be given for "
                             "automatic fallback (default: deeplkey.txt)")
    parser.add_argument("--libre-url", default=None,
                        help="LibreTranslate endpoint URL")
    parser.add_argument("--libre-key", default="librekey.txt",
                        help="file containing the LibreTranslate API key (optional)")
    parser.add_argument("--ollama-url", default="http://127.0.0.1:11434",
                        help="Ollama endpoint (default: local, e.g. via an SSH tunnel)")
    parser.add_argument("--ollama-model", default="mistral-small3.1:24b",
                        help="Ollama model name")
    parser.add_argument("--ollama-ctx", type=int, default=24576,
                        help="Ollama num_ctx (prompt + response)")
    parser.add_argument("--ollama-timeout", type=int, default=1800,
                        help="HTTP timeout per Ollama request, in seconds")
    parser.add_argument("--ollama-num-predict", type=int, default=12000,
                        help="maximum number of generated tokens")
    parser.add_argument("--ollama-block-chars", type=int, default=5000,
                        help="translate in blocks of about this many characters")
    parser.add_argument("--no-fallback", action="store_true",
                        help="do not fall back to DeepL when Ollama output is invalid")
    args = parser.parse_args(argv)

    trans_config = None
    if args.translate or args.translate_only:
        try:
            trans_config = build_translation_config(
                args.engine, args.azure_params, args.azure_key, to_lang=args.to,
                from_lang=args.from_lang,
                deepl_key_files=args.deepl_key, libre_url=args.libre_url,
                libre_key_file=args.libre_key,
                ollama_url=args.ollama_url, ollama_model=args.ollama_model,
                ollama_ctx=args.ollama_ctx, ollama_timeout=args.ollama_timeout,
                ollama_num_predict=args.ollama_num_predict,
                ollama_block_chars=args.ollama_block_chars)
            if args.engine == "ollama" and not args.no_fallback:
                key_files = [name for name in ("deeplkey.txt", "deeplkey1.txt")
                             if os.path.isfile(name)]
                if key_files:
                    try:
                        trans_config["_fallback"] = build_translation_config(
                            "deepl", to_lang=args.to, from_lang=args.from_lang,
                            deepl_key_files=key_files)
                    except (FileNotFoundError, ValueError) as error:
                        print(f"Fallback DeepL disabled: {error}", file=sys.stderr)
        except (FileNotFoundError, ValueError) as error:
            print(f"Translation disabled: {error}", file=sys.stderr)
            return 1

    if args.translate_only:
        return translate_existing(args.out, args.name, trans_config,
                                  args.force_translate)

    pdf_path = args.pdf or default_pdf()
    if not pdf_path or not os.path.isfile(pdf_path):
        print("No PDF found. Use --pdf <file>.", file=sys.stderr)
        return 1

    try:
        math_engine = set_math_engine(args.math_engine)
    except ValueError as error:
        print(f"Invalid --math-engine: {error}", file=sys.stderr)
        return 1

    doc = fitz.open(pdf_path)
    articles = find_articles(doc, args.min_page)
    if not articles:
        print("No article found in the table of contents.", file=sys.stderr)
        return 1

    magazine = args.name or re.sub(r'[\\/:*?"<>|\s]+', "_",
                                   os.path.splitext(os.path.basename(pdf_path))[0]).strip("_")
    magazine_dir = os.path.join(args.out, magazine)
    pdf_dir = os.path.join(magazine_dir, "pdf")
    art_dir = os.path.join(magazine_dir, "articles")

    print(f"Source      : {pdf_path} ({doc.page_count} pages)")
    print(f"Articles    : {len(articles)}")
    print(f"Output      : {magazine_dir}/")
    print(f"Maths       : {math_engine}")
    if trans_config:
        print(f"Translation : de -> {trans_config.get('to_lang', 'fr')} "
              f"({trans_config.get('_label', '')})")
    print()

    for article in articles:
        article["category"], article["author"] = detect_metadata(doc, article)

    split_pdfs(doc, articles, pdf_dir)

    translation_stopped = False
    for article in articles:
        info = process_article(doc, article, art_dir, args.dpi)
        print(f"[{article['name']}]")
        print(f"    pages   : {article['start']}-{article['end']}")
        print(f"    pdf     : {article['pdf']}")
        print(f"    markdown: {info['md']}")
        print(f"    images  : {info['figures']}")
        if article["category"] or article["author"]:
            print(f"    méta    : Kategorie={article['category']!r} "
                  f"Autor={article['author']!r}")
        if not trans_config or translation_stopped:
            continue
        existing = info["md"][:-3] + f".{trans_config.get('to_lang', 'fr')}.md"
        if os.path.isfile(existing) and not args.force_translate:
            print(f"    traduit : {existing} (déjà traduit)")
            continue
        before = usage_snapshot()["characters"]
        try:
            translated = translate_markdown(info["md"], trans_config,
                                            force=args.force_translate)
            sent = usage_snapshot()["characters"] - before
            print(f"    traduit : {translated} ({sent} caractères)")
        except QuotaExceededError as error:
            print(f"    QUOTA ÉPUISÉ : {error}", file=sys.stderr)
            print("    -> arrêt des traductions pour les articles restants.",
                  file=sys.stderr)
            translation_stopped = True
        except RuntimeError as error:
            print(f"    traduction échouée : {error}", file=sys.stderr)

    if trans_config:
        used = usage_snapshot()
        print(f"\n{trans_config.get('_label', 'Translation')} : "
              f"{used['requests']} requête(s), {used['characters']} caractères envoyés.")

    doc.close()
    print("\nDone.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

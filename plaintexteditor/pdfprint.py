"""Lay plain text out on pages and write it as a PDF -- stdlib only.

This is the print engine: the GUI's *Print…* sends the PDF made here to
CUPS (``lp``), and *Save as PDF…* simply writes it to a file.  Text is
encoded with embedded TrueType fonts (``Type0`` / ``Identity-H`` plus a
``ToUnicode`` map), so any script the installed fonts cover -- Latin,
Greek, Cyrillic, CJK, symbols -- prints correctly and stays searchable /
copyable in the PDF.  Characters no installed font covers print as the
font's "missing glyph" box and are counted in :attr:`PdfResult.missing`.

Not done (plain-text scope): complex-script shaping (Arabic joining,
Indic conjuncts) and bidirectional reordering -- such text prints in
logical order with isolated glyph forms.

    from plaintexteditor import pdfprint
    opts = pdfprint.PrintOptions(title="notes.txt", font_size=10)
    result = pdfprint.render_pdf(text, opts)
    open("notes.pdf", "wb").write(result.data)

100% AI-built, open source, published on QuickOpen (quickopen.ai).
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import time
import unicodedata
import zlib
from dataclasses import dataclass, field

from .errors import PlainTextEditorError
from .ttfont import TrueTypeFont

PAGE_SIZES = {"a4": (595.28, 841.89), "letter": (612.0, 792.0)}
MIN_PRINT_FONT, MAX_PRINT_FONT = 6, 36
MARGIN = 54.0                    # 0.75 in on every side
HEADER_SIZE = 8.5
LEADING = 1.25                   # line height = font size x LEADING

MONO_FONTS = ("DejaVuSansMono.ttf", "LiberationMono-Regular.ttf",
              "NotoSansMono-Regular.ttf", "UbuntuMono-R.ttf",
              "FreeMono.ttf", "consola.ttf", "cour.ttf", "Menlo.ttc")
SANS_FONTS = ("DejaVuSans.ttf", "LiberationSans-Regular.ttf",
              "NotoSans-Regular.ttf", "Ubuntu-R.ttf", "FreeSans.ttf",
              "segoeui.ttf", "arial.ttf", "Helvetica.ttc")
FALLBACK_FONTS = ("DejaVuSans.ttf", "DejaVuSansMono.ttf", "FreeSerif.ttf",
                  "FreeSans.ttf", "NotoSans-Regular.ttf",
                  "NotoSansSymbols2-Regular.ttf",
                  "DroidSansFallbackFull.ttf", "DroidSansFallback.ttf",
                  "wqy-microhei.ttc", "wqy-zenhei.ttc",
                  "NotoSansArabic-Regular.ttf", "NotoSansHebrew-Regular.ttf",
                  "NotoSansDevanagari-Regular.ttf", "NotoSansThai-Regular.ttf",
                  "seguisym.ttf", "segoeui.ttf", "arial.ttf", "msyh.ttc",
                  "msgothic.ttc", "simsun.ttc", "malgun.ttf", "Nirmala.ttf",
                  "arialuni.ttf", "tahoma.ttf",
                  # CFF-flavoured (embedded whole -- large, so last)
                  "NotoSansCJK-Regular.ttc", "NotoSansMonoCJK-Regular.ttc",
                  "NotoSerifCJK-Regular.ttc", "NotoSansCJKsc-Regular.otf")

_CTRL = re.compile(r"[\x00-\x08\x0b\x0d-\x1f\x7f]")


@dataclass
class PrintOptions:
    """Everything that shapes the printed page (all have sane defaults)."""
    title: str = "Untitled"
    font_size: float = 10.0
    mono: bool = True
    wrap_words: bool = True       # False: break long lines at the margin
    header: bool = True           # file name + "page n of N" at the top
    paper: str = "a4"             # "a4" | "letter"
    tab_width: int = 4
    pages: str = ""               # "" = all, else e.g. "1-3, 5"
    copies: int = 1               # used by the printer path only
    font_path: str = None         # force the primary font (tests/env)

    def validated(self):
        if self.paper not in PAGE_SIZES:
            raise PlainTextEditorError(f"unknown paper size: {self.paper}")
        try:
            size = float(self.font_size)
        except (TypeError, ValueError):
            raise PlainTextEditorError("font size must be a number") from None
        if not MIN_PRINT_FONT <= size <= MAX_PRINT_FONT:
            raise PlainTextEditorError(
                f"font size must be {MIN_PRINT_FONT}–{MAX_PRINT_FONT} pt")
        try:
            copies = int(self.copies)
        except (TypeError, ValueError):
            raise PlainTextEditorError("copies must be a whole number") \
                from None
        if not 1 <= copies <= 99:
            raise PlainTextEditorError("copies must be 1–99")
        self.font_size, self.copies = size, copies
        return self


@dataclass
class PdfResult:
    data: bytes
    pages: int                    # pages in the PDF
    total_pages: int              # pages the whole document lays out to
    missing: int = 0              # characters printed as the missing box
    fonts: list = field(default_factory=list)


def default_paper():
    """US-letter locales get Letter, everyone else A4."""
    loc = (os.environ.get("LC_PAPER") or os.environ.get("LC_ALL")
           or os.environ.get("LANG") or "")
    if re.match(r"^[a-z]{2,3}_(US|CA|MX|PH|CL|CO|VE|PR)\b", loc):
        return "letter"
    return "a4"


# ---------------------------------------------------------------------------
# page ranges
# ---------------------------------------------------------------------------
def parse_page_range(spec, total):
    """``"1-3, 5, 8-"`` -> sorted 1-based page numbers within *total*."""
    spec = (spec or "").strip()
    if not spec or spec.lower() == "all":
        return list(range(1, total + 1))
    pages = set()
    for part in spec.replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        m = re.fullmatch(r"(\d*)\s*-\s*(\d*)", part)
        try:
            if m:
                a = int(m.group(1)) if m.group(1) else 1
                b = int(m.group(2)) if m.group(2) else total
            else:
                a = b = int(part)
        except ValueError:
            raise PlainTextEditorError(
                f"bad page range '{part}' — use e.g. 1-3, 5") from None
        if a < 1 or b < a:
            raise PlainTextEditorError(
                f"bad page range '{part}' — use e.g. 1-3, 5")
        pages.update(p for p in range(a, b + 1) if p <= total)
    if not pages:
        raise PlainTextEditorError(
            f"no such pages — the document has {total} page(s)")
    return sorted(pages)


# ---------------------------------------------------------------------------
# font discovery
# ---------------------------------------------------------------------------
def font_dirs():
    """Directories searched for fonts (``PLAINTEXTEDITOR_FONT_DIRS`` first)."""
    extra = os.environ.get("PLAINTEXTEDITOR_FONT_DIRS", "")
    dirs = [d for d in extra.split(os.pathsep) if d]
    if os.name == "nt":
        win = os.environ.get("WINDIR") or r"C:\Windows"
        dirs.append(os.path.join(win, "Fonts"))
        local = os.environ.get("LOCALAPPDATA")
        if local:
            dirs.append(os.path.join(local, "Microsoft", "Windows", "Fonts"))
    elif sys.platform == "darwin":
        dirs += ["/System/Library/Fonts", "/System/Library/Fonts/Supplemental",
                 "/Library/Fonts", os.path.expanduser("~/Library/Fonts")]
    else:
        dirs += ["/usr/share/fonts", "/usr/local/share/fonts",
                 os.path.expanduser("~/.local/share/fonts"),
                 os.path.expanduser("~/.fonts")]
    return [d for d in dirs if os.path.isdir(d)]


_INDEX = None


def _font_index():
    """basename (lower-case) -> path for every .ttf/.ttc we can see."""
    global _INDEX
    if _INDEX is None:
        idx = {}
        for root in font_dirs():
            for dirpath, _dirs, files in os.walk(root):
                for f in files:
                    if f.lower().endswith((".ttf", ".ttc", ".otf")):
                        idx.setdefault(f.lower(), os.path.join(dirpath, f))
        _INDEX = idx
    return _INDEX


def _load(path):
    try:
        f = TrueTypeFont(path)
    except PlainTextEditorError:
        return None
    return f if f.embeddable else None


def _fc_fonts_for(ch):
    """Ask fontconfig (Linux) for TrueType files covering *ch*."""
    exe = shutil.which("fc-list")
    if not exe:
        return []
    try:
        out = subprocess.run(
            [exe, "--format", "%{file}\n", ":charset=%x" % ord(ch)],
            capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    files = [ln for ln in out.splitlines()
             if ln.lower().endswith((".ttf", ".ttc", ".otf"))]
    # prefer regular faces
    files.sort(key=lambda p: (any(w in os.path.basename(p).lower() for w in
                                  ("bold", "italic", "oblique", "light",
                                   "thin", "black")), len(p)))
    return files[:4]


class FontSet:
    """The primary font plus lazily-loaded fallbacks, per-char resolution."""

    def __init__(self, mono=True, primary_path=None):
        self.fonts = []
        self._seen = set()
        self._cache = {}
        self._fallbacks = None
        self._fc_queries = 0
        primary_path = primary_path or os.environ.get(
            "PLAINTEXTEDITOR_PRINT_FONT")
        if primary_path:
            f = TrueTypeFont(primary_path)
            self._add(f)
        else:
            idx = _font_index()
            for name in (MONO_FONTS if mono else SANS_FONTS) + \
                    (SANS_FONTS if mono else MONO_FONTS):
                p = idx.get(name.lower())
                f = _load(p) if p else None
                if f:
                    self._add(f)
                    break
        if not self.fonts:
            raise PlainTextEditorError(
                "no usable TrueType font found for printing — install a "
                "font package such as fonts-dejavu-core")

    def _add(self, f):
        key = os.path.realpath(f.path)
        if key in self._seen:
            return None
        self._seen.add(key)
        self.fonts.append(f)
        return len(self.fonts) - 1

    def _fallback_iter(self):
        if self._fallbacks is None:
            idx = _font_index() if not os.environ.get(
                "PLAINTEXTEDITOR_PRINT_NO_FALLBACK") else {}
            self._fallbacks = [idx[n.lower()] for n in FALLBACK_FONTS
                               if n.lower() in idx]
        return self._fallbacks

    def resolve(self, ch):
        """(font index, glyph id) for *ch*; (0, 0) when nothing covers it."""
        hit = self._cache.get(ch)
        if hit is not None:
            return hit
        for i, f in enumerate(self.fonts):
            if f.has(ch):
                self._cache[ch] = (i, f.glyph(ch))
                return self._cache[ch]
        hit = (0, 0)
        if ord(ch) > 0x7f and unicodedata.category(ch) not in ("Zs", "Cc"):
            hit = self._load_covering(ch) or hit
        self._cache[ch] = hit
        return hit

    def _load_covering(self, ch):
        while self._fallback_iter():
            path = self._fallbacks.pop(0)
            if os.path.realpath(path) in self._seen:
                continue
            f = _load(path)
            if f is None:
                continue
            i = self._add(f)
            if f.has(ch):
                return (i, f.glyph(ch))
        if self._fc_queries < 24 and not os.environ.get(
                "PLAINTEXTEDITOR_PRINT_NO_FALLBACK"):
            self._fc_queries += 1
            for path in _fc_fonts_for(ch):
                if os.path.realpath(path) in self._seen:
                    continue
                f = _load(path)
                if f and f.has(ch):
                    i = self._add(f)
                    return (i, f.glyph(ch))
        return None


# ---------------------------------------------------------------------------
# layout
# ---------------------------------------------------------------------------
def _clean_line(line, tab_width):
    line = _CTRL.sub("\ufffd", line)
    if "\t" in line:
        line = line.expandtabs(max(1, int(tab_width)))
    return line


def layout(text, opts, fontset):
    """Split *text* into pages -> list of pages, each a list of lines."""
    width, height = PAGE_SIZES[opts.paper]
    size = opts.font_size
    max_w = width - 2 * MARGIN
    top = height - MARGIN - (HEADER_SIZE * 2.4 if opts.header else 0)
    per_page = max(1, int((top - MARGIN) // (size * LEADING)))
    scale = size / 1000.0
    widths = {}

    def w(ch):
        v = widths.get(ch)
        if v is None:
            fi, gid = fontset.resolve(ch)
            v = widths[ch] = fontset.fonts[fi].advance(gid) * scale
        return v

    def wrap(line):
        out = []
        while line:
            acc, cut = 0.0, len(line)
            for i, ch in enumerate(line):
                acc += w(ch)
                if acc > max_w and i > 0:
                    cut = i
                    break
            if cut == len(line):
                out.append(line)
                break
            brk = cut
            if opts.wrap_words:
                sp = max(line.rfind(" ", 0, cut + 1),
                         line.rfind("-", 0, cut))
                if sp > 0:
                    brk = sp + 1
            # never split a base char from its combining marks
            while 0 < brk < len(line) and unicodedata.combining(line[brk]):
                brk -= 1
            brk = brk or cut
            out.append(line[:brk].rstrip(" ") if opts.wrap_words
                       else line[:brk])
            line = line[brk:]
            if opts.wrap_words:
                line = line.lstrip(" ") or ""
        return out or [""]

    pages, cur = [], []
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    if text.endswith("\n"):
        text = text[:-1]
    for raw in text.split("\n"):
        chunks = raw.split("\f")
        for k, chunk in enumerate(chunks):
            if k > 0:                         # form feed = new page
                pages.append(cur)
                cur = []
            for ln in wrap(_clean_line(chunk, opts.tab_width)):
                if len(cur) >= per_page:
                    pages.append(cur)
                    cur = []
                cur.append(ln)
    pages.append(cur)
    return pages


# ---------------------------------------------------------------------------
# PDF writer
# ---------------------------------------------------------------------------
def _pdf_text(s):
    """A PDF text string (Info dict): ASCII literal or UTF-16BE hex."""
    try:
        s.encode("ascii")
        esc = s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        return "(" + esc + ")"
    except UnicodeEncodeError:
        return "<FEFF" + s.encode("utf-16-be").hex().upper() + ">"


def _tounicode(code_to_text):
    lines = ["/CIDInit /ProcSet findresource begin", "12 dict begin",
             "begincmap",
             "/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) "
             "/Supplement 0 >> def",
             "/CMapName /Adobe-Identity-UCS def", "/CMapType 2 def",
             "1 begincodespacerange", "<0000> <FFFF>", "endcodespacerange"]
    items = sorted(code_to_text.items())
    for i in range(0, len(items), 100):
        chunk = items[i:i + 100]
        lines.append("%d beginbfchar" % len(chunk))
        for gid, txt in chunk:
            lines.append("<%04X> <%s>" % (gid,
                                          txt.encode("utf-16-be").hex()
                                          .upper()))
        lines.append("endbfchar")
    lines += ["endcmap", "CMapName currentdict /CMap defineresource pop",
              "end", "end"]
    return "\n".join(lines).encode("ascii")


class _Pdf:
    def __init__(self):
        self.objs = []

    def reserve(self):
        self.objs.append(None)
        return len(self.objs)

    def put(self, num, body):
        self.objs[num - 1] = body if isinstance(body, bytes) else \
            body.encode("latin-1")

    def add(self, body):
        n = self.reserve()
        self.put(n, body)
        return n

    def stream(self, data, extra="", compress=True):
        if compress:
            data = zlib.compress(data, 6)
            extra += " /Filter /FlateDecode"
        return self.add(b"<< /Length %d%s >>\nstream\n" %
                        (len(data), extra.encode("latin-1")) + data +
                        b"\nendstream")

    def output(self, root, info):
        out = bytearray(b"%PDF-1.6\n%\xe2\xe3\xcf\xd3\n")
        offsets = []
        for i, body in enumerate(self.objs, 1):
            offsets.append(len(out))
            out += b"%d 0 obj\n" % i + body + b"\nendobj\n"
        xref = len(out)
        out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(self.objs) + 1)
        for off in offsets:
            out += b"%010d 00000 n \n" % off
        out += (b"trailer\n<< /Size %d /Root %d 0 R /Info %d 0 R >>\n"
                b"startxref\n%d\n%%%%EOF\n" %
                (len(self.objs) + 1, root, info, xref))
        return bytes(out)


def render_pdf(text, opts=None, now=None):
    """Render *text* with *opts* -> :class:`PdfResult` (PDF bytes)."""
    opts = (opts or PrintOptions()).validated()
    fs = FontSet(mono=opts.mono, primary_path=opts.font_path)
    pages = layout(text, opts, fs)
    total = len(pages)
    chosen = parse_page_range(opts.pages, total)
    width, height = PAGE_SIZES[opts.paper]
    size = opts.font_size
    used = {}                                  # font idx -> {gid: text}
    missing = 0

    def show(chars, x, y, fsize, ops):
        """Emit runs of *chars* starting at (x, y), switching fonts."""
        nonlocal missing
        run_font, run, run_x = None, [], x
        scale = fsize / 1000.0

        def flush():
            if run:
                ops.append("/F%d %.2f Tf 1 0 0 1 %.2f %.2f Tm <%s> Tj" % (
                    run_font + 1, fsize, run_x, y,
                    "".join("%04X" % g for g in run)))

        for ch in chars:
            fi, gid = fs.resolve(ch)
            if gid == 0 and ch != " ":
                missing += 1
            font = fs.fonts[fi]
            code = font.code(gid)
            used.setdefault(fi, {})
            if gid:
                used[fi].setdefault(code, (gid, ch))
            if fi != run_font:
                flush()
                run_font, run, run_x = fi, [], x
            run.append(code)
            x += fs.fonts[fi].advance(gid) * scale
        flush()
        return x

    def text_width(s, fsize):
        return sum(fs.fonts[fi].advance(g) for fi, g in
                   (fs.resolve(c) for c in s)) * fsize / 1000.0

    pdf = _Pdf()
    pages_obj = pdf.reserve()
    page_objs = []
    contents = []
    for pno in chosen:
        ops = ["BT"]
        y = height - MARGIN
        if opts.header:
            hy = y - HEADER_SIZE
            label = "Page %d of %d" % (pno, total)
            avail = width - 2 * MARGIN - text_width(label, HEADER_SIZE) - 18
            title = opts.title or ""
            while title and text_width(title, HEADER_SIZE) > avail:
                title = title[:-2] + "…" if len(title) > 2 else ""
            show(title, MARGIN, hy, HEADER_SIZE, ops)
            show(label, width - MARGIN - text_width(label, HEADER_SIZE), hy,
                 HEADER_SIZE, ops)
            y = height - MARGIN - HEADER_SIZE * 2.4
        y -= size                      # first baseline
        for line in pages[pno - 1]:
            if line:
                show(line, MARGIN, y, size, ops)
            y -= size * LEADING
        ops.append("ET")
        if opts.header:
            ly = height - MARGIN - HEADER_SIZE * 1.6
            ops.append("0.6 G 0.4 w %.2f %.2f m %.2f %.2f l S" % (
                MARGIN, ly, width - MARGIN, ly))
        contents.append("\n".join(ops).encode("latin-1"))

    font_refs = {}
    for fi in sorted(used):
        f = fs.fonts[fi]
        cmap = used[fi]                         # code -> (gid, char)
        key, subtype, prog = f.font_program([g for g, _c in cmap.values()])
        if subtype:
            ff = pdf.stream(prog, " /Subtype /%s" % subtype)
        else:
            ff = pdf.stream(prog, " /Length1 %d" % len(prog))
        tag = "QOPTE" + chr(65 + fi % 26)
        base = "%s+%s" % (tag, f.ps_name)
        flags = 4 | (1 if f.fixed_pitch else 0)       # symbolic (+fixed)
        k = 1000.0 / f.units_per_em
        desc = pdf.add(
            "<< /Type /FontDescriptor /FontName /%s /Flags %d "
            "/FontBBox [%d %d %d %d] /ItalicAngle %.1f /Ascent %d "
            "/Descent %d /CapHeight %d /StemV 80 /%s %d 0 R >>" % (
                base, flags, f.bbox[0] * k, f.bbox[1] * k, f.bbox[2] * k,
                f.bbox[3] * k, f.italic_angle, f.ascent * k, f.descent * k,
                f.cap_height * k, key, ff))
        w = " ".join("%d [%d]" % (code, round(f.advance(g)))
                     for code, (g, _c) in sorted(cmap.items()))
        cid = pdf.add(
            "<< /Type /Font /Subtype /%s /BaseFont /%s "
            "/CIDSystemInfo << /Registry (Adobe) /Ordering (Identity) "
            "/Supplement 0 >> /FontDescriptor %d 0 R /DW %d /W [%s]%s >>" % (
                "CIDFontType0" if f.cff else "CIDFontType2", base, desc,
                round(f.advance(0)), w,
                "" if f.cff else " /CIDToGIDMap /Identity"))
        tu = pdf.stream(_tounicode({c: ch for c, (_g, ch) in cmap.items()}))
        font_refs[fi] = pdf.add(
            "<< /Type /Font /Subtype /Type0 /BaseFont /%s /Encoding "
            "/Identity-H /DescendantFonts [%d 0 R] /ToUnicode %d 0 R >>" % (
                base, cid, tu))
    res = "<< /Font << %s >> >>" % " ".join(
        "/F%d %d 0 R" % (fi + 1, ref) for fi, ref in font_refs.items())
    for data in contents:
        c = pdf.stream(data)
        page_objs.append(pdf.add(
            "<< /Type /Page /Parent %d 0 R /MediaBox [0 0 %.2f %.2f] "
            "/Resources %s /Contents %d 0 R >>" % (pages_obj, width, height,
                                                   res, c)))
    pdf.put(pages_obj, "<< /Type /Pages /Kids [%s] /Count %d >>" % (
        " ".join("%d 0 R" % p for p in page_objs), len(page_objs)))
    root = pdf.add("<< /Type /Catalog /Pages %d 0 R >>" % pages_obj)
    stamp = time.strftime("D:%Y%m%d%H%M%SZ", time.gmtime(now))
    info = pdf.add("<< /Title %s /Producer (Plain Text Editor - QuickOpen) "
                   "/CreationDate (%s) >>" % (
                       _pdf_text(opts.title or "Untitled"), stamp))
    return PdfResult(data=pdf.output(root, info), pages=len(page_objs),
                     total_pages=total, missing=missing,
                     fonts=[fs.fonts[i].path for i in sorted(used)])


def write_pdf(path, text, opts=None):
    """Render and write a PDF to *path*; returns the :class:`PdfResult`."""
    result = render_pdf(text, opts)
    tmp = path + ".part"
    try:
        with open(tmp, "wb") as fh:
            fh.write(result.data)
        os.replace(tmp, path)
    except OSError as exc:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise PlainTextEditorError(
            f"cannot write {path}: {exc.strerror or exc}") from None
    return result

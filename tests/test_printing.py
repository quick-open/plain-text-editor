"""Printing: TrueType subsetting, PDF layout/output, CUPS + Windows paths.

Deterministic everywhere: the PDF tests use the bundled DejaVu Sans Mono
subset (tests/fixtures) with system fallbacks disabled, and CUPS is faked
with tiny ``lp``/``lpstat`` scripts (POSIX only; skipped on Windows).
"""

import os
import re
import struct
import sys
import zlib

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from plaintexteditor import PlainTextEditorError, pdfprint, printing  # noqa
from plaintexteditor import __main__ as cli  # noqa: E402
from plaintexteditor.ttfont import TrueTypeFont  # noqa: E402

FIXTURE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                       "fixtures", "DejaVuSansMono-subset.ttf")
posix_only = pytest.mark.skipif(os.name == "nt", reason="fake CUPS scripts")


@pytest.fixture(autouse=True)
def fixed_font(monkeypatch):
    monkeypatch.setenv("PLAINTEXTEDITOR_PRINT_FONT", FIXTURE)
    monkeypatch.setenv("PLAINTEXTEDITOR_PRINT_NO_FALLBACK", "1")


def opts(**kw):
    kw.setdefault("title", "notes.txt")
    return pdfprint.PrintOptions(**kw)


# ---------------------------------------------------------------------------
# a tiny PDF reader, enough to check what we wrote
# ---------------------------------------------------------------------------
def pdf_objects(data):
    objs = {}
    for m in re.finditer(rb"(\d+) 0 obj\n(.*?)\nendobj", data, re.S):
        objs[int(m.group(1))] = m.group(2)
    return objs


def stream_of(obj):
    m = re.search(rb"stream\n(.*)\nendstream", obj, re.S)
    raw = m.group(1)
    return zlib.decompress(raw) if b"/FlateDecode" in obj else raw


def page_texts(data):
    """Decode every page back to text via each font's ToUnicode map."""
    objs = pdf_objects(data)
    fonts = {}
    for num, body in objs.items():
        if b"/Subtype /Type0" in body:
            tu = int(re.search(rb"/ToUnicode (\d+) 0 R", body).group(1))
            cmap = {}
            for code, uni in re.findall(rb"<([0-9A-F]{4})> <([0-9A-F]+)>",
                                        stream_of(objs[tu])):
                cmap[int(code, 16)] = bytes.fromhex(
                    uni.decode()).decode("utf-16-be")
            fonts[num] = cmap
    pages = []
    kids = re.search(rb"/Kids \[([^\]]*)\]",
                     [b for b in objs.values() if b"/Type /Pages" in b][0])
    for ref in re.findall(rb"(\d+) 0 R", kids.group(1)):
        page = objs[int(ref)]
        fmap = {int(a): int(b) for a, b in
                re.findall(rb"/F(\d+) (\d+) 0 R", page)}
        content = stream_of(objs[int(re.search(rb"/Contents (\d+) 0 R",
                                               page).group(1))])
        lines, last_y = [], None
        for fnum, y, hexs in re.findall(
                rb"/F(\d+) [\d.]+ Tf 1 0 0 1 [\d.]+ ([\d.]+) Tm <([0-9A-F]*)>",
                content):
            cmap = fonts[fmap[int(fnum)]]
            txt = "".join(cmap.get(int(hexs[i:i + 4], 16), "�")
                          for i in range(0, len(hexs), 4))
            if y == last_y:
                lines[-1] += txt
            else:
                lines.append(txt)
            last_y = y
        pages.append(lines)
    return pages


# ---------------------------------------------------------------------------
# TrueType
# ---------------------------------------------------------------------------
def test_font_reads_metrics_and_cmap():
    f = TrueTypeFont(FIXTURE)
    assert f.units_per_em == 2048 and f.fixed_pitch and not f.cff
    assert f.has("A") and f.has("Ж") and f.has("λ") and not f.has("中")
    assert f.advance(f.glyph("A")) == f.advance(f.glyph("W")) > 500
    assert f.code(f.glyph("A")) == f.glyph("A")   # TrueType: code == gid


def test_subset_keeps_ids_and_composite_components():
    f = TrueTypeFont(FIXTURE)
    gid = f.glyph("é")
    sub = f.subset([gid])
    tmp_font = TrueTypeFont.__new__(TrueTypeFont)
    tmp_font.path = "subset"
    tmp_font._parse(sub, 0)
    assert tmp_font.num_glyphs == f.num_glyphs
    assert tmp_font.glyph("é") == gid
    offs = tmp_font._glyph_ranges()
    data = tmp_font.tables[b"glyf"][offs[gid]:offs[gid + 1]]
    assert data, "used glyph kept"
    a = tmp_font.glyph("A")
    assert offs[a] == offs[a + 1], "unused glyph emptied"
    if struct.unpack_from(">h", data, 0)[0] < 0:          # composite
        comp = struct.unpack_from(">H", data, 12)[0]
        assert offs[comp + 1] > offs[comp], "component kept"
    # the sfnt checksum adjustment makes the whole font sum to the magic
    padded = sub + b"\0" * (-len(sub) % 4)
    total = sum(struct.unpack(">%dL" % (len(padded) // 4), padded))
    assert total & 0xFFFFFFFF == 0xB1B0AFBA


def test_bad_font_is_a_clean_error(tmp_path):
    p = tmp_path / "x.ttf"
    p.write_bytes(b"not a font at all")
    with pytest.raises(PlainTextEditorError):
        TrueTypeFont(str(p))
    with pytest.raises(PlainTextEditorError):
        TrueTypeFont(str(tmp_path / "missing.ttf"))


CJK_DIR = os.environ.get("PLAINTEXTEDITOR_TEST_CJK_DIR",
                         "/usr/share/fonts/opentype/noto")


@pytest.mark.skipif(not os.path.exists(
    os.path.join(CJK_DIR, "NotoSansCJK-Regular.ttc")),
    reason="needs Noto Sans CJK (CFF) installed")
def test_cff_cjk_font_embeds_by_cid(monkeypatch):
    monkeypatch.delenv("PLAINTEXTEDITOR_PRINT_NO_FALLBACK")
    monkeypatch.setenv("PLAINTEXTEDITOR_FONT_DIRS", CJK_DIR)
    monkeypatch.setattr(pdfprint, "_INDEX", None)
    res = pdfprint.render_pdf("中文测试 日本語 한국어\n", opts())
    assert res.missing == 0
    assert any("CJK" in p for p in res.fonts)
    assert b"/CIDFontType0C" in res.data
    assert page_texts(res.data)[0][1] == "中文测试 日本語 한국어"


# ---------------------------------------------------------------------------
# layout + PDF
# ---------------------------------------------------------------------------
def test_pdf_round_trips_utf8_text():
    text = "Hello wörld — Ελληνικά, Русский текст €\n\tindented\nlast"
    res = pdfprint.render_pdf(text, opts())
    assert res.data.startswith(b"%PDF-1.") and res.data.rstrip().endswith(
        b"%%EOF")
    assert res.pages == res.total_pages == 1 and res.missing == 0
    lines = page_texts(res.data)[0]
    assert lines[0] == "notes.txt" + "Page 1 of 1"     # one header row
    assert lines[1:] == ["Hello wörld — Ελληνικά, Русский текст €",
                         "    indented", "last"]
    assert b"/FontFile2" in res.data and b"/Identity-H" in res.data


def test_unicode_title_in_info_dict():
    res = pdfprint.render_pdf("x", opts(title="Ж.txt"))
    assert b"/Title <FEFF0416002E007400780074>" in res.data


def test_missing_glyphs_are_counted_not_fatal():
    res = pdfprint.render_pdf("abc 中文\n", opts())
    assert res.missing == 2 and res.pages == 1


def test_word_wrap_vs_char_wrap():
    words = " ".join(["alpha"] * 40)
    o = opts(font_size=10)
    fs = pdfprint.FontSet(primary_path=FIXTURE)
    wrapped = pdfprint.layout(words, o, fs)[0]
    assert len(wrapped) > 1
    assert all(ln == ln.strip() and set(ln.split()) == {"alpha"}
               for ln in wrapped)
    o2 = opts(font_size=10, wrap_words=False)
    hard = pdfprint.layout(words, o2, fs)[0]
    assert "".join(hard) == words           # nothing lost, nothing added
    assert any(not ln.endswith(("alpha", " ")) for ln in hard[:-1])


def test_long_unbreakable_line_still_wraps():
    fs = pdfprint.FontSet(primary_path=FIXTURE)
    lines = pdfprint.layout("x" * 500, opts(), fs)[0]
    assert "".join(lines) == "x" * 500 and len(lines) > 3


def test_pagination_form_feed_and_ranges():
    text = "\n".join(f"line {i}" for i in range(200))
    res = pdfprint.render_pdf(text, opts(font_size=10))
    assert res.total_pages == res.pages >= 3
    some = pdfprint.render_pdf(text, opts(font_size=10, pages="2-3"))
    assert some.pages == 2 and some.total_pages == res.total_pages
    p = page_texts(some.data)
    assert p[0][0] == f"notes.txtPage 2 of {res.total_pages}"
    ff = pdfprint.render_pdf("one\fTwo\nthree", opts(header=False))
    assert page_texts(ff.data) == [["one"], ["Two", "three"]]


def test_parse_page_range():
    assert pdfprint.parse_page_range("", 4) == [1, 2, 3, 4]
    assert pdfprint.parse_page_range("1-2, 4", 4) == [1, 2, 4]
    assert pdfprint.parse_page_range("3-", 5) == [3, 4, 5]
    assert pdfprint.parse_page_range("2-9", 3) == [2, 3]
    for bad in ("x", "3-1", "0"):
        with pytest.raises(PlainTextEditorError):
            pdfprint.parse_page_range(bad, 4)
    with pytest.raises(PlainTextEditorError, match="has 2 page"):
        pdfprint.parse_page_range("5", 2)


def test_option_validation():
    for kw in ({"font_size": 2}, {"copies": 0}, {"paper": "a5"},
               {"font_size": "big"}):
        with pytest.raises(PlainTextEditorError):
            pdfprint.render_pdf("x", opts(**kw))


def test_letter_and_a4_media_boxes():
    a4 = pdfprint.render_pdf("x", opts(paper="a4")).data
    lt = pdfprint.render_pdf("x", opts(paper="letter")).data
    assert b"/MediaBox [0 0 595.28 841.89]" in a4
    assert b"/MediaBox [0 0 612.00 792.00]" in lt


def test_default_paper_follows_locale(monkeypatch):
    for k in ("LC_PAPER", "LC_ALL"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("LANG", "en_US.UTF-8")
    assert pdfprint.default_paper() == "letter"
    monkeypatch.setenv("LANG", "de_DE.UTF-8")
    assert pdfprint.default_paper() == "a4"


def test_write_pdf_and_unwritable_target(tmp_path):
    out = tmp_path / "o.pdf"
    pdfprint.write_pdf(str(out), "hi", opts())
    assert out.read_bytes().startswith(b"%PDF")
    blocker = tmp_path / "file"
    blocker.write_text("x")
    with pytest.raises(PlainTextEditorError, match="cannot write"):
        pdfprint.write_pdf(str(blocker / "o.pdf"), "hi", opts())


def test_optional_pypdf_reads_it(tmp_path):
    pypdf = pytest.importorskip("pypdf")
    out = tmp_path / "o.pdf"
    pdfprint.write_pdf(str(out), "Grüße Ελλάδα\nzwei", opts())
    txt = pypdf.PdfReader(str(out)).pages[0].extract_text()
    assert "Grüße Ελλάδα" in txt and "zwei" in txt


# ---------------------------------------------------------------------------
# CUPS (faked)
# ---------------------------------------------------------------------------
def test_parse_lpstat():
    assert printing.parse_lpstat_printers("Office\nPDF\n") == ["Office",
                                                               "PDF"]
    out = ("printer Office is idle.  enabled since Mon\n"
           "\tForm mounted:\nprinter PDF disabled since x -\n")
    assert printing.parse_lpstat_printers(out) == ["Office", "PDF"]
    assert printing.parse_lpstat_default(
        "system default destination: PDF\n") == "PDF"
    assert printing.parse_lpstat_default(
        "no system default destination\n") is None


def _script(path, body):
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)
    return str(path)


@pytest.fixture()
def fake_cups(tmp_path, monkeypatch):
    log = tmp_path / "lp.log"
    copy = tmp_path / "spooled.pdf"
    monkeypatch.setenv("PLAINTEXTEDITOR_LPSTAT", _script(
        tmp_path / "lpstat",
        'case "$1" in -e) printf "Office\\nPDF\\n";; '
        '-d) echo "system default destination: PDF";; esac\n'))
    monkeypatch.setenv("PLAINTEXTEDITOR_LP", _script(
        tmp_path / "lp",
        f'echo "$@" > "{log}"\nfor a; do last="$a"; done\n'
        f'cp "$last" "{copy}"\necho "request id is PDF-7 (1 file(s))"\n'))
    monkeypatch.setattr(printing, "IS_WINDOWS", False)
    return log, copy


@posix_only
def test_list_printers_from_cups(fake_cups):
    assert printing.list_printers() == (["Office", "PDF"], "PDF")


@posix_only
def test_print_sends_pdf_to_lp_and_cleans_up(fake_cups):
    log, copy = fake_cups
    msg = printing.print_text("Привет, мир\n", "Office",
                              opts(copies=2, paper="letter"))
    assert "job PDF-7" in msg and "Office" in msg
    argv = log.read_text().split()
    assert argv[:6] == ["-d", "Office", "-n", "2", "-t", "notes.txt"]
    assert "media=Letter" in argv and "--" in argv
    assert not os.path.exists(argv[-1]), "temp PDF removed after lp"
    assert page_texts(copy.read_bytes())[0][1] == "Привет, мир"


@posix_only
def test_scheduler_down_is_friendly(tmp_path, monkeypatch):
    monkeypatch.setattr(printing, "IS_WINDOWS", False)
    monkeypatch.setenv("PLAINTEXTEDITOR_LPSTAT", _script(
        tmp_path / "lpstat",
        'echo "lpstat: Scheduler is not running." >&2; exit 1\n'))
    with pytest.raises(PlainTextEditorError, match="CUPS"):
        printing.list_printers()


@posix_only
def test_lp_failure_is_friendly(tmp_path, monkeypatch):
    monkeypatch.setattr(printing, "IS_WINDOWS", False)
    monkeypatch.setenv("PLAINTEXTEDITOR_LP", _script(
        tmp_path / "lp",
        'echo "lp: The printer or class does not exist." >&2; exit 1\n'))
    with pytest.raises(PlainTextEditorError, match="no longer exists"):
        printing.print_text("x", "Gone", opts())


def test_no_cups_installed_is_friendly(monkeypatch):
    monkeypatch.setattr(printing, "IS_WINDOWS", False)
    monkeypatch.setattr(printing, "_tool", lambda name: None)
    with pytest.raises(PlainTextEditorError, match="cups-client"):
        printing.list_printers()
    with pytest.raises(PlainTextEditorError, match="Save as PDF"):
        printing.print_text("x", None, opts())


def test_windows_path_uses_shell_verbs(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(printing, "IS_WINDOWS", True)
    monkeypatch.setattr(printing.tempfile, "gettempdir",
                        lambda: str(tmp_path))
    monkeypatch.setattr(printing.os, "startfile",
                        lambda *a: calls.append(a), raising=False)
    msg = printing.print_text("Zeile 1\nÜmlaut 中文", "HP LaserJet",
                              opts(copies=2, title="a:b.txt"))
    assert "HP LaserJet" in msg and len(calls) == 2
    path, verb, arg = calls[0]
    assert verb == "printto" and arg == '"HP LaserJet"'
    assert os.path.basename(path).startswith("a_b-")
    with open(path, "rb") as fh:
        raw = fh.read()
    assert raw.startswith(b"\xef\xbb\xbf")                 # UTF-8 BOM
    assert raw[3:].decode("utf-8").replace("\r\n", "\n") == \
        "Zeile 1\nÜmlaut 中文"
    calls.clear()
    printing.print_text("x", None, opts())
    assert calls[0][1] == "print"


def test_windows_print_error_is_friendly(tmp_path, monkeypatch):
    def boom(*_a):
        raise OSError(1155, "No application is associated")
    monkeypatch.setattr(printing, "IS_WINDOWS", True)
    monkeypatch.setattr(printing.tempfile, "gettempdir",
                        lambda: str(tmp_path))
    monkeypatch.setattr(printing.os, "startfile", boom, raising=False)
    with pytest.raises(PlainTextEditorError, match="Save as PDF"):
        printing.print_text("x", None, opts())


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def test_cli_pdf(tmp_path, capsys):
    src = tmp_path / "n.txt"
    src.write_text("Ünïcödé\n", encoding="utf-8")
    out = tmp_path / "n.pdf"
    assert cli.main(["pdf", str(src), "-o", str(out), "--paper",
                     "letter"]) == 0
    assert "1 page" in capsys.readouterr().out
    assert page_texts(out.read_bytes())[0][1] == "Ünïcödé"


def test_cli_print_without_cups(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(printing, "IS_WINDOWS", False)
    monkeypatch.setattr(printing, "_tool", lambda name: None)
    src = tmp_path / "n.txt"
    src.write_text("x")
    assert cli.main(["print", str(src)]) == 1
    err = capsys.readouterr().err
    assert err.startswith("error: ") and "Traceback" not in err


@posix_only
def test_cli_printers(fake_cups, capsys):
    assert cli.main(["printers"]) == 0
    assert capsys.readouterr().out.splitlines() == ["  Office", "* PDF"]

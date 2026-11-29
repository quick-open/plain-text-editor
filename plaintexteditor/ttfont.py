"""Minimal TrueType reader + glyph subsetter for PDF printing (stdlib only).

Reads just what a PDF needs from a ``glyf``-flavoured TrueType font (or one
face of a ``.ttc`` collection): units-per-em, metrics, the Unicode cmap and
advance widths.  :meth:`TrueTypeFont.subset` returns a standalone ``.ttf``
in which every glyph the document does not use is emptied but glyph ids are
kept, so the PDF can address glyphs with ``/CIDToGIDMap /Identity``.

CFF-flavoured OpenType (``OTTO``, e.g. Noto Sans CJK) is read too: it is
embedded whole (its ``CFF `` table, no subsetting) and addressed by CID via
:meth:`TrueTypeFont.code`.  Fonts whose OS/2 ``fsType`` forbids embedding
are flagged (:attr:`embeddable`) so callers skip them.

100% AI-built, open source, published on QuickOpen (quickopen.ai).
"""

from __future__ import annotations

import struct

from .errors import PlainTextEditorError

# tables copied into a subset (the CIDFontType2 minimum + a few that keep
# strict viewers happy)
_KEEP = (b"OS/2", b"cmap", b"cvt ", b"fpgm", b"glyf", b"head", b"hhea",
         b"hmtx", b"loca", b"maxp", b"name", b"post", b"prep")

# composite-glyph component flags
_ARG_WORDS, _HAS_SCALE, _MORE = 0x0001, 0x0008, 0x0020
_XY_SCALE, _TWO_BY_TWO = 0x0040, 0x0080


def _checksum(data):
    data += b"\0" * (-len(data) % 4)
    return sum(struct.unpack(">%dL" % (len(data) // 4), data)) & 0xFFFFFFFF


class TrueTypeFont:
    """One TrueType face loaded from *path* (face *index* for ``.ttc``)."""

    def __init__(self, path, index=0):
        self.path = path
        try:
            with open(path, "rb") as fh:
                blob = fh.read()
        except OSError as exc:
            raise PlainTextEditorError(
                f"cannot read font {path}: {exc.strerror or exc}") from None
        try:
            self._parse(blob, index)
        except PlainTextEditorError:
            raise
        except (struct.error, KeyError, IndexError, ValueError):
            raise PlainTextEditorError(
                f"unsupported or damaged font: {path}") from None

    # ------------------------------------------------------------------
    def _parse(self, blob, index):
        base = 0
        if blob[:4] == b"ttcf":
            num = struct.unpack_from(">L", blob, 8)[0]
            if index >= num:
                raise PlainTextEditorError(f"no face {index} in {self.path}")
            base = struct.unpack_from(">L", blob, 12 + 4 * index)[0]
        tag = blob[base:base + 4]
        self.cff = tag == b"OTTO"
        if tag not in (b"\x00\x01\x00\x00", b"true", b"OTTO"):
            raise PlainTextEditorError(f"not a TrueType font: {self.path}")
        ntables = struct.unpack_from(">H", blob, base + 4)[0]
        self.tables = {}
        for i in range(ntables):
            t, _cs, off, length = struct.unpack_from(">4sLLL", blob,
                                                     base + 12 + 16 * i)
            self.tables[t] = blob[off:off + length]
        outlines = (b"CFF ",) if self.cff else (b"loca", b"glyf")
        for need in (b"head", b"hhea", b"maxp", b"hmtx", b"cmap") + outlines:
            if need not in self.tables:
                raise PlainTextEditorError(
                    f"font {self.path} lacks the {need.decode()} table")

        head = self.tables[b"head"]
        self.units_per_em = struct.unpack_from(">H", head, 18)[0] or 1000
        self.bbox = struct.unpack_from(">hhhh", head, 36)
        self.loca_long = struct.unpack_from(">h", head, 50)[0] == 1
        hhea = self.tables[b"hhea"]
        self.ascent, self.descent = struct.unpack_from(">hh", hhea, 4)
        n_hmetrics = struct.unpack_from(">H", hhea, 34)[0]
        self.num_glyphs = struct.unpack_from(">H", self.tables[b"maxp"], 4)[0]

        hmtx = self.tables[b"hmtx"]
        adv = list(struct.unpack_from(">" + "Hh" * n_hmetrics, hmtx)[0::2])
        last = adv[-1] if adv else 0
        adv += [last] * max(0, self.num_glyphs - len(adv))
        self.advances = adv

        self.cap_height = self.ascent
        self.embeddable = True
        os2 = self.tables.get(b"OS/2")
        if os2 and len(os2) >= 10:
            fs_type = struct.unpack_from(">H", os2, 8)[0]
            # 0x0002 alone = "restricted license": must not be embedded
            if fs_type & 0x000F == 0x0002:
                self.embeddable = False
            if len(os2) >= 90 and struct.unpack_from(">H", os2, 0)[0] >= 2:
                self.cap_height = struct.unpack_from(">h", os2, 88)[0] or \
                    self.ascent
        post = self.tables.get(b"post")
        self.fixed_pitch = bool(post and len(post) >= 16 and
                                struct.unpack_from(">L", post, 12)[0])
        self.italic_angle = 0
        if post and len(post) >= 8:
            self.italic_angle = struct.unpack_from(">l", post, 4)[0] / 65536.0
        self.ps_name = self._ps_name()
        self.cmap = self._parse_cmap(self.tables[b"cmap"])
        self.cid_keyed = False
        self._gid2cid = None
        if self.cff:
            self._parse_cff(self.tables[b"CFF "])

    def _ps_name(self):
        name = self.tables.get(b"name")
        if name:
            try:
                count, str_off = struct.unpack_from(">HH", name, 2)
                for i in range(count):
                    pid, eid, _lid, nid, length, off = struct.unpack_from(
                        ">HHHHHH", name, 6 + 12 * i)
                    if nid != 6:
                        continue
                    raw = name[str_off + off:str_off + off + length]
                    txt = (raw.decode("utf-16-be", "replace")
                           if pid in (0, 3) else raw.decode("latin-1"))
                    txt = "".join(c for c in txt if c.isalnum() or c in "-_")
                    if txt:
                        return txt[:60]
            except struct.error:
                pass
        return "Font"

    @staticmethod
    def _parse_cmap(cmap):
        n = struct.unpack_from(">H", cmap, 2)[0]
        subs = {}
        for i in range(n):
            pid, eid, off = struct.unpack_from(">HHL", cmap, 4 + 8 * i)
            subs[(pid, eid)] = off
        order = ((3, 10), (0, 6), (0, 4), (3, 1), (0, 3), (0, 2), (0, 1),
                 (0, 0))
        for key in order:
            if key not in subs:
                continue
            off = subs[key]
            fmt = struct.unpack_from(">H", cmap, off)[0]
            if fmt == 12:
                return TrueTypeFont._cmap12(cmap, off)
            if fmt == 4:
                return TrueTypeFont._cmap4(cmap, off)
        raise PlainTextEditorError("font has no usable Unicode cmap")

    @staticmethod
    def _cmap4(cmap, off):
        segx2 = struct.unpack_from(">H", cmap, off + 6)[0]
        seg = segx2 // 2
        ends = struct.unpack_from(">%dH" % seg, cmap, off + 14)
        starts = struct.unpack_from(">%dH" % seg, cmap, off + 16 + segx2)
        deltas = struct.unpack_from(">%dh" % seg, cmap, off + 16 + 2 * segx2)
        ro_pos = off + 16 + 3 * segx2
        ranges = struct.unpack_from(">%dH" % seg, cmap, ro_pos)
        out = {}
        for i in range(seg):
            s, e, d, r = starts[i], ends[i], deltas[i], ranges[i]
            if s == 0xFFFF:
                continue
            for c in range(s, e + 1):
                if r == 0:
                    g = (c + d) & 0xFFFF
                else:
                    p = ro_pos + 2 * i + r + 2 * (c - s)
                    g = struct.unpack_from(">H", cmap, p)[0]
                    if g:
                        g = (g + d) & 0xFFFF
                if g:
                    out[c] = g
        return out

    @staticmethod
    def _cmap12(cmap, off):
        ngroups = struct.unpack_from(">L", cmap, off + 12)[0]
        out = {}
        for i in range(ngroups):
            s, e, g = struct.unpack_from(">LLL", cmap, off + 16 + 12 * i)
            if e - s > 0x30000:          # damaged table; don't explode
                continue
            for c in range(s, e + 1):
                out[c] = g + (c - s)
        return out

    # ------------------------------------------------------------------
    # CFF: only the bits needed to address glyphs by CID
    @staticmethod
    def _index(data, pos):
        """Parse a CFF INDEX at *pos* -> (list of item bytes, end pos)."""
        count = struct.unpack_from(">H", data, pos)[0]
        if count == 0:
            return [], pos + 2
        osz = data[pos + 2]
        offs = []
        p = pos + 3
        for _ in range(count + 1):
            offs.append(int.from_bytes(data[p:p + osz], "big"))
            p += osz
        base = p - 1
        items = [data[base + offs[i]:base + offs[i + 1]]
                 for i in range(count)]
        return items, base + offs[-1]

    @staticmethod
    def _dict(data):
        """Parse a CFF DICT -> {operator: [operands]} (12 x -> 1200 + x)."""
        out, ops, i = {}, [], 0
        while i < len(data):
            b = data[i]
            if b <= 21:
                op = b
                i += 1
                if b == 12:
                    op = 1200 + data[i]
                    i += 1
                out[op] = ops
                ops = []
            elif b == 28:
                ops.append(struct.unpack_from(">h", data, i + 1)[0])
                i += 3
            elif b == 29:
                ops.append(struct.unpack_from(">l", data, i + 1)[0])
                i += 5
            elif b == 30:                       # real: skip the nibbles
                i += 1
                while i < len(data):
                    v = data[i]
                    i += 1
                    if (v & 0x0F) == 0x0F or (v >> 4) == 0x0F:
                        break
                ops.append(0)
            elif 32 <= b <= 246:
                ops.append(b - 139)
                i += 1
            elif 247 <= b <= 250:
                ops.append((b - 247) * 256 + data[i + 1] + 108)
                i += 2
            elif 251 <= b <= 254:
                ops.append(-(b - 251) * 256 - data[i + 1] - 108)
                i += 2
            else:
                i += 1
        return out

    def _parse_cff(self, cff):
        hdr = cff[2]
        _names, pos = self._index(cff, hdr)
        tops, pos = self._index(cff, pos)
        top = self._dict(tops[0])
        self.cid_keyed = 1230 in top               # ROS operator
        if not self.cid_keyed:
            return
        off = (top.get(15) or [0])[0]
        n = self.num_glyphs
        g2c = [0] * n
        if off > 2:
            fmt = cff[off]
            p = off + 1
            gid = 1
            if fmt == 0:
                for gid in range(1, n):
                    g2c[gid] = struct.unpack_from(">H", cff, p)[0]
                    p += 2
            else:
                while gid < n:
                    first = struct.unpack_from(">H", cff, p)[0]
                    if fmt == 1:
                        left = cff[p + 2]
                        p += 3
                    else:
                        left = struct.unpack_from(">H", cff, p + 2)[0]
                        p += 4
                    for k in range(left + 1):
                        if gid >= n:
                            break
                        g2c[gid] = first + k
                        gid += 1
        else:
            g2c = list(range(n))
        self._gid2cid = g2c

    def code(self, gid):
        """The 2-byte code a PDF content stream uses for glyph *gid*."""
        if self._gid2cid is not None and gid < len(self._gid2cid):
            return self._gid2cid[gid]
        return gid

    def glyph(self, ch):
        """Glyph id for character *ch* (0 = missing)."""
        return self.cmap.get(ord(ch), 0)

    def has(self, ch):
        return ord(ch) in self.cmap

    def advance(self, gid):
        """Advance width of glyph *gid* in 1/1000 em (PDF text space)."""
        a = self.advances[gid] if gid < len(self.advances) else 0
        return a * 1000.0 / self.units_per_em

    def _glyph_ranges(self):
        loca = self.tables[b"loca"]
        n = self.num_glyphs + 1
        if self.loca_long:
            offs = struct.unpack_from(">%dL" % n, loca)
        else:
            offs = [o * 2 for o in struct.unpack_from(">%dH" % n, loca)]
        return offs

    def font_program(self, gids):
        """(PDF FontFile key, FontFile subtype or None, bytes) to embed.

        TrueType -> a glyph subset for ``/FontFile2``.  CID-keyed CFF ->
        its raw ``CFF `` table for ``/FontFile3 /CIDFontType0C``; any other
        CFF -> the whole face as ``/FontFile3 /OpenType``.
        """
        if not self.cff:
            return "FontFile2", None, self.subset(gids)
        if self.cid_keyed:
            return "FontFile3", "CIDFontType0C", self.tables[b"CFF "]
        return "FontFile3", "OpenType", _build_sfnt(dict(self.tables),
                                                    b"OTTO")

    def subset(self, gids):
        """A standalone ``.ttf`` (bytes) keeping only glyphs *gids* (+0).

        Glyph ids are unchanged; unused glyphs become empty outlines.
        Composite glyphs pull in their components.
        """
        glyf = self.tables[b"glyf"]
        offs = self._glyph_ranges()
        keep = set(g for g in gids if 0 <= g < self.num_glyphs) | {0}
        todo = list(keep)
        while todo:
            g = todo.pop()
            data = glyf[offs[g]:offs[g + 1]]
            if len(data) < 10 or struct.unpack_from(">h", data, 0)[0] >= 0:
                continue
            pos = 10
            while True:
                flags, comp = struct.unpack_from(">HH", data, pos)
                pos += 4 + (4 if flags & _ARG_WORDS else 2)
                if flags & _HAS_SCALE:
                    pos += 2
                elif flags & _XY_SCALE:
                    pos += 4
                elif flags & _TWO_BY_TWO:
                    pos += 8
                if comp not in keep and comp < self.num_glyphs:
                    keep.add(comp)
                    todo.append(comp)
                if not flags & _MORE:
                    break
        new_glyf = bytearray()
        new_loca = []
        for g in range(self.num_glyphs):
            new_loca.append(len(new_glyf))
            if g in keep:
                new_glyf += glyf[offs[g]:offs[g + 1]]
                new_glyf += b"\0" * (-len(new_glyf) % 4)
        new_loca.append(len(new_glyf))

        tables = {t: d for t, d in self.tables.items() if t in _KEEP}
        tables[b"glyf"] = bytes(new_glyf)
        tables[b"loca"] = struct.pack(">%dL" % len(new_loca), *new_loca)
        head = bytearray(tables[b"head"])
        head[8:12] = b"\0\0\0\0"                    # checkSumAdjustment
        head[50:52] = struct.pack(">h", 1)          # long loca
        tables[b"head"] = bytes(head)
        return _build_sfnt(tables)


def _build_sfnt(tables, version=b"\x00\x01\x00\x00"):
    tags = sorted(tables)
    n = len(tags)
    pow2 = 1
    while pow2 * 2 <= n:
        pow2 *= 2
    search = pow2 * 16
    header = struct.pack(">4sHHHH", version, n, search,
                         pow2.bit_length() - 1, n * 16 - search)
    offset = 12 + 16 * n
    records, body = b"", b""
    for t in tags:
        data = tables[t]
        records += struct.pack(">4sLLL", t, _checksum(data), offset,
                               len(data))
        padded = data + b"\0" * (-len(data) % 4)
        body += padded
        offset += len(padded)
    font = bytearray(header + records + body)
    # head.checkSumAdjustment = 0xB1B0AFBA - checksum(whole font)
    adj = (0xB1B0AFBA - _checksum(bytes(font))) & 0xFFFFFFFF
    hoff = 12 + 16 * n
    for t in tags:
        if t == b"head":
            break
        hoff += len(tables[t]) + (-len(tables[t]) % 4)
    font[hoff + 8:hoff + 12] = struct.pack(">L", adj)
    return bytes(font)

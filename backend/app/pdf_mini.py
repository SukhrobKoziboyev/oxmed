"""v13.37: KICHIK PDF YASOVCHI — tashqi kutubxonasiz (serverga hech narsa o'rnatish shart emas).

PDF'ning standart shriftlari (Helvetica, Helvetica-Bold, Helvetica-Oblique, WinAnsi) ishlatiladi —
shuning uchun matn lotin harflarida bo'lishi kerak: `lat()` apostroflarni tekislaydi, kirillni lotinga o'giradi.
Imkoniyatlar: to'rtburchak (oddiy va yumaloq burchakli), matn (chap/markaz/o'ng), kenglikni o'lchash,
sahifalar. Yo'qlama PDF'i (`attendance_pdf`) shu yerda.
"""
import zlib

W, H = 595.28, 841.89   # A4, pt

# Helvetica va Helvetica-Bold harflar kengligi (1000 birlikda), ASCII 32..126
_HV = [278, 278, 355, 556, 556, 889, 667, 191, 333, 333, 389, 584, 278, 333, 278, 278] + [556] * 10 + \
      [278, 278, 584, 584, 584, 556, 1015, 667, 667, 722, 722, 667, 611, 778, 722, 278, 500, 667, 556, 833, 722, 778, 667, 778, 722,
       667, 611, 722, 667, 944, 667, 667, 611, 278, 278, 278, 469, 556, 333, 556, 556, 500, 556, 556, 278, 556, 556, 222, 222, 500,
       222, 833, 556, 556, 556, 556, 333, 500, 278, 556, 500, 722, 500, 500, 500, 334, 260, 334, 584]
_HB = [278, 333, 474, 556, 556, 889, 722, 238, 333, 333, 389, 584, 278, 333, 278, 278] + [556] * 10 + \
      [333, 333, 584, 584, 584, 611, 975, 722, 722, 722, 722, 667, 611, 778, 722, 278, 556, 722, 611, 833, 722, 778, 667, 778, 722,
       667, 611, 722, 667, 944, 667, 667, 611, 333, 278, 333, 584, 556, 333, 556, 611, 556, 611, 556, 333, 611, 611, 278, 278, 556,
       278, 889, 611, 611, 611, 611, 389, 556, 333, 611, 556, 778, 556, 556, 500, 389, 280, 389, 584]

_CYR = dict(zip("абвгдеёжзийклмнопрстуфхцчшщъыьэюяўқғҳ",
                ["a", "b", "v", "g", "d", "e", "yo", "j", "z", "i", "y", "k", "l", "m", "n", "o", "p", "r", "s", "t", "u", "f", "x",
                 "ts", "ch", "sh", "sh", "'", "i", "", "e", "yu", "ya", "o'", "q", "g'", "h"]))


def lat(s) -> str:
    """Matnni PDF standart shrifti tushunadigan ko'rinishga keltiradi (lotin, ASCII)."""
    out = []
    for ch in str(s if s is not None else ""):
        if ch in "ʻʼ‘’`´ʹ′":
            out.append("'")
        elif ch in "“”«»":
            out.append('"')
        elif ch in "–—":
            out.append("-")
        elif ch in "•·":
            out.append("-")
        elif ch.lower() in _CYR:
            t = _CYR[ch.lower()]
            out.append(t.capitalize() if ch.isupper() and t else t)
        elif 32 <= ord(ch) < 127:
            out.append(ch)
        elif ch in "\n\t":
            out.append(" ")
        else:
            out.append("?" if ord(ch) > 0x2000 else "")
    return "".join(out)


def text_width(s: str, size: float, bold: bool = False) -> float:
    tb = _HB if bold else _HV
    return sum(tb[ord(c) - 32] if 32 <= ord(c) < 127 else 556 for c in s) * size / 1000.0


def _esc(s: str) -> str:
    return s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _rgb(c):
    if isinstance(c, str):
        c = c.lstrip("#")
        c = (int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16))
    return " ".join(f"{v / 255:.3f}" for v in c)


class Doc:
    def __init__(self):
        self.pages = []
        self.cur = None
        self.add_page()

    def add_page(self):
        self.cur = []
        self.pages.append(self.cur)

    # koordinatalar: chap-yuqori burchakdan (y pastga o'sadi) — chizishda PDF'ga o'giriladi
    def rect(self, x, y, w, h, fill=None, stroke=None, lw=0.6, r=0):
        ops = []
        if fill:
            ops.append(f"{_rgb(fill)} rg")
        if stroke:
            ops.append(f"{_rgb(stroke)} RG {lw:.2f} w")
        yb = H - y - h
        if r:
            r = min(r, w / 2, h / 2)
            k = 0.5523 * r
            x1, y1, x2, y2 = x, yb, x + w, yb + h
            ops.append(f"{x1 + r:.2f} {y1:.2f} m {x2 - r:.2f} {y1:.2f} l {x2 - r + k:.2f} {y1:.2f} {x2:.2f} {y1 + r - k:.2f} {x2:.2f} {y1 + r:.2f} c "
                       f"{x2:.2f} {y2 - r:.2f} l {x2:.2f} {y2 - r + k:.2f} {x2 - r + k:.2f} {y2:.2f} {x2 - r:.2f} {y2:.2f} c "
                       f"{x1 + r:.2f} {y2:.2f} l {x1 + r - k:.2f} {y2:.2f} {x1:.2f} {y2 - r + k:.2f} {x1:.2f} {y2 - r:.2f} c "
                       f"{x1:.2f} {y1 + r:.2f} l {x1:.2f} {y1 + r - k:.2f} {x1 + r - k:.2f} {y1:.2f} {x1 + r:.2f} {y1:.2f} c")
        else:
            ops.append(f"{x:.2f} {yb:.2f} {w:.2f} {h:.2f} re")
        ops.append("B" if fill and stroke else ("f" if fill else "S"))
        self.cur.append(" ".join(ops))

    def line(self, x1, y1, x2, y2, color="#e2e8f0", lw=0.5):
        self.cur.append(f"{_rgb(color)} RG {lw:.2f} w {x1:.2f} {H - y1:.2f} m {x2:.2f} {H - y2:.2f} l S")

    def text(self, x, y, s, size=10, bold=False, italic=False, color="#0f172a", align="left", maxw=None):
        s = lat(s)
        if maxw:
            while s and text_width(s, size, bold) > maxw:
                s = s[:-2] + "." if len(s) > 2 else s[:-1]
        wdt = text_width(s, size, bold)
        if align == "center":
            x -= wdt / 2
        elif align == "right":
            x -= wdt
        font = "F2" if bold else ("F3" if italic else "F1")
        self.cur.append(f"BT /{font} {size:.2f} Tf {_rgb(color)} rg {x:.2f} {H - y:.2f} Td ({_esc(s)}) Tj ET")

    def output(self) -> bytes:
        # obyektlar: 1 — Catalog, 2 — Pages, 3..5 — shriftlar, keyin har sahifa uchun (kontent, sahifa)
        objs = {1: None, 2: None,
                3: b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
                4: b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>",
                5: b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Oblique /Encoding /WinAnsiEncoding >>"}
        kids, n = [], 6
        for ops in self.pages:
            data = zlib.compress("\n".join(ops).encode("latin-1", "replace"))
            objs[n] = b"<< /Length %d /Filter /FlateDecode >>\nstream\n" % len(data) + data + b"\nendstream"
            objs[n + 1] = ("<< /Type /Page /Parent 2 0 R /MediaBox [0 0 %.2f %.2f] /Contents %d 0 R "
                           "/Resources << /Font << /F1 3 0 R /F2 4 0 R /F3 5 0 R >> >> >>" % (W, H, n)).encode()
            kids.append(n + 1)
            n += 2
        objs[1] = b"<< /Type /Catalog /Pages 2 0 R >>"
        objs[2] = ("<< /Type /Pages /Kids [%s] /Count %d >>" % (" ".join(f"{k} 0 R" for k in kids), len(kids))).encode()
        out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
        offs = []
        for i in range(1, n):
            offs.append(len(out))
            out += b"%d 0 obj\n" % i + objs[i] + b"\nendobj\n"
        x = len(out)
        out += b"xref\n0 %d\n0000000000 65535 f \n" % n
        for o in offs:
            out += b"%010d 00000 n \n" % o
        out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (n, x)
        return bytes(out)


# ---------------------------------------------------------------------------
# YO'QLAMA PDF'i (dasturdagi "📄 PDF" bilan bir xil: kechikkanlar va kelmaganlar)
# ---------------------------------------------------------------------------
UZ_MON = ["yanvar", "fevral", "mart", "aprel", "may", "iyun", "iyul", "avgust", "sentabr", "oktabr", "noyabr", "dekabr"]


def date_txt(iso: str) -> str:
    y, m, d = iso.split("-")
    return f"{int(d)}-{UZ_MON[int(m) - 1]} {y}"


def mins_txt(n: int) -> str:
    n = int(n or 0)
    if n < 60:
        return f"{n} daqiqa"
    h, m = divmod(n, 60)
    return f"{h} soat {m} daqiqa" if m else f"{h} soat"


def attendance_pdf(rep: dict) -> bytes:
    """rep = attendance_report(...) natijasi."""
    d = Doc()
    M = 40
    INK, NAVY, IND = "#0f172a", (30, 27, 75), (67, 56, 202)

    def footer():
        d.text(M, H - 20, "OLMOS XATAMOV maktabi - oxmed.uz", size=8, color="#94a3b8")

    # sarlavha
    d.rect(0, 0, W, 104, fill=NAVY)
    d.rect(0, 100, W, 4, fill=IND)
    d.text(M, 42, "OLMOS XATAMOV maktabi", size=19, bold=True, color="#ffffff")
    d.text(M, 63, "Kunlik yo'qlama: kechikib kelganlar va kelmaganlar", size=11.5, color="#c7d2fe")
    d.text(M, 86, f"{date_txt(rep['date'])}, {rep['weekday']}", size=12, bold=True, color="#ffffff")
    d.rect(W - 172, 30, 132, 50, fill=(251, 191, 36), r=8)
    d.text(W - 106, 48, "Dars boshlanish vaqti", size=9, color="#1e1b4b", align="center")
    d.text(W - 106, 70, rep["deadline"], size=18, bold=True, color="#1e1b4b", align="center")
    y = [132]

    def section(title, count, col):
        if y[0] > H - 120:
            footer(); d.add_page(); y[0] = 60
        d.rect(M, y[0] - 14, 6, 20, fill=col, r=2)
        d.text(M + 14, y[0] + 1, title, size=13.5, bold=True, color=INK)
        tw = text_width(lat(title), 13.5, True)
        d.rect(M + 20 + tw, y[0] - 12, 30, 17, fill=col, r=8)
        d.text(M + 35 + tw, y[0] + 0.5, str(count), size=10, bold=True, color="#ffffff", align="center")
        y[0] += 12

    def table(cols, rows, col, alt, row_style=None):
        """cols: [(sarlavha, kenglik, align)]; rows: [[matn...]]"""
        tw = sum(c[1] for c in cols)
        rh, hh = 22, 24

        def head():
            d.rect(M, y[0], tw, hh, fill=col)
            x = M
            for name, w, al in cols:
                d.text(x + (w / 2 if al == "center" else 7), y[0] + 15.5, name, size=10, bold=True, color="#ffffff",
                       align="center" if al == "center" else "left", maxw=w - 10)
                x += w
            y[0] += hh

        head()
        for i, r in enumerate(rows):
            if y[0] + rh > H - 40:
                footer(); d.add_page(); y[0] = 50; head()
            d.rect(M, y[0], tw, rh, fill=alt if i % 2 else "#ffffff", stroke="#e2e8f0", lw=0.5)
            x = M
            for j, (name, w, al) in enumerate(cols):
                st = (row_style(i, j) if row_style else None) or {}
                d.text(x + (w / 2 if al == "center" else 7), y[0] + 14.5, r[j], size=10, bold=st.get("bold", False),
                       italic=st.get("italic", False), color=st.get("color", INK), align="center" if al == "center" else "left", maxw=w - 10)
                x += w
            y[0] += rh

    late, absent = rep["late"], rep["absent"]
    if not late and not absent:
        d.text(W / 2, 200, "Bu kuni kechikkan ham, kelmagan ham yo'q", size=14, bold=True, color="#16a34a", align="center")
    if late:
        section("Kechikib kelganlar", len(late), (217, 119, 6))
        table([("#", 30, "center"), ("Familiya Ism", 231.28, "left"), ("Sinf", 64, "center"), ("Kelgan vaqti", 90, "center"), ("Kechikdi", 100, "center")],
              [[str(i + 1), f"{s['last_name']} {s['first_name']}", s["class_name"], s["time"] or "", mins_txt(s["late_min"])] for i, s in enumerate(late)],
              (217, 119, 6), (255, 251, 235),
              lambda i, j: {"bold": True} if j == 3 else ({"bold": True, "color": (194, 65, 12)} if j == 4 else None))
        y[0] += 34
    if absent:
        section("Darsga kelmaganlar", len(absent), (220, 38, 38))
        table([("#", 30, "center"), ("Familiya Ism", 231.28, "left"), ("Sinf", 64, "center"), ("Sababi", 190, "left")],
              [[str(i + 1), f"{s['last_name']} {s['first_name']}", s["class_name"], s["reason"] or "Sababi aytilmagan"] for i, s in enumerate(absent)],
              (220, 38, 38), (254, 242, 242),
              lambda i, j: {"italic": True, "color": (148, 163, 184)} if j == 3 and not absent[i]["reason"] else None)
    footer()
    n = len(d.pages)
    if n > 1:
        for i, pg in enumerate(d.pages, 1):
            d.cur = pg
            d.text(W - M, H - 20, f"{i} / {n}", size=8, color="#94a3b8", align="right")
    return d.output()

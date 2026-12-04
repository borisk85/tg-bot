"""PDF-файл из готового ответа. Копия src/modules/pdf_export.py из VELA (04.12.2026),
рамки VELA: Boris 04.11.2026.

Анализ делает Claude, этот модуль только оформляет текст: заголовок, абзацы, списки,
таблицы, кириллица. Дизайн простой, без графиков. Шрифт Noto Sans из pymupdf-fonts,
поэтому кириллица, ₸ и € рисуются без системных шрифтов на сервере.
"""
import html
import io
import re

# Boris 04.11.2026: «один файл до нескольких страниц текста». Служебный потолок, названный
# Boris в чате 27.11.2026: 10 страниц A4 и 20000 знаков, в текстах для людей цифры нет.
MAX_CHARS = 20000
MAX_PAGES = 10

_CSS = (
    "body{font-family:sans;font-size:11pt;line-height:1.4;color:#111}"
    "h1{font-size:18pt;margin:0 0 10pt 0}"
    "h2{font-size:14pt;margin:12pt 0 6pt 0}"
    "h3{font-size:12pt;margin:10pt 0 4pt 0}"
    "p{margin:0 0 6pt 0}"
    "ul,ol{margin:0 0 6pt 0}"
    "table{border-collapse:collapse;margin:4pt 0 8pt 0}"
    "td,th{border:1px solid #999;padding:3pt 5pt;font-size:10pt}"
    "th{background-color:#eeeeee}"
)


def _inline(text: str) -> str:
    t = html.escape(text.strip())
    t = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", t)
    t = re.sub(r"__(.+?)__", r"<b>\1</b>", t)
    t = re.sub(r"(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?![\w*])", r"<i>\1</i>", t)
    t = re.sub(r"`(.+?)`", r"\1", t)
    return t


def _is_table_sep(line: str) -> bool:
    return bool(re.fullmatch(r"\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?", line.strip()))


def _row(line: str) -> list[str]:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    return [c.strip() for c in s.split("|")]


def markdown_to_html(title: str, content: str) -> str:
    """Простой Markdown модели в HTML: заголовки, абзацы, списки, таблицы, жирный."""
    out = []
    if title.strip():
        out.append(f"<h1>{_inline(title)}</h1>")
    lines = content.replace("\r\n", "\n").split("\n")
    # Модель часто повторяет заголовок первой строкой текста: в файле он шел дважды (прогон 27.11.2026)
    _first = next((k for k, l in enumerate(lines) if l.strip()), None)
    if _first is not None and title.strip():
        _raw = lines[_first].strip()
        _h = re.sub(r"^#{1,6}\s+", "", _raw).strip("* ").lower()
        # и почти дословный повтор заголовком: «до $500» против «до 500 долларов» (прогон 27.11.2026)
        from difflib import SequenceMatcher
        if _h == title.strip().lower() or (
                _raw.startswith("#") and SequenceMatcher(None, _h, title.strip().lower()).ratio() >= 0.75):
            lines = lines[_first + 1:]
    i, para, lst = 0, [], None

    def flush_para():
        if para:
            out.append("<p>" + "<br/>".join(_inline(p) for p in para) + "</p>")
            para.clear()

    def close_list():
        nonlocal lst
        if lst:
            out.append(f"</{lst}>")
            lst = None

    while i < len(lines):
        s = lines[i].strip()
        if not s:
            flush_para(); close_list(); i += 1
            continue
        # Таблица и без строки-разделителя: модель писала «A | B | C» строками, и в файле
        # выходил текст с палочками (живой прогон 27.11.2026)
        _bare = (s.count("|") >= 2 and i + 1 < len(lines) and lines[i + 1].strip().count("|") >= 2
                 and not s.startswith("|"))
        if (s.startswith("|") and i + 1 < len(lines) and _is_table_sep(lines[i + 1])) or _bare:
            flush_para(); close_list()
            head = _row(s)
            rows = []
            i += 1 if _bare else 2
            if _bare:
                while i < len(lines) and lines[i].strip().count("|") >= 2:
                    rows.append(_row(lines[i]))
                    i += 1
            while i < len(lines) and lines[i].strip().startswith("|"):
                rows.append(_row(lines[i]))
                i += 1
            t = ["<table><tr>" + "".join(f"<th>{_inline(c)}</th>" for c in head) + "</tr>"]
            for r in rows:
                r = (r + [""] * len(head))[:len(head)]
                t.append("<tr>" + "".join(f"<td>{_inline(c)}</td>" for c in r) + "</tr>")
            t.append("</table>")
            out.append("".join(t))
            continue
        m = re.match(r"^(#{1,6})\s+(.*)$", s)
        if m:
            flush_para(); close_list()
            level = min(len(m.group(1)) + (1 if title.strip() else 0), 3)
            out.append(f"<h{level}>{_inline(m.group(2))}</h{level}>")
            i += 1
            continue
        if re.fullmatch(r"[-*_]{3,}", s):
            flush_para(); close_list(); i += 1
            continue
        m = re.match(r"^[-*•]\s+(.*)$", s)
        n = re.match(r"^\d+[.)]\s+(.*)$", s)
        if m or n:
            flush_para()
            kind = "ul" if m else "ol"
            if lst != kind:
                close_list()
                out.append(f"<{kind}>")
                lst = kind
            out.append(f"<li>{_inline((m or n).group(1))}</li>")
            i += 1
            continue
        close_list()
        para.append(s)
        i += 1
    flush_para(); close_list()
    return "".join(out)


def render_pdf(title: str, content: str) -> tuple[bytes, int]:
    """Байты PDF и число страниц. Больше MAX_PAGES не рисуем."""
    import pymupdf as fitz

    arch = fitz.Archive()
    css = fitz.css_for_pymupdf_font("notos", archive=arch, name="sans")
    css += fitz.css_for_pymupdf_font("notosbo", archive=arch, name="sans")
    css += fitz.css_for_pymupdf_font("notosit", archive=arch, name="sans")
    css += fitz.css_for_pymupdf_font("notosbi", archive=arch, name="sans")
    story = fitz.Story(html=markdown_to_html(title, content[:MAX_CHARS]), user_css=css + _CSS, archive=arch)
    buf = io.BytesIO()
    writer = fitz.DocumentWriter(buf)
    mediabox = fitz.paper_rect("a4")
    where = mediabox + (50, 50, -50, -50)
    pages, more = 0, 1
    while more and pages < MAX_PAGES:
        dev = writer.begin_page(mediabox)
        more, _ = story.place(where)
        story.draw(dev)
        writer.end_page()
        pages += 1
    writer.close()
    # Шрифты целиком весят около мегабайта: оставляем только нужные символы
    doc = fitz.open("pdf", buf.getvalue())
    doc.subset_fonts()
    data = doc.tobytes(garbage=3, deflate=True)
    doc.close()
    return data, pages


def safe_filename(title: str) -> str:
    name = re.sub(r"[\\/:*?\"<>|\n\r\t]+", " ", title or "").strip()[:60].strip(" .")
    return (name or "document") + ".pdf"

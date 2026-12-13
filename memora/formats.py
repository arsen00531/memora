"""Stdlib parsers and preview builders for Markdown (.md/.markdown) and DOCX (.docx)."""
import re
import xml.etree.ElementTree as ET
import zipfile
import zlib
from pathlib import Path

UTF16_UTF32_BOMS = (b"\x00\x00\xfe\xff", b"\xff\xfe\x00\x00", b"\xff\xfe", b"\xfe\xff")
MAX_TEXT_BYTES = 32 * 1024 * 1024
SECTION_MAX_LEN = 160

OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
ZIP_LOCAL_MAGIC = b"PK\x03\x04"

DOCX_MAX_ARCHIVE_BYTES = 100 * 1024 * 1024
DOCX_MAX_ENTRIES = 2000
DOCX_MAX_XML_BYTES = 32 * 1024 * 1024
DOCX_MAX_STYLES_BYTES = 8 * 1024 * 1024
DOCX_MAX_COMPRESSION_RATIO = 100
DOCX_RATIO_MIN_BYTES = 1 * 1024 * 1024

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"

_FRONTMATTER_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+\s*:")
_FENCE_OPEN_RE = re.compile(r"^\s{0,3}(`{3,}|~{3,})(.*)$")
_ATX_RE = re.compile(r"^\s{0,3}(#{1,6})[ \t]+(.+?)(?:[ \t]+#+[ \t]*)?$")
_SETEXT_RE = re.compile(r"^\s{0,3}(={3,}|-{3,})\s*$")
_HR_RE = re.compile(r"^\s{0,3}(?:[-*_]\s*){3,}$")
_LIST_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(?:\[[ xX]\]\s+)?")
_QUOTE_RE = re.compile(r"^\s{0,3}>\s?")
_LINK_DEF_RE = re.compile(r"^\s{0,3}\[[^\]]+\]:\s+\S+.*$")
_TABLE_CELL_SEP_RE = re.compile(r"^\s*:?-{3,}:?\s*$")

_SCRIPT_STYLE_RE = re.compile(
    r"<(script|style)\b[^>]*>.*?</\1\s*>", re.IGNORECASE | re.DOTALL
)
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_HTML_TAG_RE = re.compile(r"</?[A-Za-z][^>]*>")
_INLINE_CODE_RE = re.compile(r"(`+)([^`]+?)\1")
_IMG_INLINE_RE = re.compile(r"!\[([^\]]*)\]\([^)]*\)")
_IMG_REF_RE = re.compile(r"!\[([^\]]*)\]\[[^\]]*\]")
_LINK_INLINE_RE = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_LINK_REF_RE = re.compile(r"\[([^\]]*)\]\[[^\]]*\]")
_BOLD_STAR_RE = re.compile(r"\*\*([^\s*](?:.*?[^\s*])?)\*\*")
_BOLD_UNDER_RE = re.compile(r"(?<!\w)__([^\s_](?:.*?[^\s_])?)__(?!\w)")
_STRIKE_RE = re.compile(r"~~([^\s~](?:.*?[^\s~])?)~~")
_ITALIC_STAR_RE = re.compile(r"\*([^\s*](?:[^*]*?[^\s*])?)\*")
_ITALIC_UNDER_RE = re.compile(r"(?<!\w)_([^\s_](?:[^_]*?[^\s_])?)_(?!\w)")

_HEADING_NAME_RE = re.compile(r"^(?:heading|заголовок)\s*([1-6])$")
_TITLE_NAME_RE = re.compile(r"^(?:title|название)$")


def decode_text(path: Path, encoding, error_cls):
    """Read and decode a UTF-8/BOM or Windows-1251 text file with safety checks."""
    if encoding not in (None, "utf-8", "utf-8-sig", "cp1251"):
        raise error_cls("unsupported_encoding")
    if path.stat().st_size > MAX_TEXT_BYTES:
        raise error_cls("invalid_encoding")
    with path.open("rb") as stream:
        data = stream.read(MAX_TEXT_BYTES + 1)
    if len(data) > MAX_TEXT_BYTES:
        raise error_cls("invalid_encoding")
    if encoding is None and data.startswith(UTF16_UTF32_BOMS):
        raise error_cls("invalid_encoding")
    codec = encoding or "utf-8-sig"
    try:
        text = data.decode(codec)
    except UnicodeDecodeError:
        if encoding or data.startswith(b"\xef\xbb\xbf"):
            raise error_cls("invalid_encoding") from None
        codec = "cp1251"
        try:
            text = data.decode(codec)
        except UnicodeDecodeError:
            raise error_cls("invalid_encoding") from None
    if "\0" in text:
        raise error_cls("invalid_encoding")
    return text, codec


def format_section(stack, limit: int = SECTION_MAX_LEN):
    """Build 'H1 / H2' path from heading stack, preserving deepest parts within limit."""
    titles = [" ".join(title.split()) for _, title in stack if title and title.strip()]
    if not titles:
        return None
    joined = " / ".join(titles)
    if len(joined) <= limit:
        return joined
    prefix = "… / "
    kept = []
    total = len(prefix)
    for title in reversed(titles):
        sep = 3 if kept else 0
        if total + sep + len(title) <= limit:
            kept.append(title)
            total += sep + len(title)
        else:
            break
    if kept:
        kept.reverse()
        return prefix + " / ".join(kept)
    last = titles[-1]
    if len(titles) > 1:
        avail = limit - len(prefix) - 1
        if avail > 0:
            return prefix + last[:avail].rstrip() + "…"
    return last[: limit - 1].rstrip() + "…"


def _is_fence_open(line: str):
    match = _FENCE_OPEN_RE.match(line)
    if not match:
        return None
    fence, rest = match.group(1), match.group(2)
    ch = fence[0]
    if ch == "`" and "`" in rest:
        return None
    return ch, len(fence)


def _is_fence_close(line: str, ch: str, length: int) -> bool:
    stripped = line.lstrip(" ")
    if len(line) - len(stripped) > 3:
        return False
    stripped = stripped.rstrip(" \t")
    return len(stripped) >= length and all(c == ch for c in stripped)


def _strip_frontmatter(lines: list[str]) -> list[str]:
    if not lines or lines[0].rstrip(" \t") != "---":
        return lines
    limit = min(len(lines), 200)
    for idx in range(1, limit):
        if lines[idx].rstrip(" \t") in ("---", "..."):
            block = lines[1:idx]
            if any(line.strip() for line in block) and any(
                _FRONTMATTER_KEY_RE.match(line) for line in block
            ):
                return lines[idx + 1 :]
            return lines
    return lines


def _is_table_sep(line: str) -> bool:
    if "|" not in line:
        return False
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    cells = s.split("|")
    return bool(cells) and all(_TABLE_CELL_SEP_RE.match(cell) for cell in cells)


def _split_table_cells(line: str) -> list[str]:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|") and not s.endswith("\\|"):
        s = s[:-1]
    cells = []
    buf = []
    escaped = False
    for ch in s:
        if escaped:
            buf.append(ch)
            escaped = False
        elif ch == "\\":
            escaped = True
        elif ch == "|":
            cells.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    if escaped:
        buf.append("\\")
    cells.append("".join(buf))
    return cells


def _clean_inline(text: str) -> str:
    if not text:
        return ""
    placeholders = []

    def _hold_code(match):
        placeholders.append(match.group(2))
        return f"\x01CODE{len(placeholders) - 1}\x02"

    # Protect inline code first so underscores/stars inside code are preserved.
    text = _INLINE_CODE_RE.sub(_hold_code, text)
    text = _SCRIPT_STYLE_RE.sub("", text)
    text = _HTML_COMMENT_RE.sub("", text)
    text = _IMG_INLINE_RE.sub(r"\1", text)
    text = _IMG_REF_RE.sub(r"\1", text)
    text = _LINK_INLINE_RE.sub(r"\1", text)
    text = _LINK_REF_RE.sub(r"\1", text)
    text = _HTML_TAG_RE.sub("", text)
    text = _BOLD_STAR_RE.sub(r"\1", text)
    text = _BOLD_UNDER_RE.sub(r"\1", text)
    text = _STRIKE_RE.sub(r"\1", text)
    text = _ITALIC_STAR_RE.sub(r"\1", text)
    text = _ITALIC_UNDER_RE.sub(r"\1", text)

    for idx, code in enumerate(placeholders):
        text = text.replace(f"\x01CODE{idx}\x02", code)
    return " ".join(text.split())


def _is_plain_setext_candidate(line: str) -> bool:
    s = line.strip()
    if not s:
        return False
    if _ATX_RE.match(line):
        return False
    if _LIST_RE.match(line):
        return False
    if _QUOTE_RE.match(line):
        return False
    if _HR_RE.match(line):
        return False
    if _LINK_DEF_RE.match(line):
        return False
    if _is_fence_open(line) is not None:
        return False
    if "|" in line:
        return False
    return True


def _clean_markdown_body(raw_lines: list[str]) -> str:
    """Clean raw section Markdown lines into plain text for indexing."""
    # Split lines into fenced code segments vs regular Markdown segments.
    segments = []  # list of (is_code: bool, lines: list[str])
    buf = []
    fence = None
    for line in raw_lines:
        if fence is None:
            opened = _is_fence_open(line)
            if opened is not None:
                if buf:
                    segments.append((False, buf))
                    buf = []
                fence = opened
            else:
                buf.append(line)
        else:
            if _is_fence_close(line, fence[0], fence[1]):
                if buf:
                    segments.append((True, buf))
                    buf = []
                fence = None
            else:
                buf.append(line)
    if buf:
        segments.append((fence is not None, buf))

    blocks = []
    for is_code, seg_lines in segments:
        if is_code:
            code_lines = [l.rstrip() for l in seg_lines]
            code_text = "\n".join(code_lines).strip("\n")
            if code_text.strip():
                blocks.append(code_text)
            continue

        # Remove multi-line <script>/<style> and HTML comments in non-code Markdown.
        joined = "\n".join(seg_lines)
        joined = _SCRIPT_STYLE_RE.sub("", joined)
        joined = _HTML_COMMENT_RE.sub("", joined)
        lines = joined.split("\n")

        cur_block = []
        cur_kind = None  # "para" | "list" | "table"
        in_table = False

        def flush():
            nonlocal cur_block, cur_kind
            if cur_block:
                if cur_kind == "para":
                    blocks.append(" ".join(cur_block))
                else:
                    blocks.append("\n".join(cur_block))
                cur_block = []
                cur_kind = None

        n = len(lines)

        def strip_quote(s: str) -> str:
            while _QUOTE_RE.match(s):
                s = _QUOTE_RE.sub("", s, count=1)
            return s

        for idx, line in enumerate(lines):
            if not line.strip():
                flush()
                in_table = False
                continue
            unquoted = strip_quote(line)
            if not unquoted.strip():
                flush()
                in_table = False
                continue
            if _LINK_DEF_RE.match(unquoted):
                flush()
                in_table = False
                continue
            if _is_table_sep(unquoted):
                in_table = True
                continue
            if _HR_RE.match(unquoted):
                flush()
                in_table = False
                continue

            # Table row detection.
            next_is_sep = idx + 1 < n and _is_table_sep(strip_quote(lines[idx + 1]))
            looks_like_table = (
                in_table
                or next_is_sep
                or (unquoted.lstrip().startswith("|") and unquoted.count("|") >= 2)
            )
            if looks_like_table and "|" in unquoted:
                cells = [_clean_inline(c) for c in _split_table_cells(unquoted)]
                row_text = " | ".join(c for c in cells if c)
                if cur_kind != "table":
                    flush()
                    cur_kind = "table"
                if row_text:
                    cur_block.append(row_text)
                in_table = True
                continue
            in_table = False

            # List item detection.
            if _LIST_RE.match(unquoted):
                item_text = _clean_inline(_LIST_RE.sub("", unquoted, count=1))
                if cur_kind != "list":
                    flush()
                    cur_kind = "list"
                if item_text:
                    cur_block.append(item_text)
                continue

            # Regular paragraph line.
            cleaned = _clean_inline(unquoted)
            if cleaned:
                if cur_kind != "para":
                    flush()
                    cur_kind = "para"
                cur_block.append(cleaned)
        flush()

    return "\n\n".join(b for b in blocks if b.strip())


def parse_markdown(text: str, error_cls):
    """Parse Markdown into (units, preview_sections, stripped_source)."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = _strip_frontmatter(normalized.split("\n"))
    stripped_source = "\n".join(lines)

    raw_sections = []  # dicts: section, heading, level, raw_lines
    stack = []
    cur = {"section": None, "heading": None, "level": 0, "raw_lines": []}
    fence = None

    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        if fence is not None:
            cur["raw_lines"].append(line)
            if _is_fence_close(line, fence[0], fence[1]):
                fence = None
            i += 1
            continue

        opened = _is_fence_open(line)
        if opened is not None:
            fence = opened
            cur["raw_lines"].append(line)
            i += 1
            continue

        heading_level = None
        heading_raw = None
        step = 1

        atx = _ATX_RE.match(line)
        if atx:
            candidate = atx.group(2).strip()
            if candidate and any(ch not in "# \t" for ch in candidate):
                heading_level = len(atx.group(1))
                heading_raw = candidate
        elif i + 1 < n and _is_plain_setext_candidate(line):
            setext = _SETEXT_RE.match(lines[i + 1])
            if setext:
                heading_level = 1 if setext.group(1).startswith("=") else 2
                heading_raw = line.strip()
                step = 2

        if heading_level is not None:
            clean_title = _clean_inline(heading_raw)
            if clean_title:
                raw_sections.append(cur)
                while stack and stack[-1][0] >= heading_level:
                    stack.pop()
                stack.append((heading_level, clean_title))
                cur = {
                    "section": format_section(stack),
                    "heading": clean_title,
                    "level": heading_level,
                    "raw_lines": [],
                }
                i += step
                continue

        cur["raw_lines"].append(line)
        i += 1

    raw_sections.append(cur)

    units = []
    preview_sections = []
    total = len(raw_sections)
    for idx, sec in enumerate(raw_sections):
        raw_body = "\n".join(sec["raw_lines"]).strip("\n")
        clean_body = _clean_markdown_body(sec["raw_lines"])
        has_heading = sec["heading"] is not None

        if has_heading or raw_body.strip() or clean_body.strip():
            preview_sections.append(
                {
                    "section": sec["section"],
                    "heading": sec["heading"],
                    "level": sec["level"],
                    "body": raw_body,
                }
            )

        if clean_body.strip():
            units.append((None, sec["section"], clean_body))
        elif has_heading:
            next_level = raw_sections[idx + 1]["level"] if idx + 1 < total else 0
            # Leaf heading without body emits its own title; parent heading immediately
            # followed by a deeper subheading does not emit an empty fragment.
            if next_level == 0 or next_level <= sec["level"]:
                units.append((None, sec["section"], sec["heading"]))

    if not units:
        raise error_cls("empty_text")
    return units, preview_sections, stripped_source


# --- DOCX parsing (stdlib zipfile + xml.etree.ElementTree) ---


def _reject_dtd(data: bytes, error_cls):
    low = data.lower()
    if b"<!doctype" in low or b"<!entity" in low:
        raise error_cls("invalid_docx")
    if data.startswith((b"\x00\x00\xfe\xff", b"\xff\xfe\x00\x00")):
        sample = data[:65536].decode("utf-32", errors="ignore").lower()
        if "<!doctype" in sample or "<!entity" in sample:
            raise error_cls("invalid_docx")
    elif data.startswith((b"\xff\xfe", b"\xfe\xff")):
        sample = data[:65536].decode("utf-16", errors="ignore").lower()
        if "<!doctype" in sample or "<!entity" in sample:
            raise error_cls("invalid_docx")
    elif b"\x00" in data[:128]:
        for enc in ("utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be"):
            sample = data[:65536].decode(enc, errors="ignore").lower()
            if "<!doctype" in sample or "<!entity" in sample:
                raise error_cls("invalid_docx")


def _read_zip_xml(zf: zipfile.ZipFile, info: zipfile.ZipInfo, limit: int, error_cls) -> bytes:
    if info.file_size > limit:
        raise error_cls("invalid_docx")
    if (
        info.file_size > DOCX_RATIO_MIN_BYTES
        and info.compress_size > 0
        and (info.file_size / info.compress_size) > DOCX_MAX_COMPRESSION_RATIO
    ):
        raise error_cls("invalid_docx")
    with zf.open(info, "r") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise error_cls("invalid_docx")
    if len(data) > DOCX_RATIO_MIN_BYTES:
        if info.compress_size <= 0 or (len(data) / info.compress_size) > DOCX_MAX_COMPRESSION_RATIO:
            raise error_cls("invalid_docx")
    _reject_dtd(data, error_cls)
    return data


def _ns_prefix(root: ET.Element) -> str:
    if root.tag.startswith("{") and "}" in root.tag:
        return root.tag[: root.tag.index("}") + 1]
    return f"{{{W_NS}}}"


def _parse_styles(styles_root: ET.Element, w: str) -> dict:
    styles = {}
    t_style = f"{w}style"
    a_type = f"{w}type"
    a_id = f"{w}styleId"
    t_name = f"{w}name"
    t_based = f"{w}basedOn"
    t_ppr = f"{w}pPr"
    t_outline = f"{w}outlineLvl"
    a_val = f"{w}val"

    for style in styles_root.findall(t_style):
        if style.get(a_type) != "paragraph":
            continue
        style_id = style.get(a_id)
        if not style_id:
            continue
        name_el = style.find(t_name)
        based_el = style.find(t_based)
        outline = None
        ppr = style.find(t_ppr)
        if ppr is not None:
            ol = ppr.find(t_outline)
            if ol is not None and ol.get(a_val) is not None:
                try:
                    outline = int(ol.get(a_val))
                except ValueError:
                    outline = None
        styles[style_id] = {
            "name": name_el.get(a_val) if name_el is not None else None,
            "based_on": based_el.get(a_val) if based_el is not None else None,
            "outline": outline,
        }
    return styles


def _heading_level_from_name(value):
    if not value:
        return None
    norm = value.casefold().strip()
    match = _HEADING_NAME_RE.match(norm)
    if match:
        return int(match.group(1))
    if _TITLE_NAME_RE.match(norm):
        return 1
    return None


def _resolve_style_outline(styles: dict, style_id: str):
    cur = style_id
    seen = set()
    for _ in range(16):
        if not cur or cur in seen or cur not in styles:
            return None
        seen.add(cur)
        info = styles[cur]
        if info["outline"] is not None:
            return info["outline"]
        cur = info["based_on"]
    return None


def _paragraph_heading_level(p_elem: ET.Element, w: str, styles: dict):
    ppr = p_elem.find(f"{w}pPr")
    if ppr is None:
        return None
    a_val = f"{w}val"
    ol = ppr.find(f"{w}outlineLvl")
    if ol is not None and ol.get(a_val) is not None:
        try:
            lvl = int(ol.get(a_val))
        except ValueError:
            lvl = None
        if lvl is not None:
            if 0 <= lvl <= 5:
                return lvl + 1
            if lvl == 9:
                return None

    pstyle_el = ppr.find(f"{w}pStyle")
    style_id = pstyle_el.get(a_val) if pstyle_el is not None else None
    if not style_id:
        return None

    outline = _resolve_style_outline(styles, style_id)
    if outline is not None:
        if 0 <= outline <= 5:
            return outline + 1
        if outline == 9:
            return None

    cur = style_id
    seen = set()
    for _ in range(16):
        if not cur or cur in seen:
            break
        seen.add(cur)
        level = _heading_level_from_name(cur)
        if level is not None:
            return level
        info = styles.get(cur)
        if not info:
            break
        level = _heading_level_from_name(info["name"])
        if level is not None:
            return level
        cur = info["based_on"]
    return None


def _extract_run_text(run_elem: ET.Element, w: str, parts: list[str]):
    t_t = f"{w}t"
    t_br = f"{w}br"
    t_cr = f"{w}cr"
    t_tab = f"{w}tab"
    t_nbh = f"{w}noBreakHyphen"
    for child in run_elem:
        tag = child.tag
        if tag == t_t:
            if child.text:
                parts.append(child.text)
        elif tag == t_br or tag == t_cr:
            parts.append("\n")
        elif tag == t_tab:
            parts.append("\t")
        elif tag == t_nbh:
            parts.append("-")
        # Explicitly skip w:softHyphen, w:instrText, w:delText, w:fldChar,
        # w:footnoteReference, w:rPr, w:drawing, etc.


def _extract_paragraph_text(p_elem: ET.Element, w: str) -> str:
    parts = []
    t_r = f"{w}r"
    t_del = f"{w}del"
    t_hyperlink = f"{w}hyperlink"
    t_ins = f"{w}ins"
    t_sdt = f"{w}sdt"
    t_sdt_content = f"{w}sdtContent"
    t_smart = f"{w}smartTag"

    def walk(node, depth=0):
        if depth > 32:
            return
        for child in node:
            tag = child.tag
            if tag == t_r:
                _extract_run_text(child, w, parts)
            elif tag == t_del:
                continue
            elif tag in (t_hyperlink, t_ins, t_smart):
                walk(child, depth + 1)
            elif tag == t_sdt:
                content = child.find(t_sdt_content)
                if content is not None:
                    walk(content, depth + 1)

    walk(p_elem)
    text = "".join(parts).replace("\r\n", "\n").replace("\r", "\n")
    return text.strip()


def _iter_container_items(container: ET.Element, w: str, depth: int = 0):
    if depth > 32:
        return
    t_p = f"{w}p"
    t_tbl = f"{w}tbl"
    t_sdt = f"{w}sdt"
    t_sdt_content = f"{w}sdtContent"
    for child in container:
        tag = child.tag
        if tag == t_p:
            yield ("p", child)
        elif tag == t_tbl:
            yield ("tbl", child)
        elif tag == t_sdt:
            content = child.find(t_sdt_content)
            if content is not None:
                yield from _iter_container_items(content, w, depth + 1)


def _iter_table_children(node: ET.Element, w: str, target_tag: str, depth: int = 0):
    if depth > 32:
        return
    t_sdt = f"{w}sdt"
    t_sdt_content = f"{w}sdtContent"
    for child in node:
        if child.tag == target_tag:
            yield child
        elif child.tag == t_sdt:
            content = child.find(t_sdt_content)
            if content is not None:
                yield from _iter_table_children(content, w, target_tag, depth + 1)


def _extract_cell_text(tc_elem: ET.Element, w: str) -> str:
    texts = []

    def collect(node, depth=0):
        if depth > 16:
            return
        for kind, item in _iter_container_items(node, w):
            if kind == "p":
                p_text = _extract_paragraph_text(item, w)
                if p_text:
                    texts.append(" ".join(p_text.split()))
            elif kind == "tbl":
                for tr in _iter_table_children(item, w, f"{w}tr"):
                    for sub_tc in _iter_table_children(tr, w, f"{w}tc"):
                        collect(sub_tc, depth + 1)

    collect(tc_elem)
    return " ".join(texts)


def _extract_table_rows(tbl_elem: ET.Element, w: str) -> list[list[str]]:
    rows = []
    for tr in _iter_table_children(tbl_elem, w, f"{w}tr"):
        cells = [_extract_cell_text(tc, w) for tc in _iter_table_children(tr, w, f"{w}tc")]
        if any(cells):
            rows.append(cells)
    return rows


def parse_docx(path: Path, error_cls):
    """Parse DOCX safely into (units, preview_sections)."""
    if path.stat().st_size > DOCX_MAX_ARCHIVE_BYTES:
        raise error_cls("invalid_docx")
    with path.open("rb") as stream:
        head = stream.read(8)
    if head == OLE2_MAGIC:
        raise error_cls("encrypted_docx")
    if not head.startswith(ZIP_LOCAL_MAGIC):
        raise error_cls("invalid_docx")

    try:
        with zipfile.ZipFile(path, "r") as zf:
            infos = zf.infolist()
            if len(infos) > DOCX_MAX_ENTRIES:
                raise error_cls("invalid_docx")
            by_name = {info.filename: info for info in infos}
            by_lower = {info.filename.lower(): info for info in infos}

            doc_info = by_name.get("word/document.xml") or by_lower.get("word/document.xml")
            if doc_info is None:
                raise error_cls("invalid_docx")
            doc_bytes = _read_zip_xml(zf, doc_info, DOCX_MAX_XML_BYTES, error_cls)

            styles_info = by_name.get("word/styles.xml") or by_lower.get("word/styles.xml")
            styles_bytes = (
                _read_zip_xml(zf, styles_info, DOCX_MAX_STYLES_BYTES, error_cls)
                if styles_info is not None
                else None
            )

        doc_root = ET.fromstring(doc_bytes)
        w = _ns_prefix(doc_root)
        styles = {}
        if styles_bytes is not None:
            styles_root = ET.fromstring(styles_bytes)
            styles = _parse_styles(styles_root, _ns_prefix(styles_root))
        body_el = doc_root.find(f"{w}body")
        if body_el is None:
            raise error_cls("invalid_docx")
    except error_cls:
        raise
    except (
        zipfile.BadZipFile,
        ET.ParseError,
        zlib.error,
        RuntimeError,
        ValueError,
        KeyError,
        EOFError,
        NotImplementedError,
        OverflowError,
    ):
        raise error_cls("invalid_docx") from None

    raw_sections = []
    stack = []
    cur = {"section": None, "heading": None, "level": 0, "texts": [], "blocks": []}

    for kind, item in _iter_container_items(body_el, w):
        if kind == "p":
            text = _extract_paragraph_text(item, w)
            if not text:
                continue
            h_level = _paragraph_heading_level(item, w, styles)
            if h_level is not None:
                clean_title = " ".join(text.split())
                if clean_title:
                    raw_sections.append(cur)
                    while stack and stack[-1][0] >= h_level:
                        stack.pop()
                    stack.append((h_level, clean_title))
                    cur = {
                        "section": format_section(stack),
                        "heading": clean_title,
                        "level": h_level,
                        "texts": [],
                        "blocks": [],
                    }
                    continue
            cur["texts"].append(text)
            cur["blocks"].append({"type": "p", "text": text})
        elif kind == "tbl":
            rows = _extract_table_rows(item, w)
            if not rows:
                continue
            table_text = "\n".join(
                " | ".join(cell for cell in row if cell) for row in rows
            )
            if table_text.strip():
                cur["texts"].append(table_text)
                cur["blocks"].append({"type": "table", "rows": rows})

    raw_sections.append(cur)

    units = []
    preview_sections = []
    total = len(raw_sections)
    for idx, sec in enumerate(raw_sections):
        body_text = "\n\n".join(sec["texts"])
        has_heading = sec["heading"] is not None

        if has_heading or body_text.strip():
            preview_sections.append(
                {
                    "section": sec["section"],
                    "heading": sec["heading"],
                    "level": sec["level"],
                    "body": body_text,
                    "blocks": sec["blocks"],
                }
            )

        if body_text.strip():
            units.append((None, sec["section"], body_text))
        elif has_heading:
            next_level = raw_sections[idx + 1]["level"] if idx + 1 < total else 0
            if next_level == 0 or next_level <= sec["level"]:
                units.append((None, sec["section"], sec["heading"]))

    if not units:
        raise error_cls("empty_text")
    return units, preview_sections


def sections_from_fragments(rows) -> list[dict]:
    """Reconstruct DocSection list from stored DB fragments, deduplicating chunk overlaps."""
    sentinel = object()
    sections = []
    cur_section = sentinel
    cur_text = ""
    prev_start = None
    prev_stop = None

    def flush():
        if cur_section is sentinel:
            return
        if cur_section is None:
            heading = None
            level = 0
        else:
            parts = cur_section.split(" / ")
            heading = parts[-1]
            level = min(6, len(parts))
        sections.append(
            {
                "section": cur_section,
                "heading": heading,
                "level": level,
                "body": cur_text,
            }
        )

    for row in rows:
        sec = row["section"]
        start = row["start"]
        stop = row["stop"]
        body = row["body"]
        if sec != cur_section:
            flush()
            cur_section = sec
            cur_text = body
            prev_start = start
            prev_stop = stop
            continue
        if (
            start is not None
            and prev_stop is not None
            and prev_start is not None
            and start > prev_start
            and start < prev_stop
        ):
            overlap = prev_stop - start
            if overlap < len(body):
                cur_text += body[overlap:]
        else:
            cur_text += "\n\n" + body
        prev_start = start
        prev_stop = stop

    flush()
    return sections

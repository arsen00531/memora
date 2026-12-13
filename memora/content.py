import re
from pathlib import Path

from pypdf import PdfReader
from pypdf.errors import PyPdfError

from .formats import (
    DOCX_MAX_ARCHIVE_BYTES,
    DOCX_MAX_COMPRESSION_RATIO,
    DOCX_MAX_ENTRIES,
    DOCX_MAX_STYLES_BYTES,
    DOCX_MAX_XML_BYTES,
    MAX_TEXT_BYTES,
    SECTION_MAX_LEN,
    UTF16_UTF32_BOMS,
    decode_text,
    format_section,
    parse_docx,
    parse_markdown,
    sections_from_fragments,
)


class InputError(ValueError):
    """Stable error code, without the contents of the source."""


EXTENSION_KIND = {
    ".txt": "txt",
    ".pdf": "pdf",
    ".md": "md",
    ".markdown": "md",
    ".docx": "docx",
}
SUPPORTED_EXTENSIONS = frozenset(EXTENSION_KIND)


def detect_kind(path: Path) -> str:
    kind = EXTENSION_KIND.get(Path(path).suffix.lower())
    if kind is None:
        raise InputError("unsupported_format")
    return kind


def embedding_text(body: str, section: str | None = None) -> str:
    return f"{section}\n{body}" if section else body


def extract(path: Path, encoding=None):
    kind = detect_kind(path)
    if kind == "txt":
        text, codec = decode_text(path, encoding, InputError)
        if not text.strip():
            raise InputError("empty_text")
        return [(None, None, text)], codec, []
    if kind == "md":
        text, codec = decode_text(path, encoding, InputError)
        units, _, _ = parse_markdown(text, InputError)
        return units, codec, []
    if kind == "docx":
        units, _ = parse_docx(path, InputError)
        return units, None, []
    try:
        with path.open("rb") as stream:
            reader = PdfReader(stream)
            if reader.is_encrypted:
                raise InputError("encrypted_pdf")
            pages = [(i, None, page.extract_text() or "") for i, page in enumerate(reader.pages, 1)]
    except InputError:
        raise
    except (PyPdfError, ValueError, IndexError, KeyError, TypeError, RecursionError):
        raise InputError("invalid_pdf") from None
    if not pages:
        raise InputError("invalid_pdf")
    return pages, None, [i for i, _, text in pages if not text.strip()]


def load_document_sections(path: Path, kind: str, encoding=None):
    """Build DocSection list (and raw source for md) from the original file on disk."""
    if kind == "md":
        text, _ = decode_text(path, encoding, InputError)
        _, sections, stripped = parse_markdown(text, InputError)
        return sections, stripped
    if kind == "docx":
        _, sections = parse_docx(path, InputError)
        return sections, None
    raise InputError("unsupported_format")


def chunks(text):
    """Offsets are Python character indices within a page or section text."""
    words = list(re.finditer(r"\S+", text))
    first = 0
    while first < len(words):
        end = min(first + 240, len(words))
        if end < len(words):
            for boundary in range(end, first + 159, -1):
                gap = text[words[boundary - 1].end():words[boundary].start()]
                if "\n\n" in gap.replace("\r\n", "\n"):
                    end = boundary
                    break
        start, stop = words[first].start(), words[end - 1].end()
        yield start, stop, text[start:stop]
        if end == len(words):
            break
        first = end - 40


def normalize(text):
    return text.lower().replace("ё", "е")


STOP = set("а без бы в во где для до за и из или как какой какая какие каком кто на не о от по при с со у что почему сколько".split())


def match_expression(query):
    if len(query) > 4096:
        raise InputError("query_too_long")
    # Quote literals. Keep the parts of an identifier adjacent in the FTS index.
    terms = re.findall(r"[^\W_]+(?:[-_.][^\W_]+)*", normalize(query))
    unique = dict.fromkeys(t for t in terms if t not in STOP)
    if len(unique) > 128:
        raise InputError("query_too_long")
    return " OR ".join(f'"{term}"' for term in unique)

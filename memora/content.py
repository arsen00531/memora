import re
from pathlib import Path

from pypdf import PdfReader
from pypdf.errors import PyPdfError


class InputError(ValueError):
    """Stable error code, without the contents of the source."""


UTF16_UTF32_BOMS = (b"\x00\x00\xfe\xff", b"\xff\xfe\x00\x00", b"\xff\xfe", b"\xfe\xff")


def extract(path: Path, encoding=None):
    if path.suffix.lower() == ".txt":
        data = path.read_bytes()
        if encoding not in (None, "utf-8", "utf-8-sig", "cp1251"):
            raise InputError("unsupported_encoding")
        if encoding is None and data.startswith(UTF16_UTF32_BOMS):
            raise InputError("invalid_encoding")
        codec = encoding or "utf-8-sig"
        try:
            text = data.decode(codec)
        except UnicodeDecodeError:
            if encoding or data.startswith(b"\xef\xbb\xbf"):
                raise InputError("invalid_encoding") from None
            codec = "cp1251"
            try:
                text = data.decode(codec)
            except UnicodeDecodeError:
                raise InputError("invalid_encoding") from None
        if "\0" in text:
            raise InputError("invalid_encoding")
        if not text.strip():
            raise InputError("empty_text")
        return [(None, text)], codec, []
    if path.suffix.lower() != ".pdf":
        raise InputError("unsupported_format")
    try:
        with path.open("rb") as stream:
            reader = PdfReader(stream)
            if reader.is_encrypted:
                raise InputError("encrypted_pdf")
            pages = [(i, page.extract_text() or "") for i, page in enumerate(reader.pages, 1)]
    except InputError:
        raise
    except (PyPdfError, ValueError, IndexError, KeyError, TypeError, RecursionError):
        raise InputError("invalid_pdf") from None
    if not pages:
        raise InputError("invalid_pdf")
    return pages, None, [i for i, text in pages if not text.strip()]


def chunks(text):
    """Offsets are Python character indices within a page or the original text."""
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

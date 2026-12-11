"""Build or verify the local Memora evaluation corpus. No search is run."""
import json
import os
import sys
from collections import Counter
from pathlib import Path

from pypdf import PdfReader
from reportlab.lib.pagesizes import A5
from reportlab.lib.utils import simpleSplit
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "materials"


def read(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def filename(doc):
    return f'{doc["id"]} {doc["title"]}.{doc["kind"]}'


def render(doc, path):
    c = Canvas(str(path), pagesize=A5, invariant=1)
    c.setTitle(doc["title"])
    width, height = A5
    for n, body in enumerate(doc["pages"], 1):
        c.setFillColorRGB(.26, .22, .62)
        c.rect(32, height - 52, 36, 4, fill=1, stroke=0)
        c.setFont("Body", 10)
        c.drawRightString(width - 32, height - 54, f"{n} / {len(doc['pages'])}")
        c.drawString(32, 32, doc["title"])
        size = 25 if n == 1 else 16
        c.setFont("Body", size)
        c.setFillColorRGB(.09, .12, .2)
        y = height - (200 if n == 1 else 116)
        for line in simpleSplit(body, "Body", size, width - 64):
            if y < 72 or pdfmetrics.stringWidth(line, "Body", size) > width - 64:
                raise ValueError(path)
            c.drawString(32, y, line)
            y -= size * 1.45
        c.showPage()
    c.save()


def build(docs):
    OUT.mkdir(exist_ok=True)
    font = Path(os.environ["WINDIR"]) / "Fonts" / "arial.ttf"
    pdfmetrics.registerFont(TTFont("Body", str(font)))
    with (OUT / "notes.jsonl").open("w", encoding="utf-8", newline="\n") as f:
        for d in docs:
            if d["kind"] == "note":
                note = {key: d[key] for key in ("id", "title", "text")}
                print(json.dumps(note, ensure_ascii=False), file=f)
            elif d["kind"] == "txt":
                (OUT / filename(d)).write_bytes(d["text"].encode(d["encoding"]))
            else:
                render(d, OUT / filename(d))


def verify(docs):
    assert len({d["id"] for d in docs}) == len(docs) == 100
    assert Counter(d["kind"] for d in docs) == dict(note=40, txt=40, pdf=20)
    assert Counter(d["topic"] for d in docs).most_common()[-1][1] == 5
    assert {p.name for p in OUT.iterdir()} == {"notes.jsonl"} | {
        filename(d) for d in docs if d["kind"] != "note"}
    notes = read(OUT / "notes.jsonl")
    assert len(notes) == len({n["id"] for n in notes}) == 40
    by_id = {n["id"]: n for n in notes}
    contents = {}
    topics = {d["id"]: d["topic"] for d in docs}
    for d in docs:
        key = d["id"]
        path = OUT / filename(d)
        if d["kind"] == "pdf":
            pages = PdfReader(path).pages
            assert len(pages) == len(d["pages"]) == 3
            for n, page in enumerate(pages, 1):
                text = " ".join(page.extract_text().split())
                assert d["pages"][n-1] in text, (key, n, text)
                contents[key, n] = text
        else:
            if d["kind"] == "note":
                assert by_id[key]["title"] == d["title"]
                text = by_id[key]["text"]
            else:
                text = path.read_text(encoding=d["encoding"])
            assert text == d["text"], key
            contents[key, None] = text
    seen, queries, targets = set(), set(), set()
    for split in ("dev", "test"):
        rows = read(ROOT / f"{split}.jsonl")
        assert Counter(q["type"] for q in rows) == dict(
            exact=10, paraphrase=10, contrast=10, negative=5)
        group = {q["topic"] for q in rows}
        assert len(group) == 10 and not seen & group
        seen.update(group)
        for i, q in enumerate(rows, 1):
            assert q["qid"] == f"{split}-{i:02}" and q["query"] not in queries
            queries.add(q["query"])
            assert len(q["expected"]) == (0 if q["type"] == "negative" else 1)
            for answer in q["expected"]:
                key, n = answer["id"], answer["page"]
                assert topics[key] == q["topic"] and key not in targets
                targets.add(key)
                hits = [loc for loc, text in contents.items() if answer["evidence"] in text]
                assert hits == [(key, n)], (q["qid"], hits)
                if q["type"] == "exact":
                    assert q["query"] in contents[key, n]
        print(split, "OK", dict(Counter(q["type"] for q in rows)))
    assert seen == set(topics.values())
    print("OK: 100 materials, 60 PDF pages, 60 unique evidence locations")


if __name__ == "__main__":
    if not __debug__ or sys.argv[1:] not in (["build"], ["verify"]):
        raise SystemExit("Run python corpus.py build|verify without -O")
    sources = read(ROOT / "sources.jsonl")
    if sys.argv[1] == "build":
        build(sources)
    verify(sources)

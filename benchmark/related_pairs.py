"""Evaluate paired excerpts through the local worker on a disposable library."""
import json
import os
from collections import defaultdict
from pathlib import Path
from tempfile import TemporaryDirectory

from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont

from benchmark.corpus import ROOT, render
from memora.core import Library
from memora.organization import analyze, passages
from memora.worker import Worker


def normalized(text):
    return " ".join(text.casefold().split())


def repeated_fragments(lib):
    by_text = defaultdict(lambda: defaultdict(list))
    for (mid,) in lib.db.execute("SELECT id FROM available WHERE kind='pdf'"):
        rows = lib.db.execute(
            "SELECT id,body,NULL,page FROM fragments WHERE material_id=? ORDER BY ordinal", (mid,)
        ).fetchall()
        cleaned = passages(rows)
        for fid, body, _, _ in rows:
            by_text[normalized(cleaned.get(fid, body))][mid].append(fid)
    return [fid for docs in by_text.values() if len(docs) >= 3
            for fragments in docs.values() for fid in fragments]


def collect(worker, ids):
    reverse = {mid: key for key, mid in ids.items()}
    result = {}
    for key, mid in ids.items():
        hits = worker.dispatch("related", {"id": mid})["hits"]
        result[key] = [dict(target=reverse[h["id"]], source_page=h["origin_page"],
                            target_page=h["page"], source_excerpt=h["origin"],
                            target_excerpt=h["excerpt"]) for h in hits]
    return result


def assess(hits, docs):
    shown = relevant = supported = covered = 0
    for key, pairs in hits.items():
        source = docs[key]
        found = False
        for pair in pairs:
            target = docs[pair["target"]]
            same = source["fact"] == target["fact"] and source != target
            both = same and all(
                doc["page"] == pair[side + "_page"]
                and normalized(doc["evidence"]) in normalized(pair[side + "_excerpt"])
                for doc, side in ((source, "source"), (target, "target")))
            pair.update(relevant=same, supported=both)
            shown += 1
            relevant += same
            supported += both
            found |= both
        covered += found
    return dict(sources=len(hits), shown=shown, relevant=relevant,
                both_excerpts_and_pages=supported, sources_with_support=covered)


def evaluate():
    cases = json.loads((ROOT / "related-cases.json").read_text(encoding="utf-8"))
    docs = {doc["id"]: doc for doc in cases["documents"]}
    font = Path(os.environ["WINDIR"]) / "Fonts" / "arial.ttf"
    pdfmetrics.registerFont(TTFont("Body", str(font)))
    with TemporaryDirectory() as tmp, Library(Path(tmp) / "pairs.db") as lib:
        ids = {}
        for key, doc in docs.items():
            if "pages" in doc:
                path = Path(tmp) / (doc["title"] + ".pdf")
                pages = [cases["notice"] if p == "@notice" else p for p in doc["pages"]]
                render(dict(doc, pages=pages), path)
                item = lib.add_file(path)
            else:
                item = lib.add_note(doc["text"], doc["title"])
            ids[key] = item["id"]
        worker = Worker(lib)
        model = worker.get_encoder()
        if model is None:
            raise RuntimeError("Local Small INT8 required")
        list(analyze(lib, worker.background))
        baseline = collect(worker, ids)
        excluded = repeated_fragments(lib)
        # related() joins base embeddings for both sides. Only this temporary
        # library is modified; the texts and the production ranker are identical.
        with lib.db:
            lib.db.executemany("DELETE FROM embeddings WHERE model=? AND fragment_id=?",
                               [(model.key, fid) for fid in excluded])
        candidate = collect(worker, ids)
    runs = {"baseline": baseline, "candidate": candidate}
    return dict(model=model.key, excluded_fragments=len(excluded),
                summary={name: assess(hits, docs) for name, hits in runs.items()}, pairs=runs)


if __name__ == "__main__":
    report = evaluate()
    (ROOT / "related-pairs-v1.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(report["excluded_fragments"], report["summary"])

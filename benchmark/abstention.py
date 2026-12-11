"""Calibrate semantic top-score abstention on dev, then apply once to new cases."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont

from benchmark.corpus import render
from benchmark.evaluate import ROOT, populate, read
from memora.core import Library
from memora.worker import Worker


def observe(worker, ids, qid, kind, query, expected=None, page=None):
    reply = worker.dispatch("search", {"query": query, "mode": "semantic"})
    if reply["mode"] != "semantic" or not reply["hits"]:
        raise RuntimeError("Expected a populated local semantic index")
    hits = [dict(id=ids[h["id"]], page=h["page"], score=h["score"], excerpt=h["excerpt"])
            for h in reply["hits"]]
    return dict(qid=qid, kind=kind, query=query, expected=expected, page=page, hits=hits,
                rank=next((i for i, h in enumerate(hits, 1) if h["id"] == expected), 0))


def summarize(rows, threshold):
    positives = [r for r in rows if r["expected"]]
    kept = [r for r in positives if r["hits"][0]["score"] >= threshold]
    pdf = [r for r in positives if r["page"]]
    negative = {}
    for r in rows:
        if not r["expected"]:
            group = negative.setdefault(r["kind"], {"returned": 0, "total": 0})
            group["total"] += 1
            group["returned"] += int(r["hits"][0]["score"] >= threshold)
    return dict(positive=len(positives), positive_rejected=len(positives)-len(kept),
                hit5=sum(bool(r["rank"]) for r in kept),
                mrr5=round(sum(1/r["rank"] for r in kept if r["rank"])/len(positives), 4),
                pdf_top1=[sum(r["rank"] == 1 and r["hits"][0]["page"] == r["page"]
                              and r["hits"][0]["score"] >= threshold for r in pdf), len(pdf)],
                negative=negative)


def choose(dev):
    # Maximize rejected negatives subject to retaining every dev Hit@5.
    # Break ties toward the lowest threshold. Zero represents no abstention.
    baseline = summarize(dev, -1)
    options = []
    for n in range(201):
        threshold = n / 200
        summary = summarize(dev, threshold)
        if summary["hit5"] == baseline["hit5"]:
            options.append((sum(v["returned"] for v in summary["negative"].values()), threshold))
    return min(options)[1]


def diagnose(worker, ids, record):
    retrieval = worker.retrieval
    vec = worker.encoder.encode([record["query"]], query=True)[0]
    order = retrieval.index.search(vec, len(retrieval.index.ids))
    fragments = {row["id"]: ids[row["material_id"]] for row in
                 worker.lib.db.execute("SELECT id,material_id FROM fragments")}
    seen = set()
    for fid, score in order:
        key = fragments[fid]
        seen.add(key)
        if key == record["expected"]:
            return dict(document_rank=len(seen), best_expected_score=score)
    raise ValueError(record["expected"])


def evaluate():
    cases = json.loads((ROOT / "abstention-cases.json").read_text(encoding="utf-8"))
    with TemporaryDirectory() as tmp, Library(Path(tmp)/"search.db") as lib:
        ids = populate(lib)
        worker = Worker(lib)
        dev = []
        for q in read(ROOT / "dev.jsonl"):
            expected = next(iter(q["expected"]), {})
            row = observe(worker, ids, q["qid"], q["type"], q["query"],
                          expected.get("id"), expected.get("page"))
            if q["qid"] in ("dev-16", "dev-27"):
                row["full_index"] = diagnose(worker, ids, row)
            dev.append(row)
        for kind in ("missing_detail", "absent_topic"):
            for i, query in enumerate(cases["dev_" + kind], 1):
                dev.append(observe(worker, ids, f"extra-{kind}-{i}", kind, query))
        threshold = choose(dev)
        pdfmetrics.registerFont(TTFont("Body", str(Path(os.environ["WINDIR"])/"Fonts"/"arial.ttf")))
        for doc in cases["check"]:
            if "pages" in doc:
                path = Path(tmp)/(doc["id"] + ".pdf")
                render(doc, path)
                item = lib.add_file(path, doc["title"])
            else:
                item = lib.add_note(doc["text"], doc["title"])
            ids[item["id"]] = doc["id"]
            expected_page = doc.get("page")
            bodies = lib.db.execute("SELECT body FROM fragments WHERE material_id=? AND page IS ?",
                                    (item["id"], expected_page))
            if not any(doc["evidence"] in " ".join(body.split()) for body, in bodies):
                raise ValueError(f"Evidence missing in {doc['id']}")
        check = []
        for doc in cases["check"]:
            key = doc["id"]
            check.append(observe(worker, ids, key+"-yes", "positive", doc["positive"], key, doc.get("page")))
            for field, kind in (("missing", "missing_detail"), ("absent", "absent_topic")):
                check.append(observe(worker, ids, key+"-"+field, kind, doc[field]))
        report = dict(model=worker.encoder.key, threshold=threshold)
        for name, rows in (("dev", dev), ("check", check)):
            report[name] = dict(baseline=summarize(rows, -1), candidate=summarize(rows, threshold),
                                rows=rows)
    return report


if __name__ == "__main__":
    report = evaluate()
    (ROOT / "abstention-v1.json").write_text(json.dumps(report, ensure_ascii=False, indent=2)
                                            + "\n", encoding="utf-8")
    print(report["threshold"])
    for name in ("dev", "check"):
        print(name, report[name]["baseline"], report[name]["candidate"])

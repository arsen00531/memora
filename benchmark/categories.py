"""Compare v0.5.0 topic prototypes with one extra example per category."""
import csv
import hashlib
import json
import platform
import sys
from collections import Counter
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import numpy as np

from benchmark.evaluate import ROOT, populate
from memora.core import Library
from memora.organization import TOPICS, analyze, classify
from memora.worker import Worker


# Frozen after baseline error analysis on category-dev, before running category-check.
EXAMPLES = {
    "tech": "Администратор восстановил копию базы, устранил сбой печати и подготовил новую сборку программы.",
    "science": "На семинаре разобрали связи между узлами. В журнале наблюдений записали положение небесного тела.",
    "design": "Для обложки выбрали краску и бумагу, согласовали макет буклета и тираж.",
    "culture": "В читальном зале выдают исторические подлинники. Фотограф подобрал объектив для портрета.",
    "sport": "Игрок выиграл партию в третьем туре. Группа собирается на арене перед тренировкой.",
    "nature": "Весной у пруда считали птиц. В теплице следили за ростом рассады.",
    "craft": "Мастер вырезал полку для витрины, подогнал направляющие и проверил длину заготовки.",
    "food": "К утру пекари готовят заказ для кафе. Замешивают тесто и выпекают круассаны.",
    "finance": "Сотрудник проверил поступление денег и сверил кассовый отчёт с банковской выпиской.",
    "travel": "Уточнили время отправления парома и договорились, где сесть на обратный рейс.",
}


def evaluate(split):
    source = ROOT / f"category-{split}.tsv"
    with source.open(encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream, delimiter="\t"))
    labels = {row["id"]: row for row in rows}
    if len(labels) != len(rows):
        raise ValueError("Duplicate label ID")
    results = []
    with TemporaryDirectory() as tmp, Library(Path(tmp) / "categories.db") as lib:
        if split == "dev":
            ids = populate(lib)
        else:
            ids = {lib.add_note(row["text"], row["title"])["id"]: row["id"] for row in rows}
        if set(ids.values()) != set(labels):
            raise ValueError("Materials and labels differ")
        worker = Worker(lib)
        model = worker.get_encoder()
        if model is None:
            raise RuntimeError("Local Small INT8 required")
        extra = model.encode([EXAMPLES[key] for key in TOPICS], query=True)
        predictions = []

        def compare(vectors, prototypes, text):
            baseline = classify(vectors, prototypes, text)
            grouped = prototypes.reshape(len(TOPICS), 3, model.dim)
            extended = np.concatenate((grouped, extra[:, None, :]), axis=1)
            candidate = classify(vectors, extended.reshape(-1, model.dim), text)
            predictions.append((baseline[0], candidate[0]))
            return baseline

        with patch("memora.organization.classify", compare):
            for mid in analyze(lib, worker.background):
                key = ids[mid]
                allowed = labels[key]["allowed"]
                expected = [] if allowed == "-" else allowed.split(",")
                if set(expected) - TOPICS.keys():
                    raise ValueError(f"Unknown category for {key}")
                baseline, candidate = predictions.pop()
                results.append(dict(id=key, allowed=expected, baseline=baseline, candidate=candidate))
    if len(results) != len(labels):
        raise ValueError("Incomplete evaluation")
    return dict(model=model.key, split=split, labels_sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
                python=platform.python_version(), numpy=np.__version__, onnxruntime=version("onnxruntime"),
                summary={name: summarize(results, name) for name in ("baseline", "candidate")},
                results=sorted(results, key=lambda row: row["id"]))


def summarize(results, name):
    counts = Counter()
    errors = Counter()
    for row in results:
        allowed, prediction = row["allowed"], row[name]
        if prediction is None:
            outcome = "missed" if allowed else "correct_abstention"
        else:
            outcome = "correct" if prediction in allowed else "wrong"
        counts[outcome] += 1
        if outcome in ("missed", "wrong"):
            errors[",".join(allowed) or "-"] += 1
    return dict(total=len(results), assigned=counts["correct"] + counts["wrong"],
                **{k: counts[k] for k in ("correct", "wrong", "missed", "correct_abstention")},
                errors_by_expected=dict(sorted(errors.items())))


if __name__ == "__main__":
    if sys.argv[1:] not in (["dev"], ["check"]):
        raise SystemExit("usage: python -m benchmark.categories {dev|check}")
    report = evaluate(sys.argv[1])
    output = ROOT / f"category-{sys.argv[1]}-v1.json"
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(output.name, report["summary"])

"""Windows CPU benchmark for long documents and live background imports."""
import json
import os
import platform
import sys
from pathlib import Path
from statistics import median, quantiles
from tempfile import TemporaryDirectory
from time import monotonic, perf_counter, sleep

import psutil
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont

from benchmark.corpus import ROOT, render
from benchmark.evaluate import populate
from benchmark.semantic import offline
from memora.semantic import Retrieval
from memora.core import Library
from memora.worker import Worker


# Source, position (TXT tokenized by whitespace, PDF physical page), fact, query.
CASES = [
    ("txt", 0, "При запуске редуктора слышался свист из-за перекошенного ремня.",
     "Почему свистел редуктор при пуске?"),
    ("txt", 1780, "Для остановки течи поставили пробковую прокладку на фланец.",
     "Чем устранили подтекание на фланце?"),
    ("txt", 3599, "Защитную муфту покрасили охрой, чтобы отличать от запасной.",
     "Какого цвета стала защитная муфта?"),
    ("pdf", 1, "Компас на палубе отклонялся из-за железного ящика у стойки.",
     "Что мешало компасу показывать верное направление?"),
    ("pdf", 30, "Для проверки осадки судна выбрали створ у мельницы.",
     "В каком месте измеряли осадку судна?"),
    ("pdf", 60, "Ночной сигнал подавали тремя короткими вспышками синего фонаря.",
     "Каким световым сигналом пользовались ночью?"),
]


def build_files(folder):
    phrase = ("Испытательная лаборатория регистрировала последовательность "
              "электромеханических переключений. Ответственный проверял "
              "воспроизводимость промежуточных показаний измерительного преобразователя.").split()
    words = [phrase[i % len(phrase)] for i in range(3600)]
    for kind, offset, fact, _ in reversed(CASES):
        if kind == "txt":
            words[offset:offset+1] = [fact]
    txt = folder / "Протокол испытаний.txt"
    txt.write_text(" ".join(words), encoding="utf-8")
    pages = [f"Лист {i}. Во время обхода вахтенный записал положение указателя на шкале."
             for i in range(1, 61)]
    for kind, page, fact, _ in CASES:
        if kind == "pdf":
            pages[page-1] += " " + fact
    pdf = folder / "Судовой журнал.pdf"
    pdfmetrics.registerFont(TTFont("Body", str(Path(os.environ["WINDIR"])/"Fonts"/"arial.ttf")))
    render(dict(title=pdf.stem, pages=pages), pdf)
    return {"txt": txt, "pdf": pdf}


def quality(worker, ids, mode):
    results = []
    model = worker.encoder
    for kind, position, fact, query in CASES:
        evidence = []
        rows = worker.lib.db.execute(
            "SELECT ordinal,page,body FROM fragments WHERE material_id=? ORDER BY ordinal", (ids[kind],))
        for ordinal, page, body in rows:
            clean = " ".join(body.split())
            if fact in clean and (kind == "txt" or page == position):
                start = clean.index(fact)
                evidence.append(dict(ordinal=ordinal, page=page,
                    start_token=len(model.tokenizer.encode("passage: "+clean[:start]).ids)-1))
        if not evidence:
            raise RuntimeError(f"Missing fact at {kind} {position}")
        hits = worker.dispatch("search", {"query": query, "mode": mode})["hits"]
        rank = next((i for i, h in enumerate(hits, 1) if h["id"] == ids[kind]), None)
        best = hits[rank-1] if rank else None
        supported = bool(best and fact in " ".join(best["excerpt"].split())
                         and (kind == "txt" or best["page"] == position))
        results.append(dict(query=query, kind=kind, position=position, fact=fact, evidence=evidence,
                            document_rank=rank, best_page=best["page"] if best else None,
                            supported=supported, returned_documents=len(hits),
                            first_title=hits[0]["title"], first_page=hits[0]["page"]))
    return results


def timing(worker, busy=False):
    samples = []
    for _ in range(5):
        for *_, query in CASES:
            if busy and not worker.background.current:
                raise RuntimeError("Import inactive before timed search")
            start = perf_counter()
            worker.dispatch("search", {"query": query})
            samples.append(round((perf_counter()-start)*1000, 3))
    return dict(samples_ms=samples, median_ms=round(median(samples), 3),
                p95_ms=round(quantiles(samples, n=100, method="inclusive")[94], 3))


def run():
    sys.addaudithook(offline)
    with TemporaryDirectory() as tmp:
        folder = Path(tmp)
        path = folder / "long.db"
        files = build_files(folder)
        with Library(path) as lib:
            populate(lib)
            start = perf_counter()
            ids = {k: lib.add_file(p)["id"] for k, p in files.items()}
            import_s = perf_counter()-start
            worker = Worker(lib)
            start = perf_counter()
            model = worker.get_encoder()
            if model is None:
                raise RuntimeError("Local Small INT8 required")
            load_s = perf_counter()-start
            engine = Retrieval(lib, model)
            start = perf_counter()
            count = engine.sync()
            index_s = perf_counter()-start
            lengths = {}
            for kind, mid in ids.items():
                bodies = lib.db.execute("SELECT body FROM fragments WHERE material_id=?", (mid,))
                sizes = [len(model.tokenizer.encode("passage: "+body).ids) for body, in bodies]
                lengths[kind] = dict(fragments=len(sizes), max_tokens=max(sizes),
                                     over_512=sum(n > 512 for n in sizes), file_bytes=files[kind].stat().st_size)
        db_bytes = path.stat().st_size
        with Library(path) as lib:
            worker = Worker(lib)
            worker.encoder = model
            start = perf_counter()
            worker.dispatch("search", {"query": CASES[0][-1]})
            first_ms = (perf_counter()-start)*1000
            results = {mode: quality(worker, ids, mode) for mode in ("semantic", "hybrid")}
            idle = timing(worker)
            jobs = []
            for i in range(6):
                p = folder / f"Партия {i}.txt"
                p.write_text((f"В партии {i} проверили сборку и упаковку комплектов. " * 480), encoding="utf-8")
                jobs.append(str(p))
            worker.dispatch("enqueue", {"paths": jobs})
            bg = worker.background
            start = monotonic()
            bg.start()
            try:
                while not bg.current:
                    if monotonic()-start > 30 or not worker.dispatch("status", {})["pending"]:
                        raise RuntimeError("Could not observe active import")
                    sleep(0.005)
                busy = timing(worker, busy=True)
                while worker.dispatch("status", {})["pending"]:
                    if monotonic()-start > 300:
                        raise RuntimeError("Import timed out")
                    sleep(0.05)
                if bg.errors or len(worker.dispatch("list", {})) != 102 + len(jobs):
                    raise RuntimeError(f"Incomplete import: {bg.errors}")
                queue_s = monotonic()-start
            finally:
                bg.close()
                bg.thread.join()
        return dict(model=model.key, python=platform.python_version(), cpu=platform.processor(),
                    platform=platform.platform(), ram_gib=round(psutil.virtual_memory().total/2**30, 2),
                    fragments=count, documents=102, pdf_pages=60, lengths=lengths,
                    import_two_files_s=round(import_s, 3), model_load_s=round(load_s, 3),
                    index_s=round(index_s, 3), db_bytes=db_bytes, first_search_ms=round(first_ms, 3),
                    idle=idle, during_import=busy, imported=len(jobs), queue_s=round(queue_s, 3),
                    peak_process_mib=round(psutil.Process().memory_info().peak_wset/2**20, 1),
                    quality=results)


if __name__ == "__main__":
    report = run()
    (ROOT/"long-documents-integrated.json").write_text(json.dumps(report, ensure_ascii=False, indent=2)
                                              + "\n", encoding="utf-8")
    print({k: v for k, v in report.items() if k not in ("quality", "idle", "during_import")})
    for phase in ("idle", "during_import"):
        print(phase, report[phase]["median_ms"], report[phase]["p95_ms"])

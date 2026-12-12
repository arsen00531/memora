"""Load, scaling, v0.5.0->v0.5.1 migration lock, and candidate-limit benchmarks."""
import argparse
import gc
import json
import os
import platform
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path
from statistics import median, quantiles
from tempfile import TemporaryDirectory
from time import monotonic, perf_counter, sleep
from uuid import uuid4

import numpy as np
import psutil

from benchmark.semantic import offline
from memora.content import normalize
from memora.core import Library
from memora.semantic import WINDOW_REVISION, Encoder, Retrieval

ROOT = Path(__file__).resolve().parent
REPORT_PATH = ROOT / "load-scale-v1.json"

QUERIES = [
    "как устроена индексация документов и поиск по смыслу",
    "проверка параметров насоса и давления в магистрали",
    "расписание учебных занятий и подготовка к экзамену",
    "отчёт по испытаниям датчика температуры на стенде",
    "настройка локальной базы данных и резервного копирования",
    "маршрут доставки груза через северный терминал",
    "требования к оформлению пояснительной записки проекта",
    "ремонт освещения в производственном цехе и замена кабеля",
    "анализ расхода электроэнергии за зимний квартал",
    "правила хранения образцов в архиве лаборатории",
]

VOCAB = [
    "система", "данные", "индекс", "поиск", "документ", "страница", "фрагмент", "таблица",
    "отчёт", "журнал", "проверка", "испытание", "датчик", "насос", "давление", "температура",
    "стенд", "результат", "параметр", "настройка", "база", "запрос", "модель", "вектор",
    "память", "процесс", "поток", "очередь", "файл", "папка", "архив", "образец",
    "маршрут", "доставка", "терминал", "склад", "партия", "комплект", "сборка", "контроль",
    "кабель", "питание", "освещение", "щиток", "ремонт", "замена", "прокладка", "муфта",
    "график", "квартал", "расход", "энергия", "баланс", "схема", "узел", "связь",
    "категория", "заметка", "раздел", "глава", "выдержка", "источник", "ссылка", "версия",
    "обновление", "миграция", "блокировка", "запись", "чтение", "сессия", "клиент", "окно",
    "лаборатория", "инженер", "оператор", "мастер", "техник", "смены", "вахта", "обход",
    "прибор", "шкала", "указатель", "показание", "точность", "порог", "оценка", "методика",
    "корпус", "участок", "линия", "контур", "режим", "нагрузка", "задержка", "скорость",
    "матрица", "массив", "буфер", "стратегия", "протокол", "регламент", "инструкция", "план",
    "проект", "задача", "этап", "выпуск", "проверка", "сверка", "статус", "ошибка",
]


def stats_ms(samples):
    if not samples:
        return dict(count=0, median_ms=None, p95_ms=None, max_ms=None)
    p95 = (
        samples[0]
        if len(samples) == 1
        else quantiles(samples, n=100, method="inclusive")[94]
    )
    return dict(
        count=len(samples),
        median_ms=round(median(samples), 3),
        p95_ms=round(p95, 3),
        max_ms=round(max(samples), 3),
    )


def make_text_pool(seed=42):
    rng = np.random.default_rng(seed)
    short_pool = []
    for i in range(64):
        words = rng.choice(VOCAB, size=95)
        short_pool.append(f"Запись {i}. " + " ".join(words) + ".")
    # Long pool: ~380 Russian words -> ~650-750 E5 tokens (> 512, 2 windows).
    long_pool = []
    for i in range(16):
        words = rng.choice(VOCAB, size=380)
        long_pool.append(f"Длинный протокол {i}. " + " ".join(words) + ".")
    return short_pool, long_pool


def build_synthetic_db(
    db_path,
    n_fragments,
    *,
    long_ratio=0.05,
    include_windows=True,
    model_key="e5-small-int8:614241f622f53c4eeff9890bdc4f31cfecc418b3:mean-v1",
    dim=384,
    seed=42,
    frags_per_doc=5,
):
    """Create a valid Memora SQLite database with synthetic normalized float32 vectors."""
    db_path = Path(db_path)
    if db_path.exists():
        db_path.unlink()

    short_pool, long_pool = make_text_pool(seed)
    rng = np.random.default_rng(seed)
    n_long_target = int(round(n_fragments * long_ratio))
    # Spread long fragments deterministically across the corpus.
    long_indices = set()
    if n_long_target > 0:
        step = n_fragments / n_long_target
        long_indices = {int(i * step) for i in range(n_long_target)}

    with Library(db_path) as lib:
        db = lib.db
        db.execute("PRAGMA synchronous=OFF")
        db.execute("PRAGMA temp_store=MEMORY")
        db.execute("""
            CREATE TABLE IF NOT EXISTS embeddings(
                model TEXT, fragment_id INTEGER REFERENCES fragments(id) ON DELETE CASCADE,
                dim INTEGER NOT NULL, vector BLOB NOT NULL CHECK(length(vector)=4*dim),
                PRIMARY KEY(model,fragment_id))
        """)
        db.execute("CREATE INDEX IF NOT EXISTS embedding_fragment ON embeddings(fragment_id)")
        if include_windows:
            db.execute("""CREATE TABLE IF NOT EXISTS search_window_cache(
                model TEXT, fragment_id INTEGER, revision TEXT, windows BLOB,
                PRIMARY KEY(model,fragment_id,revision),
                FOREIGN KEY(model,fragment_id) REFERENCES embeddings(model,fragment_id) ON DELETE CASCADE
            ) WITHOUT ROWID""")

        n_docs = (n_fragments + frags_per_doc - 1) // frags_per_doc
        doc_ids = [f"doc_{i:07d}" for i in range(n_docs)]
        doc_titles = [f"Материал {i:07d} {VOCAB[i % len(VOCAB)]}" for i in range(n_docs)]

        batch_size = 5000
        # Insert materials in batches.
        for d_start in range(0, n_docs, batch_size):
            d_end = min(n_docs, d_start + batch_size)
            with db:
                db.executemany(
                    "INSERT INTO materials(id,title,kind,path,path_key,note,encoding,status,empty_pages) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",
                    [
                        (doc_ids[d], doc_titles[d], "note", None, None, None, None, "ready", "[]")
                        for d in range(d_start, d_end)
                    ],
                )

        # Insert fragments, lex, embeddings, and optional search_window_cache in batches.
        long_actual = 0
        for f_start in range(0, n_fragments, batch_size):
            f_end = min(n_fragments, f_start + batch_size)
            count = f_end - f_start
            vecs = rng.standard_normal((count, dim), dtype=np.float32)
            vecs /= np.linalg.norm(vecs, axis=1, keepdims=True)
            vecs = vecs.astype("<f4", copy=False)

            frag_rows = []
            lex_rows = []
            emb_rows = []
            win_rows = []

            for local_i, global_i in enumerate(range(f_start, f_end)):
                fid = global_i + 1
                doc_idx = global_i // frags_per_doc
                ordinal = global_i % frags_per_doc
                is_long = global_i in long_indices
                if is_long:
                    body = f"#{fid} " + long_pool[global_i % len(long_pool)]
                    long_actual += 1
                else:
                    body = f"#{fid} " + short_pool[global_i % len(short_pool)]
                title = doc_titles[doc_idx]
                frag_rows.append((fid, doc_ids[doc_idx], ordinal, None, 0, len(body), body))
                lex_rows.append((fid, normalize(title), normalize(body)))
                emb_rows.append((model_key, fid, dim, vecs[local_i].tobytes()))
                if include_windows:
                    if is_long:
                        w = rng.standard_normal((2, dim), dtype=np.float32)
                        w /= np.linalg.norm(w, axis=1, keepdims=True)
                        win_blob = w.astype("<f4", copy=False).tobytes()
                    else:
                        win_blob = None
                    win_rows.append((model_key, fid, WINDOW_REVISION, win_blob))

            with db:
                db.executemany(
                    "INSERT INTO fragments(id,material_id,ordinal,page,start,stop,body) VALUES (?,?,?,?,?,?,?)",
                    frag_rows,
                )
                db.executemany(
                    "INSERT INTO lex(rowid,title,body) VALUES (?,?,?)",
                    lex_rows,
                )
                db.executemany(
                    "INSERT INTO embeddings(model,fragment_id,dim,vector) VALUES (?,?,?,?)",
                    emb_rows,
                )
                if include_windows:
                    db.executemany(
                        "INSERT INTO search_window_cache(model,fragment_id,revision,windows) VALUES (?,?,?,?)",
                        win_rows,
                    )

        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        db.execute("PRAGMA synchronous=FULL")

    return dict(
        documents=n_docs,
        fragments=n_fragments,
        long_fragments=long_actual,
        db_bytes=db_path.stat().st_size,
    )


def worker_bench_scale(db_path):
    """Run isolated scale benchmark in a fresh process for clean peak_wset."""
    sys.addaudithook(offline)
    proc = psutil.Process()
    rss_start_mib = round(proc.memory_info().rss / 2**20, 1)

    t0 = perf_counter()
    encoder = Encoder("small-int8")
    model_load_s = round(perf_counter() - t0, 3)
    rss_after_model_mib = round(proc.memory_info().rss / 2**20, 1)

    with Library(db_path) as lib:
        retrieval = Retrieval(lib, encoder)

        t0 = perf_counter()
        retrieval.sync()
        load_matrix_ms = round((perf_counter() - t0) * 1000, 3)

        idx = retrieval.index
        ids_bytes = int(idx.ids.nbytes)
        matrix_bytes = int(idx.matrix.nbytes)
        starts_bytes = int(idx.starts.nbytes) if idx.starts is not None else 0
        index_total_bytes = ids_bytes + matrix_bytes + starts_bytes
        rss_after_load_mib = round(proc.memory_info().rss / 2**20, 1)

        # Warmup
        retrieval.search(QUERIES[0], mode="semantic", limit=5)
        if len(idx.ids) <= 100000:
            retrieval.search(QUERIES[0], mode="hybrid", limit=5)
            lib.search(QUERIES[0], limit=5)

        # Stage-by-stage breakdown (5 repeats x 10 queries = 50 samples)
        encode_s, matmul_s, reduceat_s, argsort_s, idx_search_s, sqlite_s = (
            [], [], [], [], [], []
        )
        for _ in range(5):
            for q in QUERIES:
                t = perf_counter()
                vec = encoder.encode([q], query=True)[0]
                encode_s.append((perf_counter() - t) * 1000)

                q_arr = np.asarray(vec, dtype=np.float32)
                t = perf_counter()
                scores = idx.matrix @ q_arr
                matmul_s.append((perf_counter() - t) * 1000)

                if idx.starts is not None:
                    t = perf_counter()
                    scores = np.maximum.reduceat(scores, idx.starts)
                    reduceat_s.append((perf_counter() - t) * 1000)
                else:
                    reduceat_s.append(0.0)

                t = perf_counter()
                order = np.argsort(-scores, kind="stable")[:50]
                argsort_s.append((perf_counter() - t) * 1000)

                t = perf_counter()
                ranked = idx.search(vec, 50)
                idx_search_s.append((perf_counter() - t) * 1000)

                keys = [fid for fid, _ in ranked]
                t = perf_counter()
                rows = lib.db.execute(
                    f"SELECT m.id,m.title,m.kind,m.status,f.id AS fragment_id,f.page,f.body AS excerpt "
                    f"FROM fragments f JOIN available m ON m.id=f.material_id "
                    f"WHERE f.id IN ({','.join('?' for _ in keys)})",
                    keys,
                )
                by_id = {r["fragment_id"]: dict(r) for r in rows}
                lib.group((dict(by_id[k], score=s) for k, s in ranked if k in by_id), 5)
                sqlite_s.append((perf_counter() - t) * 1000)

        # Full end-to-end calls in separate loops (5 repeats x 10 queries = 50 samples)
        # so heavy synthetic FTS5 (small vocabulary matching most rows) does not perturb semantic timings.
        full_sem, full_hyb, full_fts = [], [], []
        for _ in range(5):
            for q in QUERIES:
                t = perf_counter()
                retrieval.search(q, mode="semantic", limit=5)
                full_sem.append((perf_counter() - t) * 1000)

        if len(idx.ids) <= 100000:
            for _ in range(5):
                for q in QUERIES:
                    t = perf_counter()
                    retrieval.search(q, mode="hybrid", limit=5)
                    full_hyb.append((perf_counter() - t) * 1000)
            for _ in range(5):
                for q in QUERIES:
                    t = perf_counter()
                    lib.search(q, limit=5)
                    full_fts.append((perf_counter() - t) * 1000)

        # Check argpartition vs argsort cost on same matrix (diagnostic)
        q_arr = np.asarray(encoder.encode([QUERIES[0]], query=True)[0], dtype=np.float32)
        scores = idx.matrix @ q_arr
        if idx.starts is not None:
            scores = np.maximum.reduceat(scores, idx.starts)
        argpart_s = []
        for _ in range(20):
            t = perf_counter()
            k = min(50, len(scores))
            part = np.argpartition(-scores, k - 1)[:k]
            part = part[np.argsort(-scores[part], kind="stable")]
            argpart_s.append((perf_counter() - t) * 1000)

        mi = proc.memory_info()
        return dict(
            fragments=int(len(idx.ids)),
            window_vectors=int(len(idx.matrix)),
            db_bytes=Path(db_path).stat().st_size,
            index_bytes=dict(
                ids=ids_bytes,
                matrix=matrix_bytes,
                starts=starts_bytes,
                total=index_total_bytes,
                total_mib=round(index_total_bytes / 2**20, 2),
            ),
            model_load_s=model_load_s,
            load_matrix_ms=load_matrix_ms,
            stages=dict(
                encode=stats_ms(encode_s),
                matmul=stats_ms(matmul_s),
                reduceat=stats_ms(reduceat_s),
                argsort_50=stats_ms(argsort_s),
                argpartition_50_diag=stats_ms(argpart_s),
                index_search=stats_ms(idx_search_s),
                sqlite_fetch_and_group=stats_ms(sqlite_s),
            ),
            full_search=dict(
                semantic=stats_ms(full_sem),
                hybrid=stats_ms(full_hyb),
                fts5=stats_ms(full_fts),
            ),
            memory_mib=dict(
                rss_start=rss_start_mib,
                rss_after_model=rss_after_model_mib,
                rss_after_load=rss_after_load_mib,
                rss_end=round(mi.rss / 2**20, 1),
                peak_wset=round(mi.peak_wset / 2**20, 1),
            ),
        )


def worker_bench_bg(db_path, n_jobs=12):
    """Measure search latency during live background import on a populated DB."""
    sys.addaudithook(offline)
    from memora.worker import Worker

    proc = psutil.Process()
    encoder = Encoder("small-int8")

    with TemporaryDirectory() as jobs_dir:
        jobs_root = Path(jobs_dir)
        jobs = []
        base_sentence = (
            "Инженерная группа проверила состояние датчиков давления, "
            "температуры и расхода в контуре охлаждения стенда. "
        )
        for i in range(n_jobs):
            p = jobs_root / f"Фоновый_документ_{i:02d}.txt"
            p.write_text((f"Партия {i}. " + base_sentence) * 180, encoding="utf-8")
            jobs.append(str(p))

        with Library(db_path) as lib:
            worker = Worker(lib)
            worker.encoder = encoder
            # Warmup & build initial matrix
            t0 = perf_counter()
            worker.dispatch("search", {"query": QUERIES[0], "mode": "semantic"})
            first_ms = round((perf_counter() - t0) * 1000, 3)

            # Idle baseline (5 x 10)
            idle_samples = []
            for _ in range(5):
                for q in QUERIES:
                    t = perf_counter()
                    worker.dispatch("search", {"query": q, "mode": "semantic"})
                    idle_samples.append((perf_counter() - t) * 1000)

            # Start background import
            worker.dispatch("enqueue", {"paths": jobs})
            bg = worker.background
            t_bg_start = monotonic()
            bg.start()
            all_busy, steady_busy, sync_busy = [], [], []
            active_hits = 0
            try:
                while not bg.current:
                    if monotonic() - t_bg_start > 30 or not worker.dispatch("status", {})["pending"]:
                        raise RuntimeError("Background import did not become active")
                    sleep(0.005)

                for _ in range(5):
                    for q in QUERIES:
                        is_active = bool(bg.current or worker.dispatch("status", {})["pending"])
                        if is_active:
                            active_hits += 1
                        ver_before = worker.retrieval.version
                        stamp_before = worker.retrieval.stamp()
                        t = perf_counter()
                        worker.dispatch("search", {"query": q, "mode": "semantic"})
                        elapsed_ms = (perf_counter() - t) * 1000
                        ver_after = worker.retrieval.version
                        all_busy.append(elapsed_ms)
                        if ver_before != stamp_before or ver_after != ver_before:
                            sync_busy.append(elapsed_ms)
                        else:
                            steady_busy.append(elapsed_ms)

                while worker.dispatch("status", {})["pending"] or bg.current:
                    if monotonic() - t_bg_start > 300:
                        raise RuntimeError("Background import timed out")
                    sleep(0.05)
                queue_s = round(monotonic() - t_bg_start, 3)
                errors = list(bg.errors)
            finally:
                bg.close()
                bg.thread.join(timeout=5)

    mi = proc.memory_info()
    return dict(
        fragments_initial=int(len(worker.retrieval.index.ids)),
        first_search_ms=first_ms,
        jobs_enqueued=n_jobs,
        active_during_samples=active_hits,
        queue_total_s=queue_s,
        bg_errors=errors,
        idle=stats_ms(idle_samples),
        during_import_all=stats_ms(all_busy),
        during_import_no_rebuild=stats_ms(steady_busy),
        during_import_with_rebuild=stats_ms(sync_busy),
        peak_wset_mib=round(mi.peak_wset / 2**20, 1),
    )


def worker_bench_migration(n_fragments, long_ratio):
    """Measure v0.5.0 -> v0.5.1 window migration time and write-lock duration."""
    sys.addaudithook(offline)
    encoder = Encoder("small-int8")
    proc = psutil.Process()

    with TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "old_v050.sqlite3"
        meta = build_synthetic_db(
            db_path,
            n_fragments,
            long_ratio=long_ratio,
            include_windows=False,
            model_key=encoder.key,
            dim=encoder.dim,
        )
        db_bytes_before = meta["db_bytes"]

        # Verify actual count of >512-token fragments in the built DB (sample check)
        writer_default = dict(ok=None, wait_ms=None, error=None)
        writer_long = dict(ok=None, wait_ms=None, error=None)
        started = threading.Event()

        def try_default_writer():
            started.wait(timeout=10)
            sleep(0.08)
            t0 = perf_counter()
            try:
                with Library(db_path) as lib2:
                    lib2.add_note("Параллельная заметка во время миграции окон.")
                writer_default["ok"] = True
            except Exception as exc:
                writer_default["ok"] = False
                writer_default["error"] = f"{type(exc).__name__}: {exc}"
            writer_default["wait_ms"] = round((perf_counter() - t0) * 1000, 1)

        def try_lock_probe():
            started.wait(timeout=10)
            sleep(0.05)
            t0 = perf_counter()
            conn = sqlite3.connect(db_path, timeout=600.0)
            try:
                conn.execute("BEGIN IMMEDIATE")
                writer_long["wait_ms"] = round((perf_counter() - t0) * 1000, 1)
                conn.execute("ROLLBACK")
                writer_long["ok"] = True
            except Exception as exc:
                writer_long["ok"] = False
                writer_long["error"] = f"{type(exc).__name__}: {exc}"
                writer_long["wait_ms"] = round((perf_counter() - t0) * 1000, 1)
            finally:
                conn.close()

        t_def = threading.Thread(target=try_default_writer, daemon=True)
        t_lock = threading.Thread(target=try_lock_probe, daemon=True)
        t_def.start()
        t_lock.start()

        with Library(db_path) as lib:
            retrieval = Retrieval(lib, encoder, window_search=True)
            started.set()
            t0 = perf_counter()
            retrieval.search(QUERIES[0], mode="semantic", limit=5)
            first_search_s = round(perf_counter() - t0, 3)

            t_def.join(timeout=600)
            t_lock.join(timeout=600)

            cached_rows = lib.db.execute("SELECT COUNT(*) FROM search_window_cache").fetchone()[0]
            multi_window_rows = lib.db.execute(
                "SELECT COUNT(*) FROM search_window_cache WHERE windows IS NOT NULL"
            ).fetchone()[0]
            lib.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")

        db_bytes_after = db_path.stat().st_size

        # Second open: confirm migration is one-time and matrix loads fast.
        with Library(db_path) as lib:
            retrieval2 = Retrieval(lib, encoder, window_search=True)
            t0 = perf_counter()
            retrieval2.search(QUERIES[0], mode="semantic", limit=5)
            second_open_search_ms = round((perf_counter() - t0) * 1000, 3)

        mi = proc.memory_info()
        return dict(
            fragments=n_fragments,
            long_ratio=long_ratio,
            cached_rows=cached_rows,
            multi_window_rows=multi_window_rows,
            first_search_s=first_search_s,
            second_open_search_ms=second_open_search_ms,
            writer_default_5s=writer_default,
            write_lock_probe=writer_long,
            db_bytes_before=db_bytes_before,
            db_bytes_after=db_bytes_after,
            db_growth_bytes=db_bytes_after - db_bytes_before,
            db_growth_kib=round((db_bytes_after - db_bytes_before) / 1024, 1),
            peak_wset_mib=round(mi.peak_wset / 2**20, 1),
        )


def worker_bench_candidates():
    """Check max(50, limit) candidate cap on 60-page and 100-page homogeneous PDFs."""
    sys.addaudithook(offline)
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from benchmark.corpus import render
    from benchmark.evaluate import populate

    pdfmetrics.registerFont(
        TTFont("Body", str(Path(os.environ["WINDIR"]) / "Fonts" / "arial.ttf"))
    )
    encoder = Encoder("small-int8")
    query = "В каком месте измеряли осадку судна?"
    fact = "Для проверки осадки судна выбрали створ у мельницы."

    related_notes = [
        ("Регламент промера осадки", "Перед выходом из гавани проверяют осадку судна по кормовой и носовой маркам у причала."),
        ("Лоция речного створа", "На участке у старой мельницы глубины измеряют ручным лотом при снижении уровня воды."),
        ("Инструкция вахтенного", "Показания осадки судна и отметки шкалы заносят в вахтенный журнал перед отходом."),
        ("Запись о проходе мели", "При малом запасе воды под килем капитан запрашивает свежую сводку по осадке судна."),
    ]

    scenarios = []
    for n_pages in (60, 100):
        target_page = n_pages // 2
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            db_path = folder / f"cand_{n_pages}.sqlite3"
            pages = [
                f"Лист {i}. Во время обхода вахтенный записал положение указателя осадки судна на шкале."
                for i in range(1, n_pages + 1)
            ]
            pages[target_page - 1] += " " + fact
            pdf_path = folder / f"Судовой журнал {n_pages}.pdf"
            render(dict(title=pdf_path.stem, pages=pages), pdf_path)

            with Library(db_path) as lib:
                populate(lib)
                pdf_id = lib.add_file(pdf_path)["id"]
                note_ids = [lib.add_note(body, title=title)["id"] for title, body in related_notes]
                retrieval = Retrieval(lib, encoder)
                retrieval.sync()

                sem_hits = retrieval.search(query, mode="semantic", limit=5)
                hyb_hits = retrieval.search(query, mode="hybrid", limit=5)
                fts_hits = lib.search(query, limit=5)

                vec = encoder.encode([query], query=True)[0]
                top50 = retrieval.index.search(vec, 50)
                full_ranked = retrieval.index.search(vec, len(retrieval.index.ids))

                # Map fragment_id -> material_id
                frag_to_mat = dict(
                    lib.db.execute("SELECT id, material_id FROM fragments").fetchall()
                )
                top50_from_pdf = sum(1 for fid, _ in top50 if frag_to_mat.get(fid) == pdf_id)

                # Depth k needed to collect 1..5 unique documents
                seen = []
                depth_for_unique = {}
                for pos, (fid, score) in enumerate(full_ranked, 1):
                    mid = frag_to_mat.get(fid)
                    if mid not in seen:
                        seen.append(mid)
                        depth_for_unique[str(len(seen))] = dict(
                            rank=pos,
                            material_id=mid,
                            is_pdf=(mid == pdf_id),
                            is_related_note=(mid in note_ids),
                            score=round(score, 4),
                        )
                    if len(seen) >= 5:
                        break

                scenarios.append(
                    dict(
                        pdf_pages=n_pages,
                        target_page=target_page,
                        total_fragments=len(retrieval.index.ids),
                        top50_candidates_from_pdf=top50_from_pdf,
                        semantic_returned_docs=len(sem_hits),
                        semantic_first_page=sem_hits[0]["page"] if sem_hits else None,
                        hybrid_returned_docs=len(hyb_hits),
                        fts5_returned_docs=len(fts_hits),
                        depth_for_unique_docs=depth_for_unique,
                    )
                )
    return dict(query=query, scenarios=scenarios)


def run_subprocess(args_list):
    cmd = [sys.executable, "-m", "benchmark.load_scale"] + args_list
    res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8")
    if res.returncode != 0:
        raise RuntimeError(f"Subprocess failed ({res.returncode}): {res.stderr}\n{res.stdout}")
    # Last non-empty line is JSON payload
    lines = [ln for ln in res.stdout.splitlines() if ln.strip()]
    return json.loads(lines[-1])


def run_all(stages, sizes, bg_sizes, mig_specs, report_path=REPORT_PATH):
    vm = psutil.virtual_memory()
    report = {}
    if report_path.exists():
        try:
            report = json.loads(report_path.read_text(encoding="utf-8"))
        except Exception:
            report = {}

    report["environment"] = dict(
        python=platform.python_version(),
        cpu=platform.processor(),
        cores_physical=psutil.cpu_count(logical=False),
        cores_logical=psutil.cpu_count(logical=True),
        platform=platform.platform(),
        ram_total_gib=round(vm.total / 2**30, 2),
        ram_avail_at_start_gib=round(vm.available / 2**30, 2),
        window_revision=WINDOW_REVISION,
        model="small-int8",
    )

    if "scale" in stages:
        scale_results = report.get("scale", {})
        for n in sizes:
            avail_gib = psutil.virtual_memory().available / 2**30
            print(f"[scale] N={n} (avail RAM: {avail_gib:.2f} GiB)...", flush=True)
            with TemporaryDirectory() as tmp:
                db_path = Path(tmp) / f"scale_{n}.sqlite3"
                t0 = perf_counter()
                meta = build_synthetic_db(db_path, n, long_ratio=0.05)
                build_s = round(perf_counter() - t0, 2)
                gc.collect()
                try:
                    res = run_subprocess(["--worker", "bench_scale", "--db", str(db_path)])
                    res["synthetic_build_s"] = build_s
                    res["documents"] = meta["documents"]
                    res["long_fragments"] = meta["long_fragments"]
                    scale_results[str(n)] = res
                    print(
                        f"  -> load={res['load_matrix_ms']}ms, "
                        f"sem_med/p95={res['full_search']['semantic']['median_ms']}/{res['full_search']['semantic']['p95_ms']}ms, "
                        f"peak={res['memory_mib']['peak_wset']}MiB",
                        flush=True,
                    )
                except Exception as exc:
                    scale_results[str(n)] = dict(error=str(exc), avail_gib=round(avail_gib, 2))
                    print(f"  -> ERROR: {exc}", flush=True)
        report["scale"] = scale_results

    if "bg" in stages:
        bg_results = report.get("background_load", {})
        for n in bg_sizes:
            print(f"[bg] N={n}...", flush=True)
            with TemporaryDirectory() as tmp:
                db_path = Path(tmp) / f"bg_{n}.sqlite3"
                build_synthetic_db(db_path, n, long_ratio=0.05)
                gc.collect()
                res = run_subprocess(["--worker", "bench_bg", "--db", str(db_path), "--jobs", "12"])
                bg_results[str(n)] = res
                print(
                    f"  -> idle p95={res['idle']['p95_ms']}ms, "
                    f"busy_all p95={res['during_import_all']['p95_ms']}ms "
                    f"(no_rebuild={res['during_import_no_rebuild']['p95_ms']}ms, "
                    f"with_rebuild={res['during_import_with_rebuild']['p95_ms']}ms), "
                    f"peak={res['peak_wset_mib']}MiB",
                    flush=True,
                )
        report["background_load"] = bg_results

    if "migration" in stages:
        mig_results = report.get("migration", {})
        for n, ratio in mig_specs:
            key = f"{n}_long{int(round(ratio * 100))}pct"
            print(f"[migration] {key}...", flush=True)
            res = run_subprocess(
                ["--worker", "bench_migration", "--n", str(n), "--long-ratio", str(ratio)]
            )
            mig_results[key] = res
            print(
                f"  -> first_search={res['first_search_s']}s, "
                f"lock_wait={res['write_lock_probe']['wait_ms']}ms, "
                f"default_writer_ok={res['writer_default_5s']['ok']} ({res['writer_default_5s']['wait_ms']}ms), "
                f"growth=+{res['db_growth_kib']}KiB",
                flush=True,
            )
        report["migration"] = mig_results

    if "candidates" in stages:
        print("[candidates] 60p and 100p PDF...", flush=True)
        res = run_subprocess(["--worker", "bench_candidates"])
        report["candidates_limit"] = res
        for sc in res["scenarios"]:
            print(
                f"  -> {sc['pdf_pages']}p PDF: top50_from_pdf={sc['top50_candidates_from_pdf']}/50, "
                f"sem_docs={sc['semantic_returned_docs']}, hyb_docs={sc['hybrid_returned_docs']}, "
                f"fts_docs={sc['fts5_returned_docs']}",
                flush=True,
            )

    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Saved report to {report_path}", flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--worker", choices=["bench_scale", "bench_bg", "bench_migration", "bench_candidates"])
    parser.add_argument("--db", type=str)
    parser.add_argument("--n", type=int)
    parser.add_argument("--long-ratio", type=float, default=0.05)
    parser.add_argument("--jobs", type=int, default=12)
    parser.add_argument("--stages", nargs="+", default=["scale", "bg", "migration", "candidates"])
    parser.add_argument("--sizes", nargs="+", type=int, default=[1000, 10000, 100000])
    parser.add_argument("--bg-sizes", nargs="+", type=int, default=[10000])
    parser.add_argument(
        "--mig-specs",
        nargs="+",
        default=["1000:0.0", "1000:0.05", "10000:0.0", "10000:0.01"],
    )
    parser.add_argument("--out", type=str, default=str(REPORT_PATH))
    args = parser.parse_args()

    if args.worker == "bench_scale":
        print(json.dumps(worker_bench_scale(args.db), ensure_ascii=False))
        return
    if args.worker == "bench_bg":
        print(json.dumps(worker_bench_bg(args.db, n_jobs=args.jobs), ensure_ascii=False))
        return
    if args.worker == "bench_migration":
        print(json.dumps(worker_bench_migration(args.n, args.long_ratio), ensure_ascii=False))
        return
    if args.worker == "bench_candidates":
        print(json.dumps(worker_bench_candidates(), ensure_ascii=False))
        return

    mig_specs = []
    for item in args.mig_specs:
        n_str, r_str = item.split(":")
        mig_specs.append((int(n_str), float(r_str)))
    run_all(args.stages, args.sizes, args.bg_sizes, mig_specs, Path(args.out))


if __name__ == "__main__":
    main()

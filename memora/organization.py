"""Local topic prototypes and passage-to-passage recommendations."""
import re
from collections import Counter

from .content import InputError, embedding_text, normalize

TOPICS = {
    "tech": ("Технологии", "Программирование, базы данных, серверы, резервное копирование, сетевое оборудование, разработка приложений, Python, SQL, компьютерные сети и алгоритмы."),
    "science": ("Наука и учёба", "Исследование, математика, теория графов, вершины и рёбра, ориентированные графы, узлы, связи, научный эксперимент, астрономия, телескоп, лекции и диплом."),
    "design": ("Дизайн", "Дизайн интерфейса, макет сайта, типографика, шрифты, цветовая палитра, прототип в Figma, печать плакатов."),
    "culture": ("Искусство и культура", "Театр, актёры и репетиции спектакля, музейная выставка, архивные документы, искусство и фотография."),
    "sport": ("Спорт и отдых", "Спортивные соревнования, шахматный турнир, коньки на льду, велосипед, поход с палатками, тренировка."),
    "nature": ("Природа", "Растения и животные, птицы и гнёзда, наблюдения за природой, сад, рассада и теплица."),
    "craft": ("Ремесло", "Столярная мастерская, обработка древесины, гончарное дело, глина и керамика, ткань, шитьё и вышивка."),
    "food": ("Кулинария", "Рецепт блюда, продукты, приготовление еды, выпечка хлеба, тесто, мука и закваска."),
    "finance": ("Финансы", "Личные финансы, расходы и доходы, бюджет, бухгалтерия, платежи, счета и налоги."),
    "travel": ("Путешествия и транспорт", "Путешествие, билеты, маршрут поездки, гостиница, расписание транспорта, рейс речного судна и причал."),
}
REVISION = "topics-1:"


def initialize(db):
    with db:
        db.executemany("""INSERT INTO categories(id, original) VALUES(?,?)
            ON CONFLICT(id) DO UPDATE SET original=excluded.original
            WHERE original!=excluded.original""", [(k, v[0]) for k, v in TOPICS.items()])


def rename(db, key, name):
    name = " ".join(name.split())
    with db:
        db.execute("BEGIN IMMEDIATE")
        taken = {v.casefold() for k, v in db.execute(
            "SELECT id,coalesce(custom,original) FROM categories") if k != key}
        if (key not in TOPICS or not 1 <= len(name) <= 48 or
                name.casefold() in taken | {"без категории", "все категории"}):
            raise InputError("invalid_category")
        db.execute("UPDATE categories SET custom=nullif(?,original) WHERE id=?", (name, key))
    return name


def terms(text):
    return {w[:5] for w in re.findall(r"[а-яa-z]{5,}", normalize(text))}


def passages(rows):
    # Repeated page headings and page counters otherwise dominate short PDFs.
    headers = Counter()
    pages = {}
    for row in rows:
        i, body, _, page = row[:4]
        if page and page not in pages:
            text = re.sub(r"^\s*\d+\s*/\s*\d+\s*\n", "", body)
            pages[page] = (i, text)
            headers[text.partition("\n")[0]] += 1
    cleaned = {}
    for i, text in pages.values():
        head, _, tail = text.partition("\n")
        if headers[head] >= 2 and len(head) <= 120 and tail.strip():
            text = tail
        cleaned[i] = text
    return cleaned


def classify(vectors, prototypes, text):
    import numpy as np
    tokens = terms(text)
    similarity = np.asarray(vectors) @ prototypes.T
    scores = similarity.reshape(len(vectors), len(TOPICS), -1).max(axis=2).mean(axis=0)
    boosts = [min(2, len(tokens & terms(example))) for _, example in TOPICS.values()]
    rank = scores + 0.035 * np.array(boosts)
    first, second = np.argsort(-rank)[:2]
    score = float(scores[first])
    confident = score >= 0.77 and rank[first] - rank[second] >= 0.009
    return list(TOPICS)[first] if confident else None, score


def analyze(lib, background):
    """Compute outside write transactions. First fragment is a unique document version."""
    db = lib.db
    if not db.execute("SELECT 1 FROM fragments LIMIT 1").fetchone():
        return
    model = background.encoder()
    if not model:
        return
    import numpy as np
    from .semantic import Retrieval, encode_for_index, store_windows
    rev = REVISION + model.key
    pending = db.execute("""SELECT a.id FROM available a
        LEFT JOIN assignments x ON x.material=a.id AND x.revision=?
        WHERE x.material IS NULL AND EXISTS(SELECT 1 FROM fragments WHERE material_id=a.id)
        ORDER BY a.created_at DESC""", (rev,)).fetchall()
    if not pending:
        return
    Retrieval(lib, model)
    if background.prototypes is None:
        examples = []
        for title, description in TOPICS.values():
            parts = description.split(", ")
            examples.extend([description, title + ". " + ", ".join(parts[:len(parts)//2]),
                             ", ".join(parts[len(parts)//2:])])
        background.prototypes = model.encode(examples, query=True)
    for (mid,) in pending:
        background.check()
        rows = db.execute("""SELECT f.id,f.body,e.vector,f.page,f.section FROM fragments f
            LEFT JOIN embeddings e ON e.fragment_id=f.id AND e.model=?
            WHERE f.material_id=? ORDER BY ordinal""", (model.key, mid)).fetchall()
        if not rows:
            continue
        vectors = {i: np.frombuffer(blob, "<f4") for i, _, blob, _, _ in rows if blob}
        missing = [(i, embedding_text(text, section)) for i, text, blob, _, section in rows if not blob]
        windows = {}
        for start in range(0, len(missing), 8):
            background.check()
            ids, texts = zip(*missing[start:start+8])
            means, blobs = encode_for_index(model, texts)
            vectors.update(zip(ids, means))
            windows.update(zip(ids, blobs))
        clean = passages(rows)
        changed = [(i, clean[i]) for i, body, _, _, _ in rows if i in clean and clean[i] != body]
        extras = {}
        for start in range(0, len(changed), 8):
            background.check()
            ids, texts = zip(*changed[start:start+8])
            extras.update(zip(ids, model.encode(texts)))
        docs = [
            (extras.get(i, vectors[i]), embedding_text(clean.get(i, body), section))
            for i, body, _, _, section in rows
        ]
        useful = [(v, t) for v, t in docs if len(t) >= 30] or docs
        key, score = classify([v for v, _ in useful], background.prototypes,
                              " ".join(t for _, t in useful))
        with db:
            db.execute("BEGIN IMMEDIATE")
            if not lib.fragment(rows[0][0]):
                continue
            db.executemany("INSERT OR IGNORE INTO embeddings VALUES(?,?,?,?)",
                           [(model.key, i, model.dim, vectors[i].tobytes()) for i, _ in missing])
            store_windows(db, model.key, windows.items())
            db.executemany("INSERT OR REPLACE INTO embeddings VALUES(?,?,?,?)",
                           [(rev, i, model.dim, v.tobytes()) for i, v in extras.items()])
            db.execute("INSERT OR REPLACE INTO assignments VALUES(?,?,?,?,?)",
                       (mid, rows[0][0], key, score, rev))
        yield mid


def related(lib, model, mid):
    import numpy as np
    from .semantic import Retrieval
    Retrieval(lib, model)
    sql = """SELECT a.id,a.title,a.kind,a.status,f.page,f.section,f.body,coalesce(clean.vector,e.vector) AS vector
        FROM available a JOIN fragments f ON f.material_id=a.id
        JOIN embeddings e ON e.fragment_id=f.id AND e.model=? AND e.dim=?
        LEFT JOIN embeddings clean ON clean.fragment_id=f.id AND clean.model=?
        WHERE a.id {op} ? ORDER BY f.id"""
    params = (model.key, model.dim, REVISION + model.key, mid)
    source = lib.db.execute(sql.format(op="="), params).fetchall()
    if not source:
        return dict(hits=[], warning="pending" if lib.db.execute(
            "SELECT 1 FROM fragments WHERE material_id=?", (mid,)).fetchone() else None)

    def excerpt(row):
        body = row["body"]
        if row["kind"] == "pdf":
            body = re.sub(r"^\s*\d+\s*/\s*\d+\s*\n", "", body)
            heading, _, tail = body.partition("\n")
            if tail.strip() and row["title"].endswith(heading):
                return tail
        return body or row["body"]

    def meaningful(row):
        return row["kind"] != "pdf" or row["page"] != 1 or len(row["body"].split()) >= 10

    source = [r for r in source if meaningful(r)] or source
    targets = lib.db.execute(sql.format(op="!="), params)

    def matrix(batch):
        return np.stack([np.frombuffer(r["vector"], "<f4") for r in batch])

    best = {}
    while rows := targets.fetchmany(512):
        batch = [r for r in rows if meaningful(r)]
        if not batch:
            continue
        candidates = matrix(batch)
        for pos in range(0, len(source), 128):
            block = source[pos:pos+128]
            scores = candidates @ matrix(block).T
            for row, values in zip(batch, scores):
                i = int(values.argmax())
                score = float(values[i])
                key = row["id"]
                if score < 0.85 or (key in best and best[key]["score"] >= score):
                    continue
                best[key] = dict(id=key, title=row["title"], kind=row["kind"],
                    status=row["status"], page=row["page"], section=row["section"],
                    excerpt=excerpt(row), origin=excerpt(block[i]),
                    origin_page=block[i]["page"], origin_section=block[i]["section"],
                    score=score)
        best = {r["id"]: r for r in sorted(best.values(), key=lambda r: -r["score"])[:3]}
    return dict(hits=list(best.values()))

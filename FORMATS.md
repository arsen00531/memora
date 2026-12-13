# Memora v0.6.0 · Архитектурная спецификация форматов Markdown и DOCX

**Статус:** архитектурная спецификация (агент 02) для реализации в ядре (агент 03), интерфейсе и оболочке (агент 04) и приёмки (агент 07).  
**Принципы:** 100% локальность на Windows x64, 0 новых внешних зависимостей (`requirements.txt`, `package.json`), полная обратная совместимость БД `0.5.3 → 0.6.0`, неизменность метрик `benchmark/dev.jsonl` и `benchmark/test.jsonl` на заметках, TXT и PDF.

---

## 1. Поддерживаемые расширения и `materials.kind`

Ввести единый реестр форматов в `memora/content.py`, используемый в `core.py` и `background.py` (заменяет хрупкое `path.suffix.lower()[1:]` и захардкоженное `(".pdf", ".txt")`):

```python
EXTENSION_KIND = {
    ".txt": "txt",
    ".pdf": "pdf",
    ".md": "md",
    ".markdown": "md",
    ".docx": "docx",
}
SUPPORTED_EXTENSIONS = frozenset(EXTENSION_KIND)
```

| Расширение (регистронезависимо) | `materials.kind` | Поведение |
|---|---|---|
| `.md`, `.markdown` | `"md"` | Принимается; оба расширения нормализуются в `"md"` |
| `.docx` | `"docx"` | Принимается (OOXML WordprocessingML) |
| `.txt` | `"txt"` | Без изменений |
| `.pdf` | `"pdf"` | Без изменений |
| `.doc`, `.docm`, `.dotx`, `.rtf`, `.odt`, `.mdx` и прочие | — | Явно отклоняются с `InputError("unsupported_format")` |

Полный набор значений `materials.kind` в v0.6.0: `"note" | "txt" | "pdf" | "md" | "docx"`.

---

## 2. Выбор парсеров и влияние на поставку PyInstaller / NSIS

| Формат | Вариант stdlib (выбран) | Внешние библиотеки (отклонены) | Обоснование |
|---|---|---|---|
| **DOCX** | `zipfile` + `xml.etree.ElementTree` (Python 3.12 stdlib, Expat) | `python-docx` + `lxml` | `lxml` тянет ~4–6 МиБ C-бинарников (`libxml2`/`libxslt`) и риски сборки PyInstaller; `python-docx` разделяет `paragraphs` и `tables` (теряя порядок без обхода XML) и не защищает от zip-bomb до распаковки. Прямой обход `w:body` в `ElementTree` естественно сохраняет порядок абзацев и таблиц, даёт полный контроль лимитов распаковки и +0 МиБ к установщику. |
| **Markdown** | Собственный линейный построчный парсер на Python stdlib (`re`, ~130 строк) | `markdown-it-py` + `mdurl` | Для индексации не нужен HTML-компилятор CommonMark. Линейный проход исключает ReDoS, даёт точный контроль над YAML frontmatter, fenced code blocks, стеком разделов и очисткой inline-разметки. +0 МиБ к установщику. |
| **UI-рендер MD/DOCX** | Безопасный React-компонент `ui/DocumentView.tsx` на JSX-узлах | `marked`/`markdown-it` + `dangerouslySetInnerHTML` | Полное исключение XSS на уровне React без DOMPurify и внешних пакетов. |

**Влияние на сборку:** `requirements.txt`, `package.json` и `tools/engine.ps1` **не требуют новых зависимостей**; размер `engine.exe` и NSIS-установщика практически не меняется (~0 МиБ).

---

## 3. Извлечение структуры, разделов и фрагментация (`memora/content.py`)

Для читаемости парсеры Markdown и DOCX можно выделить во внутренний модуль `memora/formats.py` и реэкспортировать через `memora/content.py`.

### 3.1. Единый формат возврата `extract()` и обратная совместимость

- `extract(path: Path, encoding=None)` возвращает `(units, codec, empty)`, где каждый элемент `units` — 3-кортеж `(page, section, text)`:
  - `txt`: `[(None, None, text)]`, `codec`, `[]`
  - `pdf`: `[(1, None, page_1), (2, None, page_2), ...]`, `None`, `empty_pages`
  - `md`: `[(None, section_1, text_1), ...]`, `codec`, `[]`
  - `docx`: `[(None, section_1, text_1), ...]`, `None`, `[]`
- В `Library._publish()` поддерживать и 2-кортежи `(page, text)` (`section = None`), и 3-кортежи `(page, section, text)` — чтобы существующие тесты (включая `tests/test_organization.py`, вызывающий `_publish` напрямую) не ломались.
- `title` по умолчанию остаётся `(title or "").strip() or path.stem` (как для TXT и PDF).

### 3.2. Markdown (`.md`, `.markdown`)

1. **Декодирование (общая функция с TXT):**
   - Размер сырого файла: лимит `MAX_TEXT_BYTES = 32 * 1024 * 1024` (32 МиБ); превышение → `InputError("invalid_encoding")` (или файл слишком велик, см. лимиты ниже; для простоты достаточно единого лимита 32 МиБ).
   - Допустимые `encoding`: `None`, `"utf-8"`, `"utf-8-sig"`, `"cp1251"`; иное → `InputError("unsupported_encoding")`.
   - При `encoding is None` BOM UTF-16/UTF-32 (`UTF16_UTF32_BOMS`) отклоняются с `InputError("invalid_encoding")` до отката на `cp1251`.
   - Порядок автоопределения: `utf-8-sig` → при `UnicodeDecodeError` (без явного `encoding` и без UTF-8 BOM `\xef\xbb\xbf`) откат на `cp1251` → при ошибке или наличии `\0` → `InputError("invalid_encoding")`.
   - Нормализация переводов строк: `\r\n` и `\r` → `\n`.
2. **YAML frontmatter:**
   - Если документ начинается со строки `---` (без отступа), ниже найдена закрывающая строка `---` или `...` (в пределах первых 200 строк), и блок не пуст и содержит хотя бы одну строку вида `^[A-Za-z0-9_-]+\s*:`, блок frontmatter удаляется до разбора разделов.
3. **Fenced code blocks:**
   - Строка `^\s{0,3}(`{3,}|~{3,})` открывает блок кода с символом `ch` и длиной `n`; закрывает его строка `^\s{0,3}<ch>{n,}\s*$`.
   - Внутри блока кода строки с `#`, `===`, `---` **никогда** не считаются заголовками.
   - Сами строки-ограждения удаляются, содержимое кода остаётся в теле текущего раздела для поиска по именам функций, библиотек и команд.
4. **Заголовки и путь раздела (`section`):**
   - **ATX:** `^\s{0,3}(#{1,6})[ \t]+(.+?)(?:[ \t]+#+[ \t]*)?$` (вне code block).
   - **Setext:** непустая обычная текстовая строка (не заголовок, не список, не цитата, не таблица, не code fence, не `<hr>`), за которой сразу идёт `^\s{0,3}={3,}\s*$` (уровень 1) или `^\s{0,3}-{3,}\s*$` (уровень 2). Строка `---` после пустой строки считается горизонтальной линией, а не заголовком.
   - **Стек разделов:** список `(level, clean_title)`. При заголовке уровня `L` снимаются все элементы с `level >= L`, добавляется `(L, clean_title)`.
   - **Строка `section`:** `" / ".join(t for _, t in stack)`, пробелы схлопнуты; если длина > 160 символов — сохраняем хвост (самые глубокие заголовки) с префиксом `"… / "`, укладываясь в 160 символов.
   - Текст до первого заголовка (преамбула) получает `section = None`.
   - Заголовок без текста, за которым сразу идёт вложенный подраздел (`# Глава` → `## Раздел`), не создаёт пустой фрагмент (его название сохраняется в стеке `section`). Листовой заголовок без тела (если дальше заголовок того же/верхнего уровня или конец файла) порождает юнит `(None, section, clean_title)`, чтобы не терять структуру.
5. **Очистка текста для индексации (`fragments.body`):**
   - Блоки `<script>...</script>` и `<style>...</style>` удаляются целиком; прочие HTML-теги `<...>` снимаются.
   - Изображения `![alt](url)` → `alt`; ссылки `[текст](url)` и `[текст][ref]` → `текст`; определения ссылок `^\s{0,3}\[[^\]]+\]:\s+\S+.*$` удаляются.
   - Inline-разметка: `**x**`, `__x__`, `*x*`, `~~x~~`, `` `x` `` → `x`. Подчёркивания `_x_` снимаются только на границах слов (чтобы не ломать `snake_case_id`).
   - Маркеры цитат `^\s{0,3}>\s?` и списков `^\s*(?:[-*+]|\d+[.)])\s+(?:\[[ xX]\]\s+)?` снимаются; элементы списка остаются на отдельных строках (`\n`), абзацы разделяются `\n\n`.
   - Markdown-таблицы: строка-разделитель `| --- | :---: |` пропускается, ячейки строки объединяются через `" | "`.
   - Если после очистки в документе не осталось непробельных символов → `InputError("empty_text")`.

### 3.3. DOCX (`.docx`)

1. **Проверка контейнера и шифрования (до открытия ZIP):**
   - Размер файла > `DOCX_MAX_ARCHIVE_BYTES` (`100 * 1024 * 1024` = 100 МиБ) → `InputError("invalid_docx")`.
   - Первые 8 байт == `b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"` (OLE2-контейнер зашифрованного DOCX) → `InputError("encrypted_docx")`.
   - Первые 4 байта != `b"PK\x03\x04"` или ошибка `zipfile.ZipFile` → `InputError("invalid_docx")`.
2. **Лимиты против Zip-bomb и XXE:**
   - `DOCX_MAX_ENTRIES = 2000` (число записей в `zf.infolist()`).
   - `DOCX_MAX_XML_BYTES = 32 * 1024 * 1024` (32 МиБ на `word/document.xml`).
   - `DOCX_MAX_STYLES_BYTES = 8 * 1024 * 1024` (8 МиБ на `word/styles.xml`).
   - `DOCX_MAX_COMPRESSION_RATIO = 100` (применяется, если распакованный размер > `1 * 1024 * 1024` и `compress_size > 0`).
   - Потоковое чтение с жёсткой отсечкой: `data = zf.open(info).read(limit + 1)`; если `len(data) > limit` → `InputError("invalid_docx")` (защищает от поддельного `ZipInfo.file_size`).
   - **Защита от XXE / Billion Laughs:** до вызова `ET.fromstring(data)` проверить отсутствие `b"<!doctype"` и `b"<!entity"` (в нижнем регистре, а также при UTF-16 BOM проверить декодированное начало); при обнаружении → `InputError("invalid_docx")`. Дополнительно Expat в Python 3.12 отключает внешние сущности и ограничивает расширение внутренних сущностей по умолчанию.
   - Отсутствие `word/document.xml` или любая ошибка `BadZipFile`, `ET.ParseError`, `zlib.error`, `RuntimeError`, `ValueError`, `KeyError` → `InputError("invalid_docx")`.
3. **Определение уровней заголовков (`word/styles.xml` + `w:pPr`):**
   - Разобрать `word/styles.xml` (если есть): для каждого `w:style[@w:type="paragraph"]` извлечь `styleId`, `w:name/@w:val`, `w:basedOn/@w:val`, `w:pPr/w:outlineLvl/@w:val`. Разрешить наследование `basedOn` (с защитой от циклов, макс. глубина 16).
   - Уровень заголовка для абзаца `w:p` (1..6, иначе `None`):
     1. Явный `w:pPr/w:outlineLvl/@w:val`: `0..5` → `val + 1`; `9` → `None` (обычный текст).
     2. Унаследованный `outlineLvl` из стиля абзаца (`w:pPr/w:pStyle/@w:val`): `0..5` → `val + 1`.
     3. Фолбэк по `styleId` или `w:name/@w:val` (casefold): `^(?:heading|заголовок)\s*([1-6])$` → уровень `1..6`; `^(?:title|название)$` → уровень `1`.
4. **Извлечение абзацев и таблиц в порядке документа:**
   - Обходить потомков `w:body` в порядке следования: `w:p`, `w:tbl`, а также содержимое `w:sdt/w:sdtContent` (content controls).
   - Внутри `w:p`: извлекать текст из `w:r`, `w:hyperlink/w:r`, `w:ins/w:r`; **пропускать** `w:del` (удалённый при рецензировании текст), `w:instrText`, `w:fldChar`, `w:footnoteReference`. Внутри run: `w:t` → текст, `w:br`/`w:cr` → `"\n"`, `w:tab` → `"\t"`, `w:noBreakHyphen` → `"-"`, `w:softHyphen` → `""`.
   - Внутри `w:tbl`: для каждой строки `w:tr` извлечь текст ячеек `w:tc` (внутренние абзацы ячейки склеивать через пробел), объединить ячейки через `" | "`; строки таблицы разделять `"\n"`. Таблица относится к текущему разделу `section` (стили внутри таблицы стек разделов не меняют).
   - Формирование стека `section` идентично Markdown (`" / "`, лимит 160 символов). Блоки внутри раздела соединяются через `"\n\n"`.
   - **DOCX без текста (пустой или только картинки):** возвращать `InputError("empty_text")` (единообразно с TXT и MD; статус `needs_ocr` и `empty_pages` остаются специфичными для постраничного PDF, где PDF.js может показать скан-страницу).

### 3.4. Фрагментация и индексация `section`

- Граница раздела (`section`) **всегда** является границей фрагмента — соседние разделы не склеиваются.
- Внутри раздела работает существующая `chunks(text)`: **240 слов**, перекрытие **40 слов**, предпочтение границе абзаца `\n\n` после 160 слов. `start` и `stop` — символьные индексы внутри текста данного раздела.
- **`fragments.body` НЕ префиксируется заголовком раздела** — это сохраняет чистую выдержку `excerpt` без дублирования заголовка и точные оффсеты `start`/`stop`.
- **Учёт `section` в FTS5 (`lex`):** при вставке в `lex(rowid, title, body)` передавать `normalize(f"{title} {section}" if section else title)` в колонку `title` (вес BM25 = `2.0`). Схема `lex` не меняется; при `section is None` (заметки, TXT, PDF) индекс побайтово идентичен `v0.5.3`.
- **Учёт `section` в E5 (`embeddings` и `search_window_cache`):** ввести единый хелпер в `memora/content.py`:
  ```python
  def embedding_text(body: str, section: str | None = None) -> str:
      return f"{section}\n{body}" if section else body
  ```
  Использовать его **во всех четырёх местах**, где кодируются фрагменты: `Background.prepare()`, `Retrieval.sync()`, `Retrieval._fill_windows()`, `organization.analyze()`. Для `section is None` возвращает `body` без изменений → 100% сохранение метрик `dev`/`test`.

### 3.5. Сводка стабильных кодов `InputError`

| Код | Когда возникает |
|---|---|
| `unsupported_format` | Любое расширение вне `SUPPORTED_EXTENSIONS` (включая `.doc`) |
| `invalid_encoding` | Битая кодировка, UTF-16/UTF-32 BOM, `\0` в `.txt` / `.md` / `.markdown` |
| `unsupported_encoding` | Неподдерживаемый явный параметр `--encoding` |
| `empty_text` | Нет извлечённого текста в `.txt`, `.md`, `.markdown` или `.docx` (в т.ч. DOCX только с картинками) |
| `invalid_docx` | Повреждённый/обрезанный ZIP, нет `word/document.xml`, битый XML, превышение лимитов zip-bomb, наличие `<!DOCTYPE`/`<!ENTITY` |
| `encrypted_docx` | Запароленный DOCX (сигнатура OLE2 `D0 CF 11 E0 A1 B1 1A E1`) |
| `invalid_pdf` / `encrypted_pdf` | Без изменений |

---

## 4. Схема SQLite и миграция `0.5.3 → 0.6.0` (`memora/core.py`)

- В `SCHEMA` (`memora/core.py`) добавить в `CREATE TABLE IF NOT EXISTS fragments(...)` колонку `section TEXT` (nullable, после `page`).
- В `Library.__init__()` сразу после `self.db.executescript(SCHEMA)` выполнить идемпотентную миграцию O(1):
  ```python
  cols = {r["name"] for r in self.db.execute("PRAGMA table_info(fragments)")}
  if "section" not in cols:
      self.db.execute("ALTER TABLE fragments ADD COLUMN section TEXT")
  ```
- **Совместимость `0.5.3 → 0.6.0`:**
  - Для всех существующих фрагментов (заметки, TXT, PDF) `section` становится `NULL` без переписывания строк и без переиндексации `lex`, `embeddings` и `search_window_cache`.
  - Таблицы `materials`, `available`, `lex`, `embeddings`, `search_window_cache`, `folders`, `folder_files`, `managed`, `categories`, `assignments`, `import_queue` **не требуют изменения схемы**.
  - В `organization.py`:
    - `analyze()`: читать `f.section`, кодировать через `embedding_text(body, section)`, передавать `section` вместе с `body` в `classify(...)`.
    - `related()`: читать `f.section`, возвращать `section` и `origin_section` в элементах `hits`.

---

## 5. Контракт JSON Lines v1 (`worker.py`), папок (`background.py`) и оболочки (`main.rs`)

Протокол остаётся **v1** (`"v": 1`), все добавления обратно совместимы.

### 5.1. Ответы `memora/worker.py` и `Library`

- **`search`** (`Library.candidates`, `Library.search`, `Retrieval.search`): каждый элемент `hits` содержит `section: string | null` (для заметок/TXT/PDF всегда `null`).
- **`related`** (`organization.related`): каждый элемент `hits` содержит `section: string | null` и `origin_section: string | null`.
- **`import`, `list`, `recent`**: структура прежняя; `kind` принимает `"md"` и `"docx"`.
- **`source`**: по-прежнему разрешён только для `kind == "pdf"` (передача сырого PDF в PDF.js; пути файлов в UI не отдаются).
- **`material`** для `kind in ("md", "docx")`:
  - Возвращает прежние поля (без `path`), плюс:
    - `source_missing: boolean` (`false` при успешном чтении оригинала, `true` при fallback из БД);
    - `sections: DocSection[]`, где каждый элемент:
      ```json
      {
        "section": "Архитектура / Индексация",
        "heading": "Индексация",
        "level": 2,
        "body": "Текст раздела...",
        "blocks": [
          { "type": "p", "text": "Абзац..." },
          { "type": "table", "rows": [["Колонка 1", "Колонка 2"], ["A", "B"]] }
        ]
      }
      ```
      - Поле `section` **дословно совпадает** со значением `fragments.section` (ключ для прокрутки к разделу). `section: null`, `heading: null`, `level: 0` — для преамбулы до первого заголовка.
      - Для `md` при доступном оригинале: `body` — исходный Markdown тела раздела (без строки заголовка и YAML frontmatter), `blocks` опускается; `note` — полный исходный текст файла (без frontmatter или как есть).
      - Для `docx` при доступном оригинале: `body` — очищенный текст раздела, `blocks` — точная последовательность абзацев `{"type": "p", "text": ...}` и таблиц `{"type": "table", "rows": [[...]]}` (чтобы UI рендерил таблицы без эвристик).
      - **Fallback при недоступном/повреждённом оригинале на диске** (`FileNotFoundError`, `PermissionError`, `InputError`): вместо падения `material` собирает `sections` из `fragments` в БД (группируя последовательные фрагменты с одинаковым `section` и убирая 40-словное перекрытие по точным символьным индексам `start`/`stop`: при `start < prev_stop` добавляется `body[prev_stop - start:]`, иначе `"\n\n" + body`), выставляет `source_missing: true`, `blocks` не задаёт.

### 5.2. Наблюдение в папках (`memora/background.py`)

- В `snapshot()` заменить `(".pdf", ".txt")` на `SUPPORTED_EXTENSIONS`.
- В `prepare()` заменить `path.suffix.lower()[1:]` на `detect_kind(path)`.
- В `prepare()` кодировать фрагменты через `embedding_text(body, section)`.

### 5.3. Оболочка Windows (`src-tauri/src/main.rs`, `src-tauri/tauri.conf.json`)

- В `main.rs` (`"pick"`): обновить фильтры `rfd::FileDialog`:
  - `"Документы (PDF, DOCX, Markdown, TXT)"` → `&["pdf", "docx", "md", "markdown", "txt"]`
  - отдельные фильтры `"PDF"`, `"Word (DOCX)"`, `"Markdown"`, `"Текст (TXT)"`.
- Drag-and-drop (`handle_window_event`) не фильтрует расширения на стороне Rust — все пути проходят через `Pending` в ядро, где неподдерживаемые (в т.ч. `.doc`) получают явную ошибку `unsupported_format` в `ActivityBar`.
- В `src-tauri/tauri.conf.json`: поднять `version` до `"0.6.0"` (вместе с `Cargo.toml`/`Cargo.lock`) и скорректировать стартовый размер главного окна до `width: 1020`, `height: 680` (`minWidth: 760`, `minHeight: 550`), чтобы окно целиком помещалось на экране `1024×768` над панелью задач.

---

## 6. Спецификация UI (`ui/`) для агента 04

1. **Типы и тексты ошибок (`ui/api.ts`):**
   - Расширить `Item["kind"]` до `"note" | "txt" | "pdf" | "md" | "docx"`.
   - Добавить `DocBlock`, `DocSection` и опциональные поля `Item`: `section?: string | null`, `sections?: DocSection[]`, `source_missing?: boolean`.
   - `labels`: `{ pdf: "PDF", docx: "DOCX", md: "MD", txt: "TXT", note: "Заметка" }`.
   - Добавить/обновить `errorText`:
     - `invalid_docx`: `"Не удалось прочитать DOCX. Файл повреждён или имеет неподдерживаемую структуру."`
     - `encrypted_docx`: `"DOCX защищён паролем. Добавьте незашифрованную копию."`
     - `unsupported_format`: `"Поддерживаются PDF, DOCX, Markdown (.md) и TXT."`
2. **Иконки, фильтры и упоминания форматов (`ui/main.tsx`, `ui/import.tsx`, `ui/Folders.tsx`, `ui/style.css`):**
   - Бейджи и цвета иконок для 5 типов: `pdf` (красный `#c7493e`/`#ffefeb`, `File`), `docx` (глубокий синий `#2552b0`/`#e6eeff`, `FileType`), `md` (изумрудный `#1f7a5a`/`#e7f7f0`, `FileCode2`), `txt` (синий `#3171c2`/`#eaf3ff`, `FileText`), `note` (фиолетовый `--accent`/`--soft`, `StickyNote`).
   - Фильтр типа в Библиотеке (`Object.entries(labels)`) автоматически включит `DOCX` и `MD`.
   - Обновить тексты подсказок в `main.tsx` (пустая библиотека, диалог «Добавить»), `import.tsx` (drop-зона) и `Folders.tsx` (описание отслеживаемых форматов): перечислять `PDF, DOCX, Markdown и TXT`.
3. **Показ раздела (`section`) и сохранение контекста при открытии:**
   - **Список выдачи (`main.tsx`):** под заголовком показывать `{labels[i.kind]}{i.page ? " · стр. " + i.page : i.section ? " · " + i.section : ""}` (с `title={i.section || undefined}`).
   - **Правая панель (`main.tsx`):** над выдержкой при `selected.section` показывать компактную плашку раздела; текст кнопки открытия: при `selected.page` → `"Открыть на странице N"`, при `selected.section` → `"Перейти к разделу"`, иначе `"Открыть материал"`.
   - **Важный фикс в `main.tsx`:** при загрузке `material` мержить объект `select({ ...selected, ...item })` вместо `select(item)`, чтобы не терять `selected.section` (и `page`/`excerpt`) при переходе в режим чтения!
   - **Быстрое окно (`ui/Quick.tsx`):** иконки по `kind`; под заголовком показывать `{item.section ? item.section + " · " : ""}{item.excerpt || "Открыть материал"}`, справа — `item.page ? "Стр. " + item.page : labels[item.kind]`.
   - **Похожие материалы (`ui/Organization.tsx`):** расширить `Pair` полями `section?: string | null` и `origin_section?: string | null`; выводить раздел там же, где сейчас выводится `стр. N` (`" · стр. N"` или `" · " + section`). При клике на карточку передаётся `hit` с `section`, и главное окно открывает документ на нужном разделе.
4. **Безопасный предпросмотр `ui/DocumentView.tsx` (без `dangerouslySetInnerHTML`):**
   - Используется при `reading && (selected.kind === "md" || selected.kind === "docx")`.
   - При `source_missing === true` показывает сверху ненавязчивое уведомление: «Оригинал недоступен. Показан сохранённый текст из индекса.»
   - Если в `sections` ≥ 2 именованных разделов — липкая верхняя панель `.pager` с `<select>` оглавления для быстрого перехода к любому разделу.
   - Автопрокрутка `scrollIntoView({ block: "start" })` к первому разделу, где `s.section === targetSection`, с мягкой подсветкой рамкой/фоном `--soft`.
   - **Безопасный рендеринг (защита от XSS):**
     - Для `docx`: при наличии `s.blocks` рендерить `p` как `<p>` (с `white-space: pre-wrap`), `table` как `<table>` в горизонтально прокручиваемой обёртке; при отсутствии `blocks` (fallback из БД) — абзацы по `\n\n`.
     - Для `md`: лёгкий JSX-парсер блоков (абзацы, `<ul>`/`<ol>`, `<blockquote>`, `<pre><code>`, простые `<table>`) и inline-элементов (`<strong>`, `<em>`, `<code>`, ссылки как безопасный `<span className="mdLink" title={url}>текст</span>` без перехода по URL, изображения как `[Изображение: alt]` без тега `<img>`). Любые сырые HTML-теги выводятся экранированным текстом.
5. **Косметический фикс сайдбара на `1024×768` (`ui/style.css`):**
   - Добавить `@media (max-height: 720px)` для `aside`: `padding: 18px 14px 12px`, `.brand { margin: 0 8px 18px; font-size: 19px }`, `nav { margin: 12px 0 }`, `nav button, .bottom button { padding-block: 8px; margin-bottom: 2px }`, `.bottom span { padding-top: 12px }`. Футер «Локально · подготовка модели…» должен полностью помещаться без обрезки при высоте окна от `550px` до `720px`.

---

## 7. Чек-лист приёмки для агента 07 (QA)

### Позитивные сценарии
- [ ] Импорт `.md`, `.markdown` и `.docx` (в т.ч. пути с кириллицей, пробелами и скобками); `kind` в БД и UI равен `"md"` (в т.ч. для `.markdown`) и `"docx"`.
- [ ] Markdown: UTF-8, UTF-8 BOM, `cp1251`; YAML frontmatter удалён из индекса; ATX (`#`..`######`) и Setext (`===`/`---`) формируют стек `section` (`"H1 / H2"`); `# комментарий` внутри `` ``` `` и `~~~` не становится заголовком; ссылки, списки и таблицы индексируются без мусора.
- [ ] DOCX: английские (`Heading 1..3`), русские (`Заголовок 1..3`) и пользовательские стили с `w:outlineLvl`; таблицы `w:tbl` сохраняют порядок среди абзацев; `w:br` и `w:tab` не склеивают слова; удалённый текст рецензирования `w:del` не индексируется.
- [ ] Фрагментация: соседние разделы не склеиваются; раздел > 240 слов делится с перекрытием 40 слов.
- [ ] Поиск (`fts5`, `semantic`, `hybrid`): находит фрагменты MD и DOCX по тексту и по заголовку раздела, возвращает точный `section`; перезапуск `engine.exe` сохраняет `section`, векторы и категории.
- [ ] Организация: автокатегории и `related` (парные выдержки с `section`/`origin_section`) работают для MD/DOCX и перекрёстно с PDF/TXT/заметками.
- [ ] Папки: автоиндексация, обновление, переименование (сохранение ID), удаление с диска (исчезновение из поиска), отключение папки (оригиналы целы) для `.md`, `.markdown`, `.docx`.
- [ ] UI: фильтры и бейджи `MD`/`DOCX`, показ `section` в выдаче, `Quick.tsx` и `Related`, предпросмотр `DocumentView` с переходом и подсветкой нужного раздела.

### Миграция и регрессия `0.5.3 → 0.6.0`
- [ ] Существующая БД `v0.5.3` (без `fragments.section`) открывается в `v0.6.0` без ошибок и без переиндексации; у старых материалов `section = null`, поиск `fts5`/`semantic`/`hybrid` работает.
- [ ] `benchmark/evaluate.py` и `benchmark/semantic.py` на `dev.jsonl` (`test.jsonl` не трогать!): метрики 100% совпадают с `v0.5.3` (`fts5` 20/30, MRR@5 0,65; `semantic` 28/30, MRR@5 0,8161).
- [ ] Все существующие автотесты Python, Rust, TypeScript (`tsc --noEmit`) и Vite build проходят.

### Негативные сценарии и устойчивость
- [ ] Бинарный `.doc` (и прочие неподдерживаемые форматы) → `unsupported_format`.
- [ ] Битый/обрезанный `.docx`, не-ZIP, ZIP без `word/document.xml`, невалидный XML → `invalid_docx`.
- [ ] Запароленный OLE2 `.docx` → `encrypted_docx`.
- [ ] Пустой `.docx` и `.docx` только с изображением → `empty_text`.
- [ ] Пустой `.md`, `.md` только из пробелов или только из YAML frontmatter → `empty_text`.
- [ ] `.md` в UTF-16 LE/BE, UTF-32 LE/BE, с `\0` или битой UTF-8 с BOM → `invalid_encoding`.
- [ ] Удаление оригинала `.md`/`.docx` после ручного импорта: `material` отдаёт fallback из БД (`source_missing: true`) без падения и без дублирования слов на границах перекрытия чанков.

### Безопасность и вёрстка
- [ ] **Zip-bomb DOCX:** архив с `word/document.xml` > 32 МиБ после распаковки (в т.ч. с высоким ratio / поддельным размером) и архив с > 2000 записями отклоняются с `invalid_docx` без OOM и зависания.
- [ ] **XXE / Billion Laughs DOCX:** `word/document.xml` с `<!DOCTYPE` / `<!ENTITY` отклоняется с `invalid_docx`, локальные файлы не читаются, исходящих TCP-соединений `0`.
- [ ] **XSS в Markdown:** `<script>alert(1)</script>`, `<img src=x onerror=alert(1)>`, `<svg onload=alert(1)>`, `[x](javascript:alert(1))`, `![x](http://example.com/1.png)` не исполняются в WebView2 и не порождают сетевых запросов (`0` исходящих TCP).
- [ ] **Вёрстка `1024×768`:** при стартовом размере окна (и при `minHeight: 550`) футер сайдбара «Локально · подготовка модели…» полностью виден и не обрезан.

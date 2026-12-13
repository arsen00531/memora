import { useEffect, useRef, useState, lazy, Suspense } from "react";
import { getCurrentWindow } from "@tauri-apps/api/window";
import { listen } from "@tauri-apps/api/event";
import {
  Quick,
  ShortcutSettings,
  control,
  shortcut,
  describe,
  type Binding,
  type Selection,
} from "./Quick";
import { createRoot } from "react-dom/client";
import {
  Home,
  LibraryBig,
  FolderOpen,
  Search,
  Plus,
  FilePlus2,
  NotebookPen,
  ArrowRight,
  History,
  ArrowUpLeft,
  HardDrive,
  Trash2,
  X,
  FileText,
  FileType,
  FileCode2,
  StickyNote,
  File,
  ChevronRight,
  BookOpen,
  SlidersHorizontal,
  Command,
} from "lucide-react";
import "@fontsource-variable/inter/index.css";

import "./style.css";
import logo from "../logo.svg";
import { request, labels, errorText, type Item, type Result } from "./api";
import { DropTarget, type Entry } from "./import";
import { ActivityBar, Folders, useActivity } from "./Folders";
import { Category, Related } from "./Organization";
import DocumentView from "./DocumentView";
const Pdf = lazy(() => import("./Pdf"));
const modes = { semantic: "По смыслу", fts5: "По словам", hybrid: "Смешанный" };
type Mode = keyof typeof modes;
function Icon({ kind }: { kind: Item["kind"] }) {
  const Glyph = {
    pdf: File,
    docx: FileType,
    md: FileCode2,
    txt: FileText,
    note: StickyNote,
  }[kind];
  return (
    <span className={"icon " + kind}>
      <Glyph />
    </span>
  );
}
function App() {
  const [view, setView] = useState<"home" | "library" | "results">("home");
  const [items, setItems] = useState<Item[]>([]);
  const [hits, setHits] = useState<Item[]>([]);
  const [selected, select] = useState<Item>();
  const [query, setQuery] = useState("");
  const [history, remember] = useState<string[]>([]);
  const [mode, setMode] = useState<Mode>("semantic");
  const [actual, setActual] = useState("");
  const [busy, setBusy] = useState("Подключаем библиотеку…");
  const [error, setError] = useState("");
  const [filter, setFilter] = useState("all");
  const [topic, setTopic] = useState("all");
  const matches = (item: Item, type = filter, key = topic) =>
    (type === "all" || item.kind === type) &&
    (key === "all" || (item.category_id || "none") === key);
  const categories = new Map<string, string>();
  for (const item of items)
    categories.set(
      item.category_id || "none",
      item.category || "Без категории",
    );
  const [dialog, setDialog] = useState<
    | "add"
    | "note"
    | "edit"
    | "delete"
    | "settings"
    | "import"
    | "folders"
    | null
  >(null);
  const [reading, read] = useState(false);
  const [binding, setBinding] = useState<Binding>({
    value: "",
    registered: false,
  });
  const [incoming, receive] = useState<Selection | null>(null);
  const input = useRef<HTMLInputElement>(null);
  const modal = useRef<HTMLDialogElement>(null);
  const generation = useRef(0);
  const { status, failed } = useActivity(async () => {
    const id = generation.current;
    const list = await request<Item[]>("list");
    if (id !== generation.current) return false;
    setItems(list);
    const live = new Map(list.map((i) => [i.id, i]));
    const changed = new Set(
      items
        .filter((i) => live.get(i.id)?.version !== i.version)
        .map((i) => i.id),
    );
    const keep = (i: Item) => live.has(i.id) && !changed.has(i.id);
    if (view === "results" && hits.some((i) => !keep(i))) {
      setHits((prev) => prev.filter(keep));
      setActual("Библиотека изменилась. Повторите поиск.");
    }
    if (view === "library") {
      const current = selected && live.get(selected.id);
      if (!current || !matches(current) || !keep(current)) {
        select(list.find((i) => matches(i)));
        read(false);
      } else if (!reading && !dialog) select(current);
    } else if (selected && !keep(selected)) {
      select(hits.find(keep));
      read(false);
    }
    return true;
  });
  const rows = view === "results" ? hits : items.filter((i) => matches(i));
  const detail = items.find((i) => i.id === selected?.id);
  async function run(label: string, fn: () => Promise<void>) {
    const id = ++generation.current;
    setBusy(label);
    setError("");
    try {
      await fn();
    } catch (e) {
      if (id === generation.current) setError(errorText(e));
    } finally {
      if (id === generation.current) setBusy("");
    }
  }
  async function refresh() {
    const list = await request<Item[]>("list");
    setItems(list);
    return list;
  }
  function home() {
    generation.current++;
    setBusy("");
    setError("");
    setView("home");
    setQuery("");
    select(undefined);
    read(false);
  }
  function library(list = items, item = list[0]) {
    home();
    setView("library");
    setFilter("all");
    setTopic("all");
    select(item);
  }
  useEffect(() => {
    void run("Подключаем библиотеку…", async () => {
      await refresh();
    });
    const key = (e: KeyboardEvent) => {
      if (e.ctrlKey && e.code === "KeyK" && !modal.current?.open) {
        e.preventDefault();
        input.current?.select();
      }
    };
    window.addEventListener("keydown", key);
    return () => window.removeEventListener("keydown", key);
  }, []);
  useEffect(() => {
    if (dialog) modal.current?.showModal();
    else modal.current?.close();
  }, [dialog]);
  function find(q: string, m = mode) {
    if (!q.trim()) return input.current?.focus();
    q = q.trim();
    setQuery(q);
    setView("results");
    setHits([]);
    select(undefined);
    read(false);
    setActual("");
    void run("Ищем в библиотеке…", async () => {
      const id = generation.current;
      const data = await request<Result>("search", { query: q, mode: m });
      if (id !== generation.current) return;
      remember((old) => [q, ...old.filter((s) => s !== q)].slice(0, 8));
      setHits(data.hits);
      select(data.hits[0]);
      setActual(
        data.warning
          ? "Модель недоступна. Ищем по словам"
          : modes[data.mode as Mode],
      );
    });
  }
  function add(entries?: Entry[]) {
    setDialog("import");
    void run("Выберите файлы для импорта…", async () => {
      try {
        const batch = entries ?? (await request<Entry[]>("pick"));
        if (!batch.length) return;
        await request("enqueue", { tokens: batch.map((i) => i.token) });
      } finally {
        setDialog(null);
      }
    });
  }
  function edit(item: Item) {
    void run("Открываем заметку…", async () => {
      const current = generation.current;
      const full = await request<Item>("material", { id: item.id });
      if (current !== generation.current) return;
      select({ ...item, note: full.note, title: full.title });
      setDialog("edit");
    });
  }
  function saveNote(data: FormData) {
    void run("Сохраняем заметку…", async () => {
      const item = await request<Item>(dialog === "edit" ? "edit" : "note", {
        ...Object.fromEntries(data),
        ...(dialog === "edit" ? { id: selected?.id } : {}),
      });
      setDialog(null);
      const list = await refresh();
      library(
        list,
        list.find((i) => i.id === item.id),
      );
    });
  }
  const saving = !!busy && !busy.startsWith("Ищем");
  useEffect(() => {
    void shortcut()
      .then(setBinding)
      .catch(() => setError("Не удалось прочитать сочетание клавиш."));
    const handlers = [
      listen<Selection>("quick-selection", (event) => receive(event.payload)),
      listen("library-changed", () => {
        void refresh().catch((e) => setError(errorText(e)));
      }),
    ];
    return () => {
      for (const handler of handlers) void handler.then((stop) => stop());
    };
  }, []);
  useEffect(() => {
    if (!incoming || saving || dialog) return;
    const { item, query: q, hits: results, mode: source } = incoming;
    receive(null);
    if (q) {
      home();
      setQuery(q);
      setView("results");
      setHits(results);
      select(item);
      setActual(source === "fts5" ? "По словам" : "По смыслу");
      remember((prev) => [q, ...prev.filter((s) => s !== q)].slice(0, 8));
    } else library(items, item);
    if (item.kind === "pdf") {
      read(true);
      return;
    }
    void run("Открываем текст…", async () => {
      const current = generation.current;
      const full = await request<Item>("material", { id: item.id });
      if (current === generation.current) {
        select({
          ...item,
          ...full,
          section: item.section,
          page: item.page,
          excerpt: item.excerpt,
        });
        read(true);
      }
    });
  }, [incoming, saving, dialog]);
  const message = error ? (
    <div role="alert">
      {error}{" "}
      <button onClick={() => setError("")} aria-label="Закрыть сообщение">
        <X />
      </button>
    </div>
  ) : busy ? (
    <p role="status">{busy}</p>
  ) : null;
  return (
    <>
      <DropTarget blocked={!!busy || !!dialog} receive={add} fail={setError} />
      <aside>
        <div className="brand">
          <img src={logo} alt="" />
          Memora
        </div>
        <button
          className="primary"
          disabled={saving}
          onClick={() => setDialog("add")}
        >
          <Plus />
          Добавить
        </button>
        <nav aria-label="Разделы">
          {(
            [
              ["home", Home, "Главная"],
              ["results", Search, "Поиск"],
              ["library", LibraryBig, "Библиотека"],
            ] as const
          ).map(([v, G, label]) => (
            <button
              key={v}
              disabled={saving}
              aria-current={view === v ? "page" : undefined}
              onClick={() => {
                if (v === "library") library();
                else if (v === "home") home();
                else {
                  input.current?.select();
                  if (view !== "results") {
                    home();
                    setView("results");
                  }
                }
              }}
            >
              <G />
              {label}
              {v === "library" && <small>{items.length}</small>}
            </button>
          ))}
          <button disabled={saving} onClick={() => setDialog("folders")}>
            <FolderOpen />
            Папки
            <small>
              {status.folders.some((f) => f.issue)
                ? "!"
                : status.folders.length}
            </small>
          </button>
        </nav>
        <div className="bottom">
          <button
            className="quickLaunch"
            onClick={() =>
              void control("toggle").catch(() =>
                setError("Не удалось открыть быстрый поиск."),
              )
            }
          >
            <Command />
            <div>
              Быстрый доступ
              <small>
                {binding.registered
                  ? describe(binding.value)
                  : binding.value
                    ? "Клавиша занята · Настройки"
                    : "Открыть окно"}
              </small>
            </div>
          </button>
          <button onClick={() => setDialog("settings")}>
            <SlidersHorizontal />
            Настройки
          </button>
          <span
            className={
              status?.model === "loading"
                ? "modelLoading"
                : status?.model === "unavailable"
                  ? "modelUnavailable"
                  : undefined
            }
          >
            <HardDrive />
            {status?.model === "loading"
              ? "Локально · подготовка модели…"
              : status?.model === "unavailable"
                ? "Локально · только по словам"
                : "Локально"}
          </span>
        </div>
      </aside>
      <main className={view}>
        <div className="wrap">
          {view === "home" && <h1>Что будем искать?</h1>}
          <form
            className="search"
            onSubmit={(e) => {
              e.preventDefault();
              find(query);
            }}
          >
            <Search />
            <input
              ref={input}
              aria-label="Поиск по материалам"
              placeholder="Поиск по вашим материалам"
              value={query}
              disabled={saving}
              onChange={(e) => setQuery(e.target.value)}
            />
            {query ? (
              <button
                aria-label="Очистить"
                type="button"
                onClick={() => {
                  setQuery("");
                  input.current?.focus();
                }}
              >
                <X />
              </button>
            ) : (
              <kbd>Ctrl K</kbd>
            )}
            <button disabled={saving} className="go" aria-label="Найти">
              <ArrowRight />
            </button>
          </form>
          {view !== "library" && (
            <div className="tabs">
              {(Object.keys(modes) as Mode[]).map((m) => (
                <button
                  key={m}
                  aria-pressed={mode === m}
                  onClick={() => {
                    setMode(m);
                    if (view === "results" && query.trim()) find(query, m);
                  }}
                >
                  {modes[m]}
                </button>
              ))}
            </div>
          )}
          {!dialog && message}
          {failed && (
            <p role="status">
              Не удалось обновить библиотеку. Повторяем подключение…
            </p>
          )}
          <ActivityBar status={status} fail={setError} />
          {view === "home" && !!items.length && (
            <section>
              <header>
                <h2>Недавние материалы</h2>
                <button onClick={() => library()}>
                  Все материалы
                  <ChevronRight />
                </button>
              </header>
              <div className="cards">
                {items.slice(0, 3).map((i) => (
                  <button key={i.id} onClick={() => library(items, i)}>
                    <Icon kind={i.kind} />
                    <b>{i.title}</b>
                    <small>
                      {labels[i.kind]} ·{" "}
                      {new Date(
                        i.created_at!.replace(" ", "T") + "Z",
                      ).toLocaleDateString("ru")}
                    </small>
                  </button>
                ))}
              </div>
            </section>
          )}
          {view === "home" &&
            !items.length &&
            !busy &&
            !error &&
            !status.pending &&
            !status.scanning && (
              <section>
                <h2>Добавьте первый материал</h2>
                <div className="choices">
                  <button onClick={() => add()}>
                    <FilePlus2 />
                    <span>
                      Выбрать файлы
                      <small>
                        Или перетащите PDF, DOCX, Markdown и TXT в окно
                      </small>
                    </span>
                    <ChevronRight />
                  </button>
                  <button onClick={() => setDialog("note")}>
                    <NotebookPen />
                    <span>
                      Создать заметку<small>Написать или вставить текст</small>
                    </span>
                    <ChevronRight />
                  </button>
                </div>
              </section>
            )}
          {view === "home" && !!history.length && (
            <section>
              <header>
                <h2>Последние запросы</h2>
                <button onClick={() => remember([])}>Очистить</button>
              </header>
              {history.map((q) => (
                <button className="recent" key={q} onClick={() => find(q)}>
                  <History />
                  <span>{q}</span>
                  <ArrowUpLeft />
                </button>
              ))}
            </section>
          )}
          {view !== "home" && (
            <>
              <header className="libraryHead">
                <h1>
                  {view === "library"
                    ? "Библиотека"
                    : actual
                      ? "Результаты поиска"
                      : "Поиск"}
                </h1>
                {view === "library" ? (
                  <div className="filters">
                    <select
                      aria-label="Категория"
                      value={topic}
                      onChange={(e) => {
                        const key = e.target.value;
                        setTopic(key);
                        select(items.find((i) => matches(i, filter, key)));
                        read(false);
                      }}
                    >
                      <option value="all">Все категории</option>
                      {topic !== "all" && !categories.has(topic) && (
                        <option value={topic}>Нет материалов</option>
                      )}
                      {[...categories]
                        .sort((a, b) => a[1].localeCompare(b[1], "ru"))
                        .map(([id, name]) => (
                          <option key={id} value={id}>
                            {name}
                          </option>
                        ))}
                    </select>
                    <select
                      aria-label="Тип материала"
                      value={filter}
                      onChange={(e) => {
                        const f = e.target.value;
                        setFilter(f);
                        select(items.find((i) => matches(i, f)));
                        read(false);
                      }}
                    >
                      <option value="all">Все материалы</option>
                      {Object.entries(labels).map(([k, v]) => (
                        <option key={k} value={k}>
                          {v}
                        </option>
                      ))}
                    </select>
                  </div>
                ) : (
                  <small>{actual}</small>
                )}
              </header>
              {!busy && !error && !rows.length && (
                <p>
                  {view === "library"
                    ? items.length
                      ? "Нет материалов с такими фильтрами. Измените категорию или тип."
                      : "Здесь пока нет материалов."
                    : actual
                      ? "Ничего не найдено. Попробуйте другой запрос."
                      : "Введите запрос или выберите режим поиска."}
                </p>
              )}
              {!!rows.length && (
                <div className="split">
                  <div className="list">
                    {rows.map((i) => (
                      <button
                        key={i.id}
                        aria-pressed={selected?.id === i.id}
                        onClick={() => {
                          select(i);
                          read(false);
                          setError("");
                        }}
                      >
                        <Icon kind={i.kind} />
                        <span>
                          <b>{i.title}</b>
                          <small title={i.section || undefined}>
                            {labels[i.kind]}
                            {view === "library" && i.category
                              ? " · " + i.category
                              : ""}
                            {i.page
                              ? " · стр. " + i.page
                              : i.section
                                ? " · " + i.section
                                : ""}
                          </small>
                        </span>
                      </button>
                    ))}
                  </div>
                  {selected && (
                    <article key={selected.id}>
                      <header>
                        <h2>{selected.title}</h2>
                        {selected.kind === "note" && (
                          <button
                            className="edit"
                            disabled={saving}
                            onClick={() => edit(selected)}
                          >
                            <NotebookPen />
                            Изменить
                          </button>
                        )}
                        {items.find((i) => i.id === selected.id)?.linked ? (
                          <button
                            title="Управление источником"
                            onClick={() => setDialog("folders")}
                          >
                            <FolderOpen />
                            Папки
                          </button>
                        ) : (
                          <button
                            aria-label="Удалить из библиотеки"
                            onClick={() => setDialog("delete")}
                          >
                            <Trash2 />
                          </button>
                        )}
                      </header>
                      {detail && <Category item={detail} refresh={refresh} />}
                      {selected.status !== "ready" && (
                        <p>
                          {selected.status === "partial"
                            ? "На части страниц нет текста."
                            : "В PDF нет текстового слоя. Поиск недоступен."}
                        </p>
                      )}
                      {!reading && selected.section && (
                        <div
                          className="sectionBadge"
                          title={selected.section}
                        >
                          {selected.section}
                        </div>
                      )}
                      {!reading && (
                        <p className="excerpt">{selected.excerpt}</p>
                      )}
                      {reading && selected.kind === "pdf" ? (
                        <Suspense fallback="Открываем PDF…">
                          <Pdf id={selected.id} start={selected.page || 1} />
                        </Suspense>
                      ) : reading &&
                        (selected.kind === "md" || selected.kind === "docx") ? (
                        <DocumentView
                          kind={selected.kind}
                          sections={selected.sections}
                          note={selected.note}
                          sourceMissing={selected.source_missing}
                          targetSection={selected.section}
                        />
                      ) : reading ? (
                        <p className="excerpt">{selected.note}</p>
                      ) : (
                        <button
                          className="open"
                          onClick={() => {
                            if (selected.kind === "pdf") read(true);
                            else
                              void run("Открываем текст…", async () => {
                                const id = generation.current;
                                const item = await request<Item>("material", {
                                  id: selected.id,
                                });
                                if (generation.current === id) {
                                  select({
                                    ...selected,
                                    ...item,
                                    section: selected.section,
                                    page: selected.page,
                                    excerpt: selected.excerpt,
                                  });
                                  read(true);
                                }
                              });
                          }}
                        >
                          <BookOpen />
                          {selected.page
                            ? "Открыть на странице " + selected.page
                            : selected.section
                              ? "Перейти к разделу"
                              : "Открыть материал"}
                        </button>
                      )}
                      <Related
                        id={selected.id}
                        items={items}
                        open={(item) => {
                          receive({
                            item,
                            query: "",
                            hits: [],
                            mode: "semantic",
                          });
                          document.querySelector("main")?.scrollTo(0, 0);
                        }}
                      />
                    </article>
                  )}
                </div>
              )}
            </>
          )}
        </div>
      </main>
      <dialog
        ref={modal}
        onCancel={(event) =>
          saving ? event.preventDefault() : setDialog(null)
        }
        aria-labelledby="heading"
      >
        <header>
          <h2 id="heading">
            {dialog &&
              {
                add: "Добавить материал",
                note: "Новая заметка",
                edit: "Редактирование заметки",
                import: "Импорт материалов",
                folders: "Подключённые папки",
                delete: "Удалить из библиотеки?",
                settings: "Настройки",
              }[dialog]}
          </h2>
          <button
            disabled={saving}
            aria-label="Закрыть"
            onClick={() => setDialog(null)}
          >
            <X />
          </button>
        </header>
        {dialog === "folders" && <Folders status={status} fail={setError} />}
        {dialog === "add" && (
          <>
            <button className="action" onClick={() => add()}>
              <FilePlus2 />
              Выбрать PDF, DOCX, Markdown или TXT
            </button>
            <button className="action" onClick={() => setDialog("note")}>
              <NotebookPen />
              Создать заметку
            </button>
            <button className="action" onClick={() => setDialog("folders")}>
              <FolderOpen />
              Подключить папку
            </button>
            <p>
              Можно выбрать несколько файлов или перетащить их в главное окно.
              Файлы остаются на месте. Memora хранит путь и извлечённый текст на
              этом компьютере.
            </p>
          </>
        )}
        {(dialog === "note" || dialog === "edit") && (
          <form
            key={dialog}
            onKeyDown={(e) => {
              if (e.ctrlKey && e.key === "Enter" && !saving) {
                e.preventDefault();
                e.currentTarget.requestSubmit();
              }
            }}
            onSubmit={(e) => {
              e.preventDefault();
              if (!saving) saveNote(new FormData(e.currentTarget));
            }}
          >
            <input
              name="title"
              defaultValue={dialog === "edit" ? selected?.title : ""}
              aria-label="Название"
              placeholder="Название (необязательно)"
            />
            <textarea
              name="text"
              defaultValue={dialog === "edit" ? selected?.note : ""}
              required
              aria-label="Текст заметки"
              placeholder="Текст заметки"
              rows={7}
            />
            <button className="primary" disabled={saving}>
              Сохранить
            </button>
          </form>
        )}
        {dialog === "delete" && selected && (
          <>
            <p>
              «{selected.title}» исчезнет из поиска.{" "}
              {selected.kind === "note"
                ? "Восстановить заметку будет нельзя."
                : "Исходный файл останется на диске."}
            </p>
            <button
              className="danger"
              disabled={saving}
              onClick={() =>
                void run("Удаляем…", async () => {
                  await request("delete", { id: selected.id });
                  setDialog(null);
                  library(await refresh());
                })
              }
            >
              Удалить
            </button>
          </>
        )}
        {dialog === "settings" && (
          <>
            <ShortcutSettings binding={binding} update={setBinding} />
            <label>
              Режим следующего поиска{" "}
              <select
                value={mode}
                onChange={(e) => setMode(e.target.value as Mode)}
              >
                {Object.entries(modes).map(([k, v]) => (
                  <option key={k} value={k}>
                    {v}
                  </option>
                ))}
              </select>
            </label>
            <p>
              История и режим поиска хранятся до выхода. Глобальное сочетание
              сохраняется на компьютере.
            </p>
            <button
              className="action"
              disabled={!history.length}
              onClick={() => remember([])}
            >
              Очистить историю запросов
            </button>
          </>
        )}
        {dialog && message}
      </dialog>
    </>
  );
}
createRoot(document.getElementById("root")!).render(
  getCurrentWindow().label === "quick" ? <Quick /> : <App />,
);

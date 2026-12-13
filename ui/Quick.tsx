import { useEffect, useRef, useState } from "react";
import { invoke } from "@tauri-apps/api/core";
import { listen } from "@tauri-apps/api/event";
import {
  ArrowUpRight,
  CornerDownLeft,
  Search,
  NotebookPen,
  File,
  FileText,
  FileType,
  FileCode2,
  StickyNote,
  X,
  ArrowRight,
  Check,
  Maximize2,
  History,
} from "lucide-react";
import { request, errorText, labels, type Result, type Item } from "./api";
import logo from "../logo.svg";
import "./quick.css";

export type Selection = {
  item: Item;
  query: string;
  hits: Item[];
  mode: string;
};
export type Binding = { value: string; registered: boolean };
export const control = (action: string, selection?: Selection) =>
  invoke<void>("quick_window", { action, selection });
export const shortcut = (value?: string) =>
  invoke<Binding>("shortcut", { value });
export const describe = (value: string) =>
  value.replace("Space", "Пробел").replaceAll("+", " + ");

export function ShortcutSettings({
  binding,
  update,
}: {
  binding: Binding;
  update: (b: Binding) => void;
}) {
  const [prefix, key] = binding.value.split(/\+(?=[^+]+$)/);
  const [mod, setMod] = useState(prefix || "Ctrl+Shift");
  const [code, setCode] = useState(key || "Space");
  const [info, setInfo] = useState("");
  const [saving, setSaving] = useState(false);
  async function save(next: string) {
    setSaving(true);
    try {
      const result = await shortcut(next);
      update(result);
      setInfo(next ? "Сочетание сохранено." : "Глобальная клавиша отключена.");
    } catch (e) {
      setInfo(
        e === "occupied"
          ? "Сочетание занято или недоступно в Windows. Выберите другое."
          : "Не удалось сохранить сочетание.",
      );
    } finally {
      setSaving(false);
    }
  }
  return (
    <div className="binding">
      <h3>Быстрый доступ</h3>
      <p>
        {binding.registered
          ? "Сейчас " + describe(binding.value)
          : binding.value
            ? "Сочетание " +
              describe(binding.value) +
              " недоступно. Выберите другое."
            : "Глобальная клавиша отключена."}
      </p>
      <div className="bindingFields">
        <select
          aria-label="Клавиши-модификаторы"
          value={mod}
          onChange={(e) => setMod(e.target.value)}
        >
          {["Ctrl+Shift", "Ctrl+Alt", "Alt+Shift"].map((m) => (
            <option value={m} key={m}>
              {describe(m)}
            </option>
          ))}
        </select>
        <span>+</span>
        <select
          aria-label="Основная клавиша"
          value={code}
          onChange={(e) => setCode(e.target.value)}
        >
          {["Space", ..."ABCDEFGHIJKLMNOPQRSTUVWXYZ"].map((k) => (
            <option key={k} value={k}>
              {describe(k)}
            </option>
          ))}
        </select>
        <button
          className="primary"
          disabled={saving}
          onClick={() => save(mod + "+" + code)}
        >
          Применить
        </button>
      </div>
      {info && <p role="status">{info}</p>}
      {!!binding.value && (
        <button
          className="deactivate"
          disabled={saving}
          onClick={() => save("")}
        >
          Отключить сочетание
        </button>
      )}
      <small>
        Работает и при свёрнутом окне. Закрытие главного окна завершает Memora.
      </small>
    </div>
  );
}

export function Quick() {
  const [tab, setTab] = useState<"search" | "note">("search");
  const [query, setQuery] = useState("");
  const [draft, setDraft] = useState("");
  const [items, setItems] = useState<Item[]>([]);
  const [index, setIndex] = useState(0);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [saving, setSaving] = useState(false);
  const [saved, setSaved] = useState(false);
  const [mode, setMode] = useState("semantic");
  const [active, setActive] = useState(false);
  const [revision, bump] = useState(0);
  const input = useRef<HTMLInputElement>(null);
  const text = useRef<HTMLTextAreaElement>(null);
  const list = useRef<HTMLDivElement>(null);
  const seq = useRef(0);
  const pendingEnter = useRef<string | null>(null);
  const q = query.trim();
  function focus() {
    requestAnimationFrame(() => {
      if (input.current) {
        input.current.focus();
        input.current.select();
      } else text.current?.focus();
    });
  }
  useEffect(() => {
    const show = () => {
      setActive(true);
      bump((n) => n + 1);
      focus();
    };
    const hide = () => {
      pendingEnter.current = null;
      setActive(false);
    };
    const handlers = [
      listen("quick-focus", show),
      listen("quick-hidden", hide),
      listen("library-changed", () => bump((n) => n + 1)),
    ];
    const activate = () => setActive(true);
    window.addEventListener("focus", activate);
    if (document.hasFocus()) show();
    return () => {
      window.removeEventListener("focus", activate);
      for (const h of handlers) void h.then((stop) => stop());
    };
  }, []);
  useEffect(() => {
    pendingEnter.current = null;
    focus();
    setError("");
    setSaved(false);
  }, [tab]);
  useEffect(() => {
    if (!active || tab !== "search") return;
    let disposed = false,
      previous: number | undefined;
    const timer = setInterval(async () => {
      try {
        const state = await request<{ revision: number }>("status");
        if (!disposed && previous !== undefined && previous !== state.revision)
          bump((n) => n + 1);
        previous = state.revision;
      } catch {}
    }, 2000);
    return () => {
      disposed = true;
      clearInterval(timer);
    };
  }, [active, tab]);
  useEffect(() => {
    const token = ++seq.current;
    if (!active || tab !== "search") return;
    setBusy(true);
    setError("");
    setItems([]);
    setIndex(0);
    const timer = setTimeout(
      async () => {
        try {
          const result = q
            ? await request<Result>("search", { query: q, mode: "semantic" })
            : {
                mode: "recent",
                hits: await request<Item[]>("recent"),
              };
          if (seq.current === token) {
            setMode(result.mode);
            setItems(result.hits);
            if (pendingEnter.current === q && result.hits.length) {
              void control("main", {
                item: result.hits[0],
                query: q,
                hits: result.hits,
                mode: result.mode,
              }).catch(() => setError("Не удалось открыть главное окно."));
            }
          }
        } catch (e) {
          if (seq.current === token) setError(errorText(e));
        } finally {
          if (seq.current === token) {
            pendingEnter.current = null;
            setBusy(false);
          }
        }
      },
      q ? 240 : 0,
    );
    return () => {
      clearTimeout(timer);
      seq.current++;
    };
  }, [q, active, tab, revision]);
  useEffect(() => {
    list.current?.children[index]?.scrollIntoView({ block: "nearest" });
  }, [index, items]);
  function open(item: Item) {
    void control("main", { item, query: q, hits: items, mode }).catch(() =>
      setError("Не удалось открыть главное окно."),
    );
  }
  async function save() {
    if (saving || !draft.trim()) return;
    setSaving(true);
    setError("");
    try {
      await request("note", { text: draft });
      setDraft("");
      setSaved(true);
      focus();
    } catch (e) {
      setError(errorText(e));
    } finally {
      setSaving(false);
    }
  }
  return (
    <div
      className="quick"
      onKeyDown={(e) => {
        if (e.nativeEvent.isComposing) return;
        if (e.key === "Escape") {
          e.preventDefault();
          void control("hide");
        }
        if (e.ctrlKey && e.code === "KeyN") {
          e.preventDefault();
          setTab(tab === "note" ? "search" : "note");
        }
        if (tab === "note" && e.ctrlKey && e.key === "Enter") {
          e.preventDefault();
          void save();
        }
      }}
    >
      <div
        className="quickHead"
        onMouseDown={(e) => {
          if (e.button === 0 && !(e.target as HTMLElement).closest("button"))
            void control("drag");
        }}
      >
        <img src={logo} alt="Memora" />
        <button
          aria-pressed={tab === "search"}
          onClick={() => setTab("search")}
        >
          <Search />
          Поиск
        </button>
        <button aria-pressed={tab === "note"} onClick={() => setTab("note")}>
          <NotebookPen />
          Заметка
        </button>
        <button
          className="expand"
          title="Открыть Memora"
          aria-label="Открыть Memora"
          onClick={() => void control("main")}
        >
          <Maximize2 />
        </button>
        <button
          title="Скрыть · Esc"
          aria-label="Скрыть"
          onClick={() => void control("hide")}
        >
          <X />
        </button>
      </div>
      {tab === "search" ? (
        <>
          <div className="quickInput">
            <Search />
            <input
              ref={input}
              value={query}
              aria-label="Быстрый поиск"
              placeholder="Что будем искать?"
              autoComplete="off"
              onChange={(e) => {
                pendingEnter.current = null;
                setQuery(e.target.value);
              }}
              onKeyDown={(e) => {
                if (e.nativeEvent.isComposing) return;
                if (e.key === "Enter" && busy) {
                  e.preventDefault();
                  pendingEnter.current = q;
                  return;
                }
                if (!items.length) return;
                if (e.key === "ArrowDown" || e.key === "ArrowUp") {
                  e.preventDefault();
                  setIndex(
                    (i) =>
                      (i + (e.key === "ArrowDown" ? 1 : -1) + items.length) %
                      items.length,
                  );
                }
                if (e.key === "Enter" && !busy) {
                  e.preventDefault();
                  open(items[index]);
                }
              }}
            />
            {query && (
              <button
                aria-label="Очистить запрос"
                onClick={() => {
                  setQuery("");
                  input.current?.focus();
                }}
              >
                <X />
              </button>
            )}
          </div>
          <div className="qCaption" role="status">
            {error ||
              (busy
                ? "Ищем…"
                : q
                  ? mode === "fts5"
                    ? "Модель недоступна · Поиск по словам"
                    : "По смыслу"
                  : "Недавние материалы")}
          </div>
          <div className="quickList" ref={list}>
            {items.map((item, i) => {
              const Glyph = {
                pdf: File,
                docx: FileType,
                md: FileCode2,
                txt: FileText,
                note: StickyNote,
              }[item.kind];
              return (
                <button
                  key={item.id}
                  aria-current={i === index ? "true" : undefined}
                  onFocus={() => setIndex(i)}
                  onClick={() => open(item)}
                >
                  <span className={"icon " + item.kind}>
                    <Glyph />
                  </span>
                  <span className="qText">
                    <b>{item.title}</b>
                    <small title={item.section || undefined}>
                      {item.section ? item.section + " · " : ""}
                      {item.excerpt || "Открыть материал"}
                    </small>
                  </span>
                  <small>
                    {item.page ? "Стр. " + item.page : labels[item.kind]}
                  </small>
                  {i === index ? <CornerDownLeft /> : <ArrowUpRight />}
                </button>
              );
            })}
            {!items.length && !busy && !error && (
              <div className="quickEmpty">
                {q ? <Search /> : <History />}
                {q
                  ? "Совпадений нет. Измените запрос."
                  : "Добавьте файл в Memora или создайте заметку."}
                <button onClick={() => setTab("note")}>
                  Создать заметку <ArrowRight />
                </button>
              </div>
            )}
          </div>
          <div className="qFoot">
            <span>↑ ↓ Выбор</span>
            <span>Enter Открыть</span>
            <span>Ctrl + N Заметка</span>
            <span>Esc Скрыть</span>
          </div>
        </>
      ) : (
        <>
          <textarea
            ref={text}
            value={draft}
            disabled={saving}
            onChange={(e) => {
              setDraft(e.target.value);
              setSaved(false);
            }}
            placeholder="Напишите или вставьте текст…"
            aria-label="Быстрая заметка"
          />
          <div className="qNoteFoot">
            <span role="status">
              {error ||
                (saved ? (
                  <>
                    <Check />
                    Сохранено в библиотеке
                  </>
                ) : (
                  "Первая строка станет названием"
                ))}
            </span>
            <button
              className="primary"
              disabled={saving || !draft.trim()}
              onClick={() => void save()}
            >
              Сохранить <small>Ctrl + Enter</small>
            </button>
          </div>
        </>
      )}
    </div>
  );
}

import { useState, useEffect } from "react";
import { ArrowUpRight, Pencil, Tags, Check, X } from "lucide-react";
import { request, errorText, labels, type Item } from "./api";

export function Category({
  item,
  refresh,
}: {
  item: Item;
  refresh: () => Promise<Item[]>;
}) {
  const [editing, edit] = useState(false);
  const [error, fail] = useState("");
  const [pending, save] = useState(false);
  if (!editing)
    return (
      <div className="topic">
        <Tags />
        {item.category || "Без категории"}
        {item.category_id && (
          <button
            aria-label="Переименовать категорию"
            title="Переименовать категорию для всех материалов"
            onClick={() => edit(true)}
          >
            <Pencil />
          </button>
        )}
      </div>
    );
  return (
    <form
      className="rename"
      onSubmit={async (e) => {
        e.preventDefault();
        const name = new FormData(e.currentTarget).get("name");
        save(true);
        try {
          await request("rename_category", { id: item.category_id, name });
          await refresh();
          edit(false);
          fail("");
        } catch (err) {
          fail(errorText(err));
        } finally {
          save(false);
        }
      }}
      onKeyDown={(e) => {
        if (e.key === "Escape" && !pending) {
          edit(false);
          fail("");
        }
      }}
    >
      <label>
        Название категории для всех материалов
        <input
          name="name"
          autoFocus
          required
          maxLength={48}
          defaultValue={item.category}
          onFocus={(e) => e.target.select()}
        />
      </label>
      <button disabled={pending} aria-label="Сохранить категорию">
        <Check />
      </button>
      <button
        disabled={pending}
        type="button"
        aria-label="Отменить переименование"
        onClick={() => {
          edit(false);
          fail("");
        }}
      >
        <X />
      </button>
      {error && <small role="alert">{error}</small>}
    </form>
  );
}

type Pair = Item & {
  origin: string;
  origin_page?: number;
  origin_section?: string | null;
};
type Matches = { hits: Pair[]; warning?: string };
export function Related({
  id,
  items,
  open,
}: {
  id: string;
  items: Item[];
  open: (item: Item) => void;
}) {
  const [data, set] = useState<Matches>();
  const [error, fail] = useState("");
  useEffect(() => {
    let active = true;
    set(undefined);
    const timer = setTimeout(() => {
      request<Matches>("related", { id })
        .then((r) => {
          if (active) {
            set(r);
            fail("");
          }
        })
        .catch((e) => {
          if (active) fail(errorText(e));
        });
    }, 120);
    return () => {
      active = false;
      clearTimeout(timer);
    };
  }, [id, items]);
  const place = (page?: number, section?: string | null) =>
    page ? " · стр. " + page : section ? " · " + section : "";
  return (
    <section className="related" aria-label="Похожие материалы">
      <h3>Похожие материалы</h3>
      {error ? (
        <small>{error}</small>
      ) : !data || data.warning === "pending" ? (
        <small>Сравниваем фрагменты…</small>
      ) : data.warning ? (
        <small>Для сравнения нужна локальная модель E5.</small>
      ) : !data.hits.length ? (
        <small>В библиотеке пока нет близких фрагментов.</small>
      ) : (
        data.hits.map((hit) => (
          <button key={hit.id} onClick={() => open(hit)}>
            <span className="matchTitle">
              <b>{hit.title}</b>
              <ArrowUpRight />
            </span>
            <span className="pair">
              <span>
                <small title={hit.origin_section || undefined}>
                  Этот материал{place(hit.origin_page, hit.origin_section)}
                </small>
                <span>{hit.origin}</span>
              </span>
              <span>
                <small title={hit.section || undefined}>
                  {labels[hit.kind]}
                  {place(hit.page, hit.section)}
                </small>
                <span>{hit.excerpt}</span>
              </span>
            </span>
          </button>
        ))
      )}
    </section>
  );
}

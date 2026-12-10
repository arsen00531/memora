import { useState, useEffect, useEffectEvent } from "react";
import {
  Folder,
  FolderPlus,
  RefreshCw,
  Unplug,
  LoaderCircle,
  CloudOff,
  X,
} from "lucide-react";
import { request, errorText } from "./api";

type Source = {
  id: string;
  path: string;
  online: number;
  count: number;
  issue: string | null;
};
type Activity = {
  folders: Source[];
  pending: number;
  total: number;
  revision: number;
  current: string | null;
  scanning: boolean;
  errors: { name: string; code: string }[];
};
const initial: Activity = {
  folders: [],
  pending: 0,
  total: 0,
  revision: 0,
  current: null,
  scanning: false,
  errors: [],
};

export function useActivity(onChange: () => Promise<boolean>) {
  const [status, setStatus] = useState(initial);
  const [failed, setFailed] = useState(false);
  const changed = useEffectEvent(onChange);
  useEffect(() => {
    let done = false,
      timer: number,
      revision = -1;
    async function poll() {
      let delay = 1500;
      try {
        const next = await request<Activity>("status");
        if (done) return;
        setFailed(false);
        setStatus(next);
        if (next.revision !== revision) {
          if (await changed()) revision = next.revision;
        }
        if (next.pending || next.scanning) delay = 550;
      } catch {
        if (!done) setFailed(true);
      } finally {
        if (!done) timer = window.setTimeout(poll, delay);
      }
    }
    void poll();
    return () => {
      done = true;
      clearTimeout(timer);
    };
  }, []);
  return { status, failed };
}

type Props = { status: Activity; fail: (text: string) => void };
export function ActivityBar({ status, fail }: Props) {
  const { pending, current, errors, total } = status;
  return (
    <>
      {(pending > 0 || current) && (
        <div className="work">
          <LoaderCircle className="spin" />
          <span role="status">
            {pending
              ? `Импорт · ${Math.min(total, total - pending + 1)} из ${total}`
              : "Индексация папки"}
            {current && <small>{current}</small>}
          </span>
          {pending > 0 && (
            <button
              onClick={() =>
                void request("cancel").catch((e) => fail(errorText(e)))
              }
            >
              Отменить импорт
            </button>
          )}
        </div>
      )}
      {!!errors.length && (
        <div role="alert">
          <span>
            {errors.map((e) => e.name + " — " + errorText(e.code)).join("\n")}
          </span>
          <button
            aria-label="Закрыть сообщение"
            onClick={() =>
              void request("dismiss").catch((e) => fail(errorText(e)))
            }
          >
            <X />
          </button>
        </div>
      )}
    </>
  );
}

export function Folders({ status, fail }: Props) {
  const [confirm, setConfirm] = useState("");
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState("");
  async function act(op: string, id?: string) {
    setBusy(true);
    setNotice("");
    try {
      const ok = await request(op, { id });
      if (ok)
        setNotice(
          op === "disconnect"
            ? "Папка отключена. Файлы остались на диске."
            : op === "rescan"
              ? "Проверка запрошена."
              : "Папка подключена. Можете закрыть окно и продолжить поиск.",
        );
      setConfirm("");
    } catch (e) {
      fail(errorText(e));
    } finally {
      setBusy(false);
    }
  }
  return (
    <div className="sources">
      <p>
        Memora отслеживает PDF и TXT во всех вложенных папках. Если удалить файл
        с диска, он исчезнет из поиска. Резервная копия не создаётся.
      </p>
      <div className="tools">
        <button
          className="primary"
          disabled={busy}
          onClick={() => void act("connect")}
        >
          <FolderPlus />
          Выбрать папку
        </button>
        {!!status.folders.length && (
          <button
            disabled={busy || status.scanning}
            onClick={() => void act("rescan")}
          >
            <RefreshCw />
            {status.scanning ? "Проверяем…" : "Проверить"}
          </button>
        )}
      </div>
      {status.scanning && status.current && !status.pending ? (
        <p role="status">Индексация · {status.current}</p>
      ) : (
        notice && <p role="status">{notice}</p>
      )}
      {status.folders.map((f) => (
        <div key={f.id} className="source">
          <div className="folderLine">
            {f.issue === "offline" ? <CloudOff /> : <Folder />}
            <div>
              <b>{f.path.split(/[\\/]/).pop()}</b>
              <small>{f.path}</small>
            </div>
            <button
              aria-label={"Отключить " + f.path}
              title="Отключить папку"
              disabled={busy}
              onClick={() => setConfirm(f.id)}
            >
              <Unplug />
            </button>
          </div>
          <small className={f.issue ? "warning" : ""}>
            {f.issue === "offline"
              ? "Нет доступа. Индекс сохранён. Повторим проверку автоматически."
              : !f.online
                ? "Проверяем доступ…"
                : `В индексе · ${f.count}`}
            {f.online && f.issue ? " · Не удалось обновить " + f.issue : ""}
          </small>
          {confirm === f.id && (
            <>
              <p>
                Убрать из поиска материалы, связанные только с этой папкой?
                Файлы на диске сохранятся.
              </p>
              <div className="tools">
                <button
                  className="danger"
                  disabled={busy}
                  onClick={() => void act("disconnect", f.id)}
                >
                  Отключить
                </button>
                <button onClick={() => setConfirm("")}>Отмена</button>
              </div>
            </>
          )}
        </div>
      ))}
    </div>
  );
}

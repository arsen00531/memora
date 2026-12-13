import { useEffect, useEffectEvent, useState } from "react";
import { listen } from "@tauri-apps/api/event";
import { Files } from "lucide-react";
import { request } from "./api";

export type Entry = { token: number; name: string };
export function DropTarget({
  blocked,
  receive,
  fail,
}: {
  blocked: boolean;
  receive: (files: Entry[]) => void;
  fail: (msg: string) => void;
}) {
  const [hover, setHover] = useState(false);
  const accept = useEffectEvent((entries: Entry[]) => {
    if (!blocked) {
      receive(entries);
      return;
    }
    for (const entry of entries)
      void request("discard", { token: entry.token }).catch(() => {});
    fail(
      "Дождитесь завершения операции или закройте диалог и перетащите файлы ещё раз.",
    );
  });
  useEffect(() => {
    const handlers = [
      listen<boolean>("file-hover", (e) => setHover(e.payload)),
      listen<Entry[]>("file-batch", (e) => accept(e.payload)),
    ];
    const ready = Promise.all(handlers);
    ready.catch(() =>
      fail("Перетаскивание недоступно. Используйте кнопку «Добавить»."),
    );
    return () => {
      for (const handler of handlers)
        void handler.then((stop) => stop()).catch(() => {});
    };
  }, [fail]);
  return hover && !blocked ? (
    <div className="drop">
      <Files />
      Отпустите PDF, DOCX, Markdown или TXT, чтобы добавить в библиотеку
    </div>
  ) : null;
}

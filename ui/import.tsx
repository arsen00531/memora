import { useEffect, useEffectEvent, useState } from "react";
import { listen } from "@tauri-apps/api/event";
import { Files } from "lucide-react";
import { request, errorText, type Item } from "./api";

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
      Отпустите PDF или TXT, чтобы добавить в библиотеку
    </div>
  ) : null;
}
export async function importFiles(
  entries: Entry[],
  progress: (text: string) => void,
) {
  const errors: string[] = [];
  let last: Item | undefined;
  for (const [index, entry] of entries.entries()) {
    progress(`Импортируем ${index + 1} из ${entries.length} · ${entry.name}`);
    try {
      last = await request<Item>("consume", { token: entry.token });
    } catch (err) {
      errors.push(entry.name + " — " + errorText(err));
    }
  }
  return { last, errors };
}

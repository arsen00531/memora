import { invoke } from "@tauri-apps/api/core";
export type Item = {
  id: string;
  linked?: number;
  category_id?: string;
  category?: string;
  version?: number;
  title: string;
  kind: "note" | "txt" | "pdf";
  status: string;
  excerpt?: string;
  page?: number;
  created_at?: string;
  note?: string;
  empty_pages?: number[];
};
export type Result = { hits: Item[]; mode: string; warning?: string };
export type Source = {
  id: string;
  path: string;
  online: number;
  count: number;
  issue: string | null;
};
export type Status = {
  folders: Source[];
  pending: number;
  total: number;
  revision: number;
  current: string | null;
  scanning: boolean;
  errors: { name: string; code: string }[];
  model?: "idle" | "loading" | "ready" | "unavailable";
};
export const request = <T>(op: string, args: object = {}) =>
  invoke<T>("request", { op, args });
export const labels = { pdf: "PDF", txt: "TXT", note: "Заметка" };
export function errorText(error: unknown) {
  return (
    (
      {
        FileNotFoundError:
          "Источник недоступен. Проверьте, где находится файл.",
        PermissionError: "Не удалось получить доступ к файлу.",
        encrypted_pdf: "PDF защищён паролем. Добавьте незашифрованную копию.",
        invalid_pdf: "Не удалось прочитать PDF.",
        invalid_encoding: "Не удалось определить кодировку текста.",
        empty_text: "В файле нет текста.",
        invalid_category: "Выберите уникальное название от 1 до 48 символов.",
        invalid_note: "Введите текст заметки.",
        invalid_folder: "Выберите отдельную папку, а не весь диск.",
        folder_managed:
          "Этот файл отслеживается. Управляйте источником в разделе «Папки».",
        note_missing:
          "Заметка больше не доступна. Скопируйте текст перед закрытием.",
        query_too_long: "Запрос слишком длинный. Сократите текст запроса.",
        engine: "Нет связи с поисковым ядром. Повторите действие.",
        unsupported_format: "Можно добавить PDF или TXT.",
      } as Record<string, string>
    )[String(error)] ?? "Не удалось выполнить действие. Повторите попытку."
  );
}

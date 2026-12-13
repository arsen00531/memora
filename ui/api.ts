import { invoke } from "@tauri-apps/api/core";
export type DocBlock =
  | { type: "p"; text: string }
  | { type: "table"; rows: string[][] };
export type DocSection = {
  section: string | null;
  heading: string | null;
  level: number;
  body: string;
  blocks?: DocBlock[];
};
export type Item = {
  id: string;
  linked?: number;
  category_id?: string;
  category?: string;
  version?: number;
  title: string;
  kind: "note" | "txt" | "pdf" | "md" | "docx";
  status: string;
  excerpt?: string;
  page?: number;
  section?: string | null;
  origin_section?: string | null;
  created_at?: string;
  note?: string;
  empty_pages?: number[];
  source_missing?: boolean;
  sections?: DocSection[];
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
export const labels: Record<Item["kind"], string> = {
  pdf: "PDF",
  docx: "DOCX",
  md: "MD",
  txt: "TXT",
  note: "Заметка",
};
export function errorText(error: unknown) {
  return (
    (
      {
        FileNotFoundError:
          "Источник недоступен. Проверьте, где находится файл.",
        PermissionError: "Не удалось получить доступ к файлу.",
        encrypted_pdf: "PDF защищён паролем. Добавьте незашифрованную копию.",
        invalid_pdf: "Не удалось прочитать PDF.",
        encrypted_docx:
          "DOCX защищён паролем. Добавьте незашифрованную копию.",
        invalid_docx:
          "Не удалось прочитать DOCX. Файл повреждён или имеет неподдерживаемую структуру.",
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
        unsupported_format: "Поддерживаются PDF, DOCX, Markdown (.md) и TXT.",
      } as Record<string, string>
    )[String(error)] ?? "Не удалось выполнить действие. Повторите попытку."
  );
}

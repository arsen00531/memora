import { useEffect, useRef, useState } from "react";
import { invoke } from "@tauri-apps/api/core";
import { ChevronLeft, ChevronRight } from "lucide-react";
import worker from "pdfjs-dist/build/pdf.worker.min.mjs?url";
import type { PDFDocumentProxy } from "pdfjs-dist";
export default function Pdf({ id, start }: { id: string; start: number }) {
  const [doc, setDoc] = useState<PDFDocumentProxy>();
  const [page, setPage] = useState(start);
  const [error, setError] = useState(false);
  const canvas = useRef<HTMLCanvasElement>(null);
  useEffect(() => {
    let dead = false,
      dispose = () => {};
    async function load() {
      const pdf = await import("pdfjs-dist");
      pdf.GlobalWorkerOptions.workerSrc = worker;
      const data = await invoke<ArrayBuffer>("pdf", { id });
      if (dead) return;
      const task = pdf.getDocument({
        data,
        isEvalSupported: false,
        useSystemFonts: true,
      } as Parameters<typeof pdf.getDocument>[0]);
      dispose = () => {
        void task.destroy();
      };
      const file = await task.promise;
      if (!dead) {
        setPage(Math.min(start, file.numPages));
        setDoc(file);
      }
    }
    load().catch(() => {
      if (!dead) setError(true);
    });
    return () => {
      dead = true;
      dispose();
    };
  }, [id, start]);
  useEffect(() => {
    if (!doc) return;
    let dead = false,
      cancel = () => {};
    doc
      .getPage(page)
      .then((p) => {
        if (dead) return;
        const el = canvas.current!;
        const scale = Math.min(2, 1800 / Math.max(p.view[2], p.view[3]));
        const viewport = p.getViewport({ scale });
        el.width = viewport.width;
        el.height = viewport.height;
        const render = p.render({ canvas: el, viewport });
        cancel = () => render.cancel();
        return render.promise;
      })
      .catch(() => {
        if (!dead) setError(true);
      });
    return () => {
      dead = true;
      cancel();
    };
  }, [doc, page]);
  if (error)
    return (
      <p role="alert">Не удалось показать PDF. Проверьте доступ к оригиналу.</p>
    );
  return doc ? (
    <>
      <div className="pager">
        <button
          aria-label="Предыдущая страница"
          disabled={page <= 1}
          onClick={() => setPage(page - 1)}
        >
          <ChevronLeft />
        </button>
        Страница {page} из {doc.numPages}
        <button
          aria-label="Следующая страница"
          disabled={page >= doc.numPages}
          onClick={() => setPage(page + 1)}
        >
          <ChevronRight />
        </button>
      </div>
      <canvas ref={canvas} aria-label={"Страница " + page} />
    </>
  ) : (
    <p role="status">Открываем PDF…</p>
  );
}

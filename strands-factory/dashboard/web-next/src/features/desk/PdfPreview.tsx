import { useEffect, useRef, useState } from "react";
import {
  getDocument,
  GlobalWorkerOptions,
  type PDFDocumentProxy,
} from "pdfjs-dist";
import worker from "pdfjs-dist/build/pdf.worker.min.mjs?url";
GlobalWorkerOptions.workerSrc = worker;

export default function PdfPreview({ blob }: { blob: Blob }) {
  const canvas = useRef<HTMLCanvasElement>(null);
  const [doc, setDoc] = useState<PDFDocumentProxy>(),
    [page, setPage] = useState(1),
    [error, setError] = useState("");
  useEffect(() => {
    let active = true;
    let task: ReturnType<typeof getDocument> | undefined;
    blob
      .arrayBuffer()
      .then((data) => {
        if (!active) return;
        task = getDocument({ data });
        return task.promise;
      })
      .then((pdf) => {
        if (active && pdf) setDoc(pdf);
      })
      .catch((e) => {
        if (active) setError(String(e));
      });
    return () => {
      active = false;
      if (task) void task.destroy();
    };
  }, [blob]);
  useEffect(() => {
    let active = true;
    let render:
      | ReturnType<Awaited<ReturnType<PDFDocumentProxy["getPage"]>>["render"]>
      | undefined;
    if (doc)
      doc
        .getPage(page)
        .then((p) => {
          if (!active || !canvas.current) return;
          const viewport = p.getViewport({
            scale: Math.min(2, 900 / p.getViewport({ scale: 1 }).width),
          });
          const c = canvas.current;
          c.width = viewport.width;
          c.height = viewport.height;
          render = p.render({ canvas: c, viewport });
          return render.promise;
        })
        .catch((e) => {
          if (active) setError(String(e));
        });
    return () => {
      active = false;
      render?.cancel();
    };
  }, [doc, page]);
  return (
    <div>
      {error ? (
        <p role="alert">{error}</p>
      ) : (
        <canvas ref={canvas} aria-label={"PDF page " + page} />
      )}
      {doc && (
        <nav aria-label="PDF pages">
          <button disabled={page <= 1} onClick={() => setPage(page - 1)}>
            Previous
          </button>{" "}
          {page} / {doc.numPages}{" "}
          <button
            disabled={page >= doc.numPages}
            onClick={() => setPage(page + 1)}
          >
            Next
          </button>
        </nav>
      )}
    </div>
  );
}

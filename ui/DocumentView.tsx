import { useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { AlertCircle, List } from "lucide-react";
import type { DocBlock, DocSection } from "./api";

const UNSAFE_SCHEME = /^\s*(?:javascript|vbscript|data)\s*:/i;
const TABLE_SEP = /^\s*\|?\s*:?-{3,}:?(?:\s*\|\s*:?-{3,}:?)*\s*\|?\s*$/;
const FENCE_OPEN = /^\s{0,3}(`{3,}|~{3,})/;
const ATX_HEADING = /^\s{0,3}(#{1,6})[ \t]+(.+?)(?:[ \t]+#+[ \t]*)?$/;
const HR_LINE = /^\s{0,3}(?:(?:-\s*){3,}|(?:\*\s*){3,}|(?:_\s*){3,})$/;
const QUOTE_LINE = /^\s{0,3}>\s?(.*)$/;
const UL_LINE = /^\s*[-*+]\s+(.*)$/;
const OL_LINE = /^\s*\d+[.)]\s+(.*)$/;
const TASK_PREFIX = /^\[([ xX])\]\s+(.*)$/;
const WORD_CHAR = /[A-Za-z0-9А-Яа-яЁё_]/;

function safeLinkTitle(url: string): string | undefined {
  const cleaned = url.replace(/[\u0000-\u001f\u007f]/g, "").trim();
  if (!cleaned || UNSAFE_SCHEME.test(cleaned)) return undefined;
  return cleaned;
}

function splitTableRow(line: string): string[] {
  let trimmed = line.trim();
  if (trimmed.startsWith("|")) trimmed = trimmed.slice(1);
  if (trimmed.endsWith("|")) trimmed = trimmed.slice(0, -1);
  return trimmed.split("|").map((cell) => cell.trim());
}

function isWordBoundaryBefore(text: string, idx: number): boolean {
  return idx === 0 || !WORD_CHAR.test(text[idx - 1]);
}

function isWordBoundaryAfter(text: string, idx: number): boolean {
  return idx >= text.length || !WORD_CHAR.test(text[idx]);
}

function renderInline(text: string, depth = 0): ReactNode[] {
  if (!text || depth > 4) return [text];
  const out: ReactNode[] = [];
  let buf = "";
  let i = 0;
  let key = 0;

  const flush = () => {
    if (buf) {
      out.push(buf);
      buf = "";
    }
  };

  while (i < text.length) {
    const ch = text[i];

    // Escaped punctuation
    if (ch === "\\" && i + 1 < text.length && /[\\`*_{}[\]()#+\-.!~|]/.test(text[i + 1])) {
      buf += text[i + 1];
      i += 2;
      continue;
    }

    // Inline code
    if (ch === "`") {
      let ticks = 1;
      while (i + ticks < text.length && text[i + ticks] === "`") ticks++;
      const delim = "`".repeat(ticks);
      const end = text.indexOf(delim, i + ticks);
      if (end !== -1) {
        flush();
        out.push(
          <code className="docInlineCode" key={`c${key++}`}>
            {text.slice(i + ticks, end)}
          </code>,
        );
        i = end + ticks;
        continue;
      }
    }

    // Image ![alt](url) -> safe text placeholder, never <img>
    if (ch === "!" && text[i + 1] === "[") {
      const closeBracket = text.indexOf("]", i + 2);
      if (closeBracket !== -1 && text[closeBracket + 1] === "(") {
        const closeParen = text.indexOf(")", closeBracket + 2);
        if (closeParen !== -1) {
          const alt = text.slice(i + 2, closeBracket).trim();
          flush();
          out.push(
            <span className="mdImage" key={`img${key++}`}>
              {alt ? `[Изображение: ${alt}]` : "[Изображение]"}
            </span>,
          );
          i = closeParen + 1;
          continue;
        }
      }
    }

    // Link [label](url) -> safe non-navigating span
    if (ch === "[") {
      const closeBracket = text.indexOf("]", i + 1);
      if (closeBracket !== -1 && text[closeBracket + 1] === "(") {
        const closeParen = text.indexOf(")", closeBracket + 2);
        if (closeParen !== -1) {
          const label = text.slice(i + 1, closeBracket);
          const url = text.slice(closeBracket + 2, closeParen);
          flush();
          out.push(
            <span
              className="mdLink"
              title={safeLinkTitle(url)}
              key={`lnk${key++}`}
            >
              {renderInline(label, depth + 1)}
            </span>,
          );
          i = closeParen + 1;
          continue;
        }
      }
    }

    // Strikethrough ~~text~~
    if (ch === "~" && text[i + 1] === "~") {
      const end = text.indexOf("~~", i + 2);
      if (end > i + 2) {
        flush();
        out.push(
          <del key={`d${key++}`}>
            {renderInline(text.slice(i + 2, end), depth + 1)}
          </del>,
        );
        i = end + 2;
        continue;
      }
    }

    // Strong **text** or __text__ (word-bounded for __)
    if (
      (ch === "*" && text[i + 1] === "*") ||
      (ch === "_" && text[i + 1] === "_" && isWordBoundaryBefore(text, i))
    ) {
      const delim = ch + ch;
      const end = text.indexOf(delim, i + 2);
      if (
        end > i + 2 &&
        (ch === "*" || isWordBoundaryAfter(text, end + 2))
      ) {
        flush();
        out.push(
          <strong key={`b${key++}`}>
            {renderInline(text.slice(i + 2, end), depth + 1)}
          </strong>,
        );
        i = end + 2;
        continue;
      }
    }

    // Emphasis *text* or _text_ (word-bounded for _ so snake_case stays intact)
    if (
      (ch === "*" && text[i + 1] !== "*") ||
      (ch === "_" && text[i + 1] !== "_" && isWordBoundaryBefore(text, i))
    ) {
      let end = text.indexOf(ch, i + 1);
      while (
        end !== -1 &&
        ((ch === "_" && !isWordBoundaryAfter(text, end + 1)) ||
          text[end + 1] === ch)
      ) {
        end = text.indexOf(ch, end + 1);
      }
      if (end > i + 1 && text[i + 1] !== " " && text[end - 1] !== " ") {
        flush();
        out.push(
          <em key={`e${key++}`}>
            {renderInline(text.slice(i + 1, end), depth + 1)}
          </em>,
        );
        i = end + 1;
        continue;
      }
    }

    buf += ch;
    i++;
  }

  flush();
  return out;
}

function renderTaskText(raw: string): ReactNode {
  const match = TASK_PREFIX.exec(raw);
  if (!match) return renderInline(raw);
  const checked = match[1].toLowerCase() === "x";
  return (
    <>
      <span className="mdCheck" aria-hidden="true">
        {checked ? "☑" : "☐"}
      </span>{" "}
      {renderInline(match[2])}
    </>
  );
}

function renderMarkdownBlocks(body: string): ReactNode[] {
  const lines = body.replace(/\r\n?/g, "\n").split("\n");
  const nodes: ReactNode[] = [];
  let i = 0;
  let key = 0;

  while (i < lines.length) {
    const line = lines[i];

    if (!line.trim()) {
      i++;
      continue;
    }

    // Fenced code block
    const fence = FENCE_OPEN.exec(line);
    if (fence) {
      const marker = fence[1];
      const closeRe = new RegExp(`^\\s{0,3}${marker[0]}{${marker.length},}\\s*$`);
      const codeLines: string[] = [];
      i++;
      while (i < lines.length && !closeRe.test(lines[i])) {
        codeLines.push(lines[i]);
        i++;
      }
      if (i < lines.length) i++;
      nodes.push(
        <pre className="docCode" key={`code${key++}`}>
          <code>{codeLines.join("\n")}</code>
        </pre>,
      );
      continue;
    }

    // ATX heading inside body
    const heading = ATX_HEADING.exec(line);
    if (heading) {
      const lvl = Math.min(heading[1].length, 6);
      nodes.push(
        <div
          className={"docHeading lvl" + lvl}
          role="heading"
          aria-level={Math.min(lvl + 2, 6)}
          key={`h${key++}`}
        >
          {renderInline(heading[2].trim())}
        </div>,
      );
      i++;
      continue;
    }

    // Horizontal rule
    if (HR_LINE.test(line)) {
      nodes.push(<hr className="docRule" key={`hr${key++}`} />);
      i++;
      continue;
    }

    // Blockquote
    if (QUOTE_LINE.test(line)) {
      const quoteLines: string[] = [];
      while (i < lines.length) {
        const m = QUOTE_LINE.exec(lines[i]);
        if (!m) break;
        quoteLines.push(m[1]);
        i++;
      }
      nodes.push(
        <blockquote className="docQuote" key={`q${key++}`}>
          {quoteLines.map((ql, idx) => (
            <p key={idx}>{renderInline(ql)}</p>
          ))}
        </blockquote>,
      );
      continue;
    }

    // Markdown table
    if (
      line.includes("|") &&
      i + 1 < lines.length &&
      TABLE_SEP.test(lines[i + 1])
    ) {
      const headCells = splitTableRow(line);
      const bodyRows: string[][] = [];
      i += 2;
      while (i < lines.length && lines[i].trim() && lines[i].includes("|")) {
        bodyRows.push(splitTableRow(lines[i]));
        i++;
      }
      nodes.push(
        <div className="docTableWrap" key={`tbl${key++}`}>
          <table className="docTable">
            <thead>
              <tr>
                {headCells.map((cell, ci) => (
                  <th key={ci}>{renderInline(cell)}</th>
                ))}
              </tr>
            </thead>
            {bodyRows.length > 0 && (
              <tbody>
                {bodyRows.map((row, ri) => (
                  <tr key={ri}>
                    {row.map((cell, ci) => (
                      <td key={ci}>{renderInline(cell)}</td>
                    ))}
                  </tr>
                ))}
              </tbody>
            )}
          </table>
        </div>,
      );
      continue;
    }

    // Unordered list
    if (UL_LINE.test(line)) {
      const items: string[] = [];
      while (i < lines.length) {
        const m = UL_LINE.exec(lines[i]);
        if (!m) break;
        items.push(m[1]);
        i++;
      }
      nodes.push(
        <ul className="docList" key={`ul${key++}`}>
          {items.map((item, idx) => (
            <li key={idx}>{renderTaskText(item)}</li>
          ))}
        </ul>,
      );
      continue;
    }

    // Ordered list
    if (OL_LINE.test(line)) {
      const items: string[] = [];
      while (i < lines.length) {
        const m = OL_LINE.exec(lines[i]);
        if (!m) break;
        items.push(m[1]);
        i++;
      }
      nodes.push(
        <ol className="docList" key={`ol${key++}`}>
          {items.map((item, idx) => (
            <li key={idx}>{renderTaskText(item)}</li>
          ))}
        </ol>,
      );
      continue;
    }

    // Paragraph (join contiguous plain lines)
    const paraLines: string[] = [];
    while (
      i < lines.length &&
      lines[i].trim() &&
      !FENCE_OPEN.test(lines[i]) &&
      !ATX_HEADING.test(lines[i]) &&
      !HR_LINE.test(lines[i]) &&
      !QUOTE_LINE.test(lines[i]) &&
      !UL_LINE.test(lines[i]) &&
      !OL_LINE.test(lines[i]) &&
      !(
        lines[i].includes("|") &&
        i + 1 < lines.length &&
        TABLE_SEP.test(lines[i + 1])
      )
    ) {
      paraLines.push(lines[i]);
      i++;
    }
    if (paraLines.length) {
      nodes.push(
        <p className="docPara" key={`p${key++}`}>
          {paraLines.map((pl, idx) => (
            <span key={idx}>
              {idx > 0 && <br />}
              {renderInline(pl)}
            </span>
          ))}
        </p>,
      );
    }
  }

  return nodes;
}

function renderDocxBlocks(blocks: DocBlock[]): ReactNode[] {
  return blocks.map((block, idx) => {
    if (block.type === "table") {
      const rows = block.rows.filter((r) => r.length > 0);
      if (!rows.length) return null;
      return (
        <div className="docTableWrap" key={`dt${idx}`}>
          <table className="docTable">
            <tbody>
              {rows.map((row, ri) => (
                <tr key={ri}>
                  {row.map((cell, ci) =>
                    ri === 0 && rows.length > 1 ? (
                      <th key={ci}>{cell}</th>
                    ) : (
                      <td key={ci}>{cell}</td>
                    ),
                  )}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      );
    }
    return (
      <p className="docPara" key={`dp${idx}`}>
        {block.text}
      </p>
    );
  });
}

function renderPlainParagraphs(body: string): ReactNode[] {
  return body
    .split(/\n{2,}/)
    .map((part) => part.trim())
    .filter(Boolean)
    .map((part, idx) => (
      <p className="docPara" key={`fp${idx}`}>
        {part}
      </p>
    ));
}

export default function DocumentView({
  kind,
  sections,
  note,
  sourceMissing,
  targetSection,
}: {
  kind: "md" | "docx";
  sections?: DocSection[];
  note?: string;
  sourceMissing?: boolean;
  targetSection?: string | null;
}) {
  const list = useMemo<DocSection[]>(() => {
    if (sections && sections.length > 0) return sections;
    if (note) {
      return [{ section: null, heading: null, level: 0, body: note }];
    }
    return [];
  }, [sections, note]);

  const toc = useMemo(
    () =>
      list
        .map((s, idx) => ({ idx, section: s.section, heading: s.heading }))
        .filter((entry): entry is { idx: number; section: string; heading: string | null } =>
          Boolean(entry.section),
        ),
    [list],
  );

  const initialIdx = useMemo(() => {
    if (!targetSection) return -1;
    return list.findIndex((s) => s.section === targetSection);
  }, [list, targetSection]);

  const [activeIdx, setActiveIdx] = useState(initialIdx);
  const sectionRefs = useRef<(HTMLElement | null)[]>([]);

  useEffect(() => {
    setActiveIdx(initialIdx);
    if (initialIdx >= 0) {
      const target = sectionRefs.current[initialIdx];
      target?.scrollIntoView({ block: "start" });
    }
  }, [initialIdx, list]);

  function jumpTo(idx: number) {
    setActiveIdx(idx);
    sectionRefs.current[idx]?.scrollIntoView({
      block: "start",
      behavior: "smooth",
    });
  }

  return (
    <div className="docView">
      {sourceMissing && (
        <div className="sourceNotice" role="status">
          <AlertCircle />
          <span>
            Исходный файл недоступен — показан текст из локального индекса.
          </span>
        </div>
      )}
      {toc.length >= 2 && (
        <div className="pager docToc">
          <List />
          <label htmlFor="doc-toc-select">Раздел</label>
          <select
            id="doc-toc-select"
            aria-label="Оглавление документа"
            value={activeIdx >= 0 ? String(activeIdx) : String(toc[0].idx)}
            onChange={(e) => jumpTo(Number(e.target.value))}
          >
            {toc.map((entry) => (
              <option key={entry.idx} value={entry.idx}>
                {entry.section}
              </option>
            ))}
          </select>
        </div>
      )}
      {list.map((sec, idx) => {
        const crumb =
          sec.section && sec.heading && sec.section !== sec.heading
            ? sec.section.slice(0, sec.section.lastIndexOf(" / "))
            : "";
        const lvl = Math.min(Math.max(sec.level || 1, 1), 6);
        return (
          <section
            key={idx}
            ref={(el) => {
              sectionRefs.current[idx] = el;
            }}
            className={
              idx === activeIdx ? "docSection active" : "docSection"
            }
          >
            {crumb && <small className="docCrumb">{crumb}</small>}
            {sec.heading && (
              <div
                className={"docHeading lvl" + lvl}
                role="heading"
                aria-level={Math.min(lvl + 2, 6)}
              >
                {sec.heading}
              </div>
            )}
            {kind === "docx" ? (
              sec.blocks && sec.blocks.length > 0 ? (
                renderDocxBlocks(sec.blocks)
              ) : (
                renderPlainParagraphs(sec.body)
              )
            ) : sourceMissing ? (
              renderPlainParagraphs(sec.body)
            ) : (
              renderMarkdownBlocks(sec.body)
            )}
          </section>
        );
      })}
    </div>
  );
}

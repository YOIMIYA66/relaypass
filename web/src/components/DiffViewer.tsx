import { useMemo, useState } from "react";
import { Columns2, AlignJustify } from "lucide-react";
import type { DiffHunk } from "../types";
import type { I18nKey } from "../i18n";

interface ParsedRow {
  oldNum: string;
  newNum: string;
  kind: "add" | "del" | "ctx" | "hunk" | "meta";
  text: string;
}

function parseHunkHeader(header: string): [number, number] {
  const m = /@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/.exec(header);
  if (!m) return [1, 1];
  return [Number(m[1]), Number(m[2])];
}

function hunksToRows(hunks: DiffHunk[]): ParsedRow[] {
  const rows: ParsedRow[] = [];
  for (const hunk of hunks) {
    let [oldLine, newLine] = parseHunkHeader(hunk.header);
    rows.push({ oldNum: "", newNum: "", kind: "hunk", text: hunk.header });
    for (const line of hunk.lines) {
      if (line.kind === "add") {
        rows.push({ oldNum: "", newNum: String(newLine++), kind: "add", text: line.text });
      } else if (line.kind === "del") {
        rows.push({ oldNum: String(oldLine++), newNum: "", kind: "del", text: line.text });
      } else if (line.kind === "ctx") {
        rows.push({ oldNum: String(oldLine++), newNum: String(newLine++), kind: "ctx", text: line.text });
      } else {
        rows.push({ oldNum: "", newNum: "", kind: "meta", text: line.text });
      }
    }
  }
  return rows;
}

export function rawTextToDiffRows(text: string): ParsedRow[] {
  const rows: ParsedRow[] = [];
  let oldLine = 1;
  let newLine = 1;
  let inHunk = false;
  for (const raw of text.split("\n")) {
    const line = raw.endsWith("\r") ? raw.slice(0, -1) : raw;
    if (line.startsWith("@@")) {
      [oldLine, newLine] = parseHunkHeader(line);
      inHunk = true;
      rows.push({ oldNum: "", newNum: "", kind: "hunk", text: line });
    } else if (line.startsWith("diff --git ") || line.startsWith("--- ") || line.startsWith("+++ ") || line.startsWith("index ")) {
      inHunk = false;
      rows.push({ oldNum: "", newNum: "", kind: "meta", text: line });
    } else if (inHunk && line.startsWith("+")) {
      rows.push({ oldNum: "", newNum: String(newLine++), kind: "add", text: line.slice(1) });
    } else if (inHunk && line.startsWith("-")) {
      rows.push({ oldNum: String(oldLine++), newNum: "", kind: "del", text: line.slice(1) });
    } else if (inHunk && line.startsWith(" ")) {
      rows.push({ oldNum: String(oldLine++), newNum: String(newLine++), kind: "ctx", text: line.slice(1) });
    } else {
      rows.push({ oldNum: "", newNum: String(newLine++), kind: "ctx", text: line });
    }
  }
  return rows;
}

function buildSplitPairs(rows: ParsedRow[]) {
  const pairs: Array<{ left: ParsedRow | null; right: ParsedRow | null; banner?: ParsedRow }> = [];
  let i = 0;
  while (i < rows.length) {
    const row = rows[i];
    if (row.kind === "hunk" || row.kind === "meta") {
      pairs.push({ left: null, right: null, banner: row });
      i += 1;
      continue;
    }
    if (row.kind === "ctx") {
      pairs.push({ left: row, right: row });
      i += 1;
      continue;
    }
    const dels: ParsedRow[] = [];
    const adds: ParsedRow[] = [];
    while (i < rows.length && (rows[i].kind === "del" || rows[i].kind === "add")) {
      if (rows[i].kind === "del") dels.push(rows[i]);
      else adds.push(rows[i]);
      i += 1;
    }
    const count = Math.max(dels.length, adds.length);
    for (let j = 0; j < count; j += 1) {
      pairs.push({ left: dels[j] ?? null, right: adds[j] ?? null });
    }
  }
  return pairs;
}

export function DiffViewer({
  hunks,
  rawText,
  title,
  t,
  defaultSplit = false,
}: {
  hunks?: DiffHunk[];
  rawText?: string;
  title?: string;
  t: (k: I18nKey) => string;
  defaultSplit?: boolean;
}) {
  const [split, setSplit] = useState(defaultSplit);
  const rows = useMemo(() => {
    if (hunks) return hunksToRows(hunks);
    if (rawText !== undefined) return rawTextToDiffRows(rawText);
    return [];
  }, [hunks, rawText]);

  const splitPairs = useMemo(() => (split ? buildSplitPairs(rows) : []), [rows, split]);

  return (
    <div className="acrylic-inset rounded-xl overflow-hidden">
      <div className="flex items-center justify-between gap-2 border-b border-[var(--border-subtle)] px-3 py-1.5">
        <span className="truncate font-mono-code text-xs text-[var(--ink-secondary)]">{title || "diff"}</span>
        <div className="inline-flex rounded-lg border border-[var(--border-subtle)] bg-[var(--acrylic-bg)] p-0.5 text-[11px]">
          <button
            type="button"
            onClick={() => setSplit(false)}
            className={`inline-flex items-center gap-1 rounded-md px-2 py-0.5 font-medium transition ${
              !split ? "pill-accent" : "text-[var(--ink-secondary)] hover:text-[var(--ink-primary)]"
            }`}
          >
            <AlignJustify className="h-3 w-3" />
            {t("diffUnified")}
          </button>
          <button
            type="button"
            onClick={() => setSplit(true)}
            className={`inline-flex items-center gap-1 rounded-md px-2 py-0.5 font-medium transition ${
              split ? "pill-accent" : "text-[var(--ink-secondary)] hover:text-[var(--ink-primary)]"
            }`}
          >
            <Columns2 className="h-3 w-3" />
            {t("diffSplit")}
          </button>
        </div>
      </div>

      <div className="scroller max-h-[540px] overflow-auto font-mono-code text-[12px] leading-5">
        {!split ? (
          <table className="w-full border-collapse">
            <tbody>
              {rows.map((row, idx) => {
                const rowCls =
                  row.kind === "add"
                    ? "diff-add"
                    : row.kind === "del"
                      ? "diff-del"
                      : row.kind === "hunk"
                        ? "diff-hunk"
                        : row.kind === "meta"
                          ? "text-[var(--ink-muted)]"
                          : "text-[var(--ink-primary)]";
                const prefix = row.kind === "add" ? "+" : row.kind === "del" ? "-" : row.kind === "ctx" ? " " : "";
                return (
                  <tr key={idx} className={rowCls}>
                    <td className="w-10 select-none border-r border-[var(--border-subtle)] px-2 text-right text-[11px] opacity-65 tabular-nums">
                      {row.oldNum}
                    </td>
                    <td className="w-10 select-none border-r border-[var(--border-subtle)] px-2 text-right text-[11px] opacity-65 tabular-nums">
                      {row.newNum}
                    </td>
                    <td className="w-5 select-none text-center opacity-75">{prefix}</td>
                    <td className="whitespace-pre px-2">{row.text}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        ) : (
          <table className="w-full table-fixed border-collapse">
            <tbody>
              {splitPairs.map((pair, idx) => {
                if (pair.banner) {
                  return (
                    <tr
                      key={idx}
                      className={pair.banner.kind === "hunk" ? "diff-hunk" : "text-[var(--ink-muted)]"}
                    >
                      <td colSpan={4} className="whitespace-pre px-3 py-0.5 text-[11px]">
                        {pair.banner.text}
                      </td>
                    </tr>
                  );
                }
                const lCls = pair.left?.kind === "del" ? "diff-del" : "text-[var(--ink-primary)]";
                const rCls = pair.right?.kind === "add" ? "diff-add" : "text-[var(--ink-primary)]";
                return (
                  <tr key={idx} className="border-b border-transparent">
                    <td className={`w-10 select-none border-r border-[var(--border-subtle)] px-1.5 text-right text-[11px] opacity-60 tabular-nums ${lCls}`}>
                      {pair.left?.oldNum ?? ""}
                    </td>
                    <td className={`w-1/2 overflow-x-hidden whitespace-pre-wrap break-all border-r border-[var(--border-subtle)] px-2 ${lCls}`}>
                      {pair.left?.text ?? ""}
                    </td>
                    <td className={`w-10 select-none border-r border-[var(--border-subtle)] px-1.5 text-right text-[11px] opacity-60 tabular-nums ${rCls}`}>
                      {pair.right?.newNum ?? ""}
                    </td>
                    <td className={`w-1/2 overflow-x-hidden whitespace-pre-wrap break-all px-2 ${rCls}`}>
                      {pair.right?.text ?? ""}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        )}
      </div>
    </div>
  );
}

import { Fragment, useMemo, useState } from "react";
import { AlignJustify, Check, Columns2, Copy, MessageSquarePlus, Plus, Trash2 } from "lucide-react";
import type { AnnotationSeverity, AnnotationSide, DiffAnnotation, DiffHunk } from "../types";
import type { Translator } from "../i18n";
import { AcrylicSelect } from "./AcrylicSelect";
import { Badge } from "./Badge";
import { SegmentedControl } from "./SegmentedControl";

interface ParsedRow {
  oldNum: string;
  newNum: string;
  kind: "add" | "del" | "ctx" | "hunk" | "meta";
  text: string;
}

interface ComposerAnchor {
  side: AnnotationSide;
  line: number;
  excerpt: string;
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
      } else if (line.kind === "ctx" || line.kind === "context") {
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
    } else if (
      line.startsWith("diff --git ") ||
      line.startsWith("--- ") ||
      line.startsWith("+++ ") ||
      line.startsWith("index ")
    ) {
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

function severityTone(sev: AnnotationSeverity): "err" | "warn" | "neutral" {
  if (sev === "P0" || sev === "P1") return "err";
  if (sev === "P2") return "warn";
  return "neutral";
}

function anchorKey(side: AnnotationSide, line: number): string {
  return `${side}:${line}`;
}

export function DiffViewer({
  hunks,
  rawText,
  title,
  t,
  defaultSplit = false,
  annotations,
  onCreateAnnotation,
  onDeleteAnnotation,
  annotatingBusy = false,
}: {
  hunks?: DiffHunk[];
  rawText?: string;
  title?: string;
  t: Translator;
  defaultSplit?: boolean;
  annotations?: DiffAnnotation[];
  onCreateAnnotation?: (payload: {
    side: AnnotationSide;
    line: number;
    severity: AnnotationSeverity;
    behavior_tag: string;
    comment: string;
    line_excerpt: string;
  }) => Promise<boolean>;
  onDeleteAnnotation?: (annotationId: string) => Promise<void>;
  annotatingBusy?: boolean;
}) {
  const [split, setSplit] = useState(defaultSplit);
  const [copiedDiff, setCopiedDiff] = useState(false);
  const [composer, setComposer] = useState<ComposerAnchor | null>(null);
  const [severity, setSeverity] = useState<AnnotationSeverity>("P1");
  const [behaviorTag, setBehaviorTag] = useState<string>("");
  const [comment, setComment] = useState("");
  const [saving, setSaving] = useState(false);

  const canAnnotate = Boolean(onCreateAnnotation);

  const rows = useMemo(() => {
    if (hunks) return hunksToRows(hunks);
    if (rawText !== undefined) return rawTextToDiffRows(rawText);
    return [];
  }, [hunks, rawText]);

  const plainDiffText = useMemo(() => {
    if (rawText !== undefined) return rawText;
    return rows
      .map((r) => {
        const prefix = r.kind === "add" ? "+" : r.kind === "del" ? "-" : r.kind === "ctx" ? " " : "";
        return `${prefix}${r.text}`;
      })
      .join("\n");
  }, [rawText, rows]);

  const annotationsByKey = useMemo(() => {
    const map = new Map<string, DiffAnnotation[]>();
    for (const ann of annotations ?? []) {
      const k = anchorKey(ann.side, ann.line);
      const list = map.get(k);
      if (list) list.push(ann);
      else map.set(k, [ann]);
    }
    return map;
  }, [annotations]);

  const unanchoredAnnotations = useMemo(() => {
    if (!annotations || annotations.length === 0) return [];
    const shownKeys = new Set<string>();
    for (const r of rows) {
      if (r.oldNum) shownKeys.add(anchorKey("old", Number(r.oldNum)));
      if (r.newNum) shownKeys.add(anchorKey("new", Number(r.newNum)));
    }
    return annotations.filter((ann) => !shownKeys.has(anchorKey(ann.side, ann.line)));
  }, [annotations, rows]);

  const handleCopyDiff = async () => {
    if (!plainDiffText) return;
    try {
      await navigator.clipboard.writeText(plainDiffText);
      setCopiedDiff(true);
      window.setTimeout(() => setCopiedDiff(false), 1600);
    } catch {
      // ignore clipboard errors
    }
  };

  const openComposer = (side: AnnotationSide, lineStr: string, text: string) => {
    if (!canAnnotate || !lineStr) return;
    const lineNum = Number(lineStr);
    if (!Number.isFinite(lineNum) || lineNum < 1) return;
    setComposer({ side, line: lineNum, excerpt: text.slice(0, 480) });
    setSeverity("P1");
    setBehaviorTag("");
    setComment("");
  };

  const handleSave = async () => {
    if (!composer || !onCreateAnnotation || !comment.trim() || saving) return;
    setSaving(true);
    try {
      const ok = await onCreateAnnotation({
        side: composer.side,
        line: composer.line,
        severity,
        behavior_tag: behaviorTag,
        comment: comment.trim(),
        line_excerpt: composer.excerpt,
      });
      if (ok) {
        setComposer(null);
        setComment("");
        setBehaviorTag("");
      }
    } finally {
      setSaving(false);
    }
  };

  const splitPairs = useMemo(() => (split ? buildSplitPairs(rows) : []), [rows, split]);
  const modeOptions = useMemo(
    () => [
      {
        value: "unified" as const,
        label: (
          <>
            <AlignJustify className="h-3 w-3 shrink-0" />
            <span>{t("diffUnified")}</span>
          </>
        ),
      },
      {
        value: "split" as const,
        label: (
          <>
            <Columns2 className="h-3 w-3 shrink-0" />
            <span>{t("diffSplit")}</span>
          </>
        ),
      },
    ],
    [t],
  );

  const severityOptions = useMemo(
    () => [
      { value: "P0" as const, label: "P0" },
      { value: "P1" as const, label: "P1" },
      { value: "P2" as const, label: "P2" },
      { value: "P3" as const, label: "P3" },
    ],
    [],
  );

  const tagOptions = useMemo(
    () => [
      { value: "", label: t("annotTagNone") },
      { value: "gate_bypass", label: t("annotTagGateBypass") },
      { value: "scope_creep", label: t("annotTagScopeCreep") },
      { value: "missing_validation", label: t("annotTagMissingValidation") },
      { value: "security_boundary", label: t("annotTagSecurityBoundary") },
      { value: "regression", label: t("annotTagRegression") },
      { value: "other", label: t("annotTagOther") },
    ],
    [t],
  );

  const renderAnnotationCard = (ann: DiffAnnotation) => (
    <div
      key={ann.annotation_id}
      data-severity={ann.severity}
      className="diff-annot-card panel-enter rounded-xl px-3 py-2 font-sans text-xs"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-1.5">
          <Badge tone={severityTone(ann.severity)}>{ann.severity}</Badge>
          <span className="font-mono-code text-[11px] text-[var(--ink-muted)] tabular-nums">
            L{ann.line} ({ann.side})
          </span>
          {ann.behavior_tag && (
            <span className="pill-accent rounded-md px-1.5 py-0.5 font-mono-code text-[10px]">
              tag:{ann.behavior_tag}
            </span>
          )}
          <Badge tone={ann.status === "open" ? "accent" : "neutral"}>
            {ann.status === "open" ? t("annotOpenStatus") : t("annotSubmittedStatus")}
          </Badge>
        </div>
        {ann.status === "open" && onDeleteAnnotation && (
          <button
            type="button"
            disabled={annotatingBusy}
            onClick={() => void onDeleteAnnotation(ann.annotation_id)}
            aria-label={t("annotDelete")}
            title={t("annotDelete")}
            className="btn-acrylic inline-flex h-6 w-6 items-center justify-center rounded-lg text-[var(--ink-muted)] hover:text-[var(--err-ink)]"
          >
            <Trash2 className="h-3 w-3" />
          </button>
        )}
      </div>
      <p className="wrap-anywhere mt-1.5 whitespace-pre-wrap text-[12.5px] leading-relaxed text-[var(--ink-primary)]">
        {ann.comment}
      </p>
    </div>
  );

  const renderComposerRow = (colSpan: number) => {
    if (!composer) return null;
    return (
      <tr>
        <td colSpan={colSpan} className="bg-[var(--acrylic-inset)] p-0">
          <div className="diff-annot-sticky px-3 py-2.5">
            <div className="diff-annot-composer panel-enter space-y-2.5 rounded-xl p-3 font-sans text-xs">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex flex-wrap items-center gap-2">
                  <span className="inline-flex items-center gap-1 font-medium text-[var(--accent-ink)]">
                    <MessageSquarePlus className="h-3.5 w-3.5" />
                    {t("annotAdd")}
                  </span>
                  <span className="font-mono-code text-[11px] text-[var(--ink-muted)] tabular-nums">
                    {title || "diff"}:{composer.line} ({composer.side})
                  </span>
                </div>
                <div className="flex flex-wrap items-center gap-2">
                  <SegmentedControl
                    options={severityOptions}
                    value={severity}
                    onChange={setSeverity}
                    size="xs"
                  />
                  <div className="min-w-[180px] flex-1 sm:flex-none sm:w-52">
                    <AcrylicSelect
                      value={behaviorTag}
                      onChange={setBehaviorTag}
                      options={tagOptions}
                      ariaLabel={t("annotTagNone")}
                    />
                  </div>
                </div>
              </div>
              <textarea
                value={comment}
                onChange={(e) => setComment(e.target.value)}
                onKeyDown={(e) => {
                  if ((e.metaKey || e.ctrlKey) && e.key === "Enter") {
                    e.preventDefault();
                    void handleSave();
                  } else if (e.key === "Escape") {
                    e.preventDefault();
                    setComposer(null);
                  }
                }}
                rows={2}
                autoFocus
                placeholder={t("annotPlaceholder")}
                className="field-acrylic w-full resize-y rounded-xl px-3 py-2 text-[13px] leading-relaxed text-[var(--ink-primary)]"
              />
              <div className="flex justify-end gap-2">
                <button
                  type="button"
                  onClick={() => setComposer(null)}
                  className="btn-acrylic rounded-xl px-3 py-1 text-xs font-medium"
                >
                  {t("cancel")}
                </button>
                <button
                  type="button"
                  disabled={saving || annotatingBusy || !comment.trim()}
                  onClick={() => void handleSave()}
                  className="btn-primary rounded-xl px-3.5 py-1 text-xs font-medium"
                >
                  {t("annotSave")}
                </button>
              </div>
            </div>
          </div>
        </td>
      </tr>
    );
  };

  return (
    <div className="acrylic-inset rounded-xl overflow-hidden">
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--border-subtle)] px-3 py-1.5">
        <div className="flex min-w-0 items-center gap-2">
          <span className="min-w-0 truncate font-mono-code text-xs text-[var(--ink-secondary)]" title={title || "diff"}>
            {title || "diff"}
          </span>
          {canAnnotate && (
            <span className="hidden text-[11px] text-[var(--ink-muted)] sm:inline">{t("annotHint")}</span>
          )}
        </div>
        <div className="flex items-center gap-1.5">
          <button
            type="button"
            onClick={handleCopyDiff}
            aria-label={copiedDiff ? t("copied") : t("copyDiff")}
            title={copiedDiff ? t("copied") : t("copyDiff")}
            className="btn-acrylic inline-flex h-7 w-7 items-center justify-center rounded-lg text-[var(--ink-secondary)]"
          >
            <span className="copy-morph-wrap" aria-hidden="true">
              <Copy className="copy-morph-icon h-3 w-3" data-shown={!copiedDiff} />
              <Check className="copy-morph-icon h-3 w-3 text-[var(--ok-ink)]" data-shown={copiedDiff} />
            </span>
          </button>
          <SegmentedControl
            options={modeOptions}
            value={split ? "split" : "unified"}
            onChange={(mode) => setSplit(mode === "split")}
            size="xs"
          />
        </div>
      </div>

      <div className="diff-scroll-wrap scroller max-h-[540px] overflow-auto font-mono-code text-[12.5px] leading-[1.6]">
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
                const targetSide: AnnotationSide | null =
                  row.kind === "del" ? "old" : row.newNum ? "new" : row.oldNum ? "old" : null;
                const targetLineStr = targetSide === "old" ? row.oldNum : targetSide === "new" ? row.newNum : "";
                const rowAnns = [
                  ...(row.oldNum && row.kind === "del" ? (annotationsByKey.get(anchorKey("old", Number(row.oldNum))) ?? []) : []),
                  ...(row.oldNum && row.kind === "ctx" ? (annotationsByKey.get(anchorKey("old", Number(row.oldNum))) ?? []) : []),
                  ...(row.newNum ? (annotationsByKey.get(anchorKey("new", Number(row.newNum))) ?? []) : []),
                ];
                const composerMatches =
                  composer !== null &&
                  ((composer.side === "old" && row.oldNum === String(composer.line)) ||
                    (composer.side === "new" && row.newNum === String(composer.line)));

                return (
                  <Fragment key={idx}>
                    <tr className={`diff-line-row ${rowCls}`}>
                      <td className="w-12 select-none border-r border-[var(--border-subtle)] px-1.5 text-right text-[11px] opacity-70 tabular-nums">
                        {canAnnotate && row.oldNum ? (
                          <button
                            type="button"
                            onClick={() => openComposer("old", row.oldNum, row.text)}
                            title={`${t("annotAdd")} (old L${row.oldNum})`}
                            className="diff-gutter-btn"
                          >
                            <Plus className="diff-gutter-plus h-3 w-3 shrink-0" />
                            <span>{row.oldNum}</span>
                          </button>
                        ) : (
                          row.oldNum
                        )}
                      </td>
                      <td className="w-12 select-none border-r border-[var(--border-subtle)] px-1.5 text-right text-[11px] opacity-70 tabular-nums">
                        {canAnnotate && row.newNum ? (
                          <button
                            type="button"
                            onClick={() => openComposer("new", row.newNum, row.text)}
                            title={`${t("annotAdd")} (new L${row.newNum})`}
                            className="diff-gutter-btn"
                          >
                            <Plus className="diff-gutter-plus h-3 w-3 shrink-0" />
                            <span>{row.newNum}</span>
                          </button>
                        ) : (
                          row.newNum
                        )}
                      </td>
                      <td className="w-5 select-none text-center opacity-75">
                        {canAnnotate && targetSide && targetLineStr ? (
                          <button
                            type="button"
                            onClick={() => openComposer(targetSide, targetLineStr, row.text)}
                            aria-label={`${t("annotAdd")} L${targetLineStr}`}
                            className="w-full cursor-pointer border-0 bg-transparent p-0 text-inherit"
                          >
                            {prefix}
                          </button>
                        ) : (
                          prefix
                        )}
                      </td>
                      <td className="whitespace-pre px-2">{row.text}</td>
                    </tr>
                    {rowAnns.length > 0 && (
                      <tr>
                        <td colSpan={4} className="bg-[var(--acrylic-inset)] p-0">
                          <div className="diff-annot-sticky space-y-1.5 px-3 py-2">{rowAnns.map(renderAnnotationCard)}</div>
                        </td>
                      </tr>
                    )}
                    {composerMatches && renderComposerRow(4)}
                  </Fragment>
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
                const pairAnns = [
                  ...(pair.left?.oldNum ? (annotationsByKey.get(anchorKey("old", Number(pair.left.oldNum))) ?? []) : []),
                  ...(pair.right?.newNum ? (annotationsByKey.get(anchorKey("new", Number(pair.right.newNum))) ?? []) : []),
                ];
                const composerMatches =
                  composer !== null &&
                  ((composer.side === "old" && pair.left?.oldNum === String(composer.line)) ||
                    (composer.side === "new" && pair.right?.newNum === String(composer.line)));

                return (
                  <Fragment key={idx}>
                    <tr className="diff-line-row border-b border-transparent">
                      <td
                        className={`w-12 select-none border-r border-[var(--border-subtle)] px-1.5 text-right text-[11px] opacity-65 tabular-nums ${lCls}`}
                      >
                        {canAnnotate && pair.left?.oldNum ? (
                          <button
                            type="button"
                            onClick={() => openComposer("old", pair.left!.oldNum, pair.left!.text)}
                            title={`${t("annotAdd")} (old L${pair.left.oldNum})`}
                            className="diff-gutter-btn"
                          >
                            <Plus className="diff-gutter-plus h-3 w-3 shrink-0" />
                            <span>{pair.left.oldNum}</span>
                          </button>
                        ) : (
                          (pair.left?.oldNum ?? "")
                        )}
                      </td>
                      <td
                        className={`w-1/2 overflow-x-hidden whitespace-pre-wrap break-all border-r border-[var(--border-subtle)] px-2 ${lCls}`}
                      >
                        {pair.left?.text ?? ""}
                      </td>
                      <td
                        className={`w-12 select-none border-r border-[var(--border-subtle)] px-1.5 text-right text-[11px] opacity-65 tabular-nums ${rCls}`}
                      >
                        {canAnnotate && pair.right?.newNum ? (
                          <button
                            type="button"
                            onClick={() => openComposer("new", pair.right!.newNum, pair.right!.text)}
                            title={`${t("annotAdd")} (new L${pair.right.newNum})`}
                            className="diff-gutter-btn"
                          >
                            <Plus className="diff-gutter-plus h-3 w-3 shrink-0" />
                            <span>{pair.right.newNum}</span>
                          </button>
                        ) : (
                          (pair.right?.newNum ?? "")
                        )}
                      </td>
                      <td className={`w-1/2 overflow-x-hidden whitespace-pre-wrap break-all px-2 ${rCls}`}>
                        {pair.right?.text ?? ""}
                      </td>
                    </tr>
                    {pairAnns.length > 0 && (
                      <tr>
                        <td colSpan={4} className="bg-[var(--acrylic-inset)] p-0">
                          <div className="diff-annot-sticky space-y-1.5 px-3 py-2">{pairAnns.map(renderAnnotationCard)}</div>
                        </td>
                      </tr>
                    )}
                    {composerMatches && renderComposerRow(4)}
                  </Fragment>
                );
              })}
            </tbody>
          </table>
        )}
      </div>

      {unanchoredAnnotations.length > 0 && (
        <div className="space-y-2 border-t border-[var(--border-subtle)] p-3 font-sans">
          <div className="text-[11px] font-semibold text-[var(--ink-secondary)]">{t("annotUnanchored")}</div>
          <div className="space-y-1.5">{unanchoredAnnotations.map(renderAnnotationCard)}</div>
        </div>
      )}
    </div>
  );
}

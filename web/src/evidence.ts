import type { DecisionRecord, InboxTicket } from "./types";

export type EvidenceStatus = "cited" | "uncited" | "unverified";

export interface EvidenceRef {
  kind: "job" | "artifact" | "seq" | "path";
  raw: string;
  normalized: string;
}

export interface EvidenceCheck {
  status: EvidenceStatus;
  refs: EvidenceRef[];
  unverified: EvidenceRef[];
}

export interface EvidenceContext {
  knownJobIds?: ReadonlySet<string>;
  knownArtifactIds?: ReadonlySet<string>;
  knownPaths?: readonly string[];
  maxSeq?: number;
}

const URL_RE = /\bhttps?:\/\/[^\s)>\]]+/gi;
const JOB_RE = /\b(?:job|cyc|run)-[A-Za-z0-9_.-]{4,}\b/g;
const ARTIFACT_RE = /\bart-[A-Za-z0-9_.-]{4,}\b/g;
const SEQ_RE = /\bseq[:=\s#]+(\d{1,6})\b/gi;
const PATH_RE =
  /(?:^|[\s(`'"[,])((?:\.{1,2}\/)?(?:[A-Za-z0-9_.-]+\/)+[A-Za-z0-9_.-]+\.[A-Za-z0-9]{1,8}(?::\d+(?::\d+)?|#L\d+(?:-L?\d+)?)?|[A-Za-z0-9_.-]+\.(?:py|ts|tsx|js|jsx|mjs|cjs|json|toml|yaml|yml|md|css|html|sh|ps1|go|rs)(?::\d+(?::\d+)?|#L\d+(?:-L?\d+)?))(?=$|[\s)`'".,;\]])/g;

function normalizePath(raw: string): string {
  const withoutLoc = raw.replace(/:\d+(?::\d+)?$/, "").replace(/#L\d+(?:-L?\d+)?$/i, "");
  return withoutLoc.replace(/\\/g, "/").replace(/^\.\//, "");
}

function matchesKnownPath(candidate: string, knownNormalized: readonly string[]): boolean {
  const lower = candidate.toLowerCase();
  return knownNormalized.some((k) => {
    const kl = k.toLowerCase();
    return kl === lower || kl.endsWith(`/${lower}`) || lower.endsWith(`/${kl}`);
  });
}

export function extractEvidenceRefs(text: string): EvidenceRef[] {
  if (!text) return [];
  const cleaned = text.replace(URL_RE, " ");
  const refs: EvidenceRef[] = [];
  const seen = new Set<string>();
  const push = (kind: EvidenceRef["kind"], raw: string, normalized: string) => {
    const key = `${kind}:${normalized}`;
    if (seen.has(key)) return;
    seen.add(key);
    refs.push({ kind, raw, normalized });
  };

  for (const m of cleaned.matchAll(JOB_RE)) {
    const raw = m[0].replace(/[.,;]+$/, "");
    push("job", raw, raw);
  }
  for (const m of cleaned.matchAll(ARTIFACT_RE)) {
    const raw = m[0].replace(/[.,;]+$/, "");
    push("artifact", raw, raw);
  }
  for (const m of cleaned.matchAll(SEQ_RE)) {
    push("seq", m[0].trim(), m[1]);
  }
  for (const m of cleaned.matchAll(PATH_RE)) {
    const raw = m[1];
    const norm = normalizePath(raw);
    if (norm && !norm.startsWith("..")) {
      push("path", raw, norm);
    }
  }
  return refs;
}

function verifyRefs(refs: EvidenceRef[], ctx: EvidenceContext): EvidenceRef[] {
  const knownPaths =
    ctx.knownPaths && ctx.knownPaths.length > 0 ? ctx.knownPaths.map((p) => normalizePath(p)) : null;
  const unverified: EvidenceRef[] = [];

  for (const ref of refs) {
    if (ref.kind === "job" && ctx.knownJobIds && !ctx.knownJobIds.has(ref.normalized)) {
      unverified.push(ref);
    } else if (ref.kind === "artifact" && ctx.knownArtifactIds && !ctx.knownArtifactIds.has(ref.normalized)) {
      unverified.push(ref);
    } else if (ref.kind === "seq" && ctx.maxSeq !== undefined) {
      const n = Number.parseInt(ref.normalized, 10);
      if (!Number.isInteger(n) || n <= 0 || n > ctx.maxSeq) {
        unverified.push(ref);
      }
    } else if (ref.kind === "path" && knownPaths && !matchesKnownPath(ref.normalized, knownPaths)) {
      unverified.push(ref);
    }
  }
  return unverified;
}

export function checkFindingEvidence(text: string, ctx: EvidenceContext = {}): EvidenceCheck {
  const refs = extractEvidenceRefs(text);
  if (refs.length === 0) {
    return { status: "uncited", refs, unverified: [] };
  }
  const unverified = verifyRefs(refs, ctx);
  return {
    status: unverified.length > 0 ? "unverified" : "cited",
    refs,
    unverified,
  };
}

export function checkDecisionEvidence(
  record: Pick<DecisionRecord, "job_id" | "question" | "context_packet" | "diff_excerpt" | "rationale"> | InboxTicket,
  ctx: EvidenceContext = {},
): EvidenceCheck {
  const parts: string[] = [];
  if ("question" in record && record.question) parts.push(record.question);
  if ("title" in record && record.title) parts.push(record.title);
  if (record.context_packet) parts.push(record.context_packet);
  if (record.rationale) parts.push(record.rationale);

  const refs = extractEvidenceRefs(parts.join("\n"));
  if (record.job_id && !refs.some((r) => r.kind === "job" && r.normalized === record.job_id)) {
    refs.unshift({ kind: "job", raw: record.job_id, normalized: record.job_id });
  }

  const hasDiff = Boolean(record.diff_excerpt && record.diff_excerpt.trim().length > 0);
  if (refs.length === 0 && !hasDiff) {
    return { status: "uncited", refs, unverified: [] };
  }
  const unverified = verifyRefs(refs, ctx);
  return {
    status: unverified.length > 0 ? "unverified" : "cited",
    refs,
    unverified,
  };
}

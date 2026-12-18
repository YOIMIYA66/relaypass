import type { LineageStage } from "./types";

export type LineageWave =
  | { id: string; kind: "single"; stage: LineageStage; startIndex: number }
  | { id: string; kind: "parallel"; stages: LineageStage[]; startIndex: number; reviewGroup: number | null };

function isReviewKind(kind: string): boolean {
  return kind === "reviewer" || kind === "rereview";
}

export function groupLineageWaves(timeline: readonly LineageStage[]): LineageWave[] {
  const waves: LineageWave[] = [];
  let index = 0;
  while (index < timeline.length) {
    const stage = timeline[index];
    const group = stage.review_group ?? null;
    if (group !== null && isReviewKind(stage.kind)) {
      let end = index + 1;
      while (
        end < timeline.length &&
        isReviewKind(timeline[end].kind) &&
        (timeline[end].review_group ?? null) === group
      ) {
        end += 1;
      }
      if (end - index >= 2) {
        waves.push({
          id: `lineage-wave-${index}`,
          kind: "parallel",
          stages: timeline.slice(index, end),
          startIndex: index,
          reviewGroup: group,
        });
      } else {
        waves.push({ id: `lineage-wave-${index}`, kind: "single", stage, startIndex: index });
      }
      index = end;
      continue;
    }
    if (group === null && stage.kind === "reviewer") {
      let end = index + 1;
      while (
        end < timeline.length &&
        timeline[end].kind === "reviewer" &&
        (timeline[end].review_group ?? null) === null
      ) {
        end += 1;
      }
      if (end - index >= 2) {
        waves.push({
          id: `lineage-wave-${index}`,
          kind: "parallel",
          stages: timeline.slice(index, end),
          startIndex: index,
          reviewGroup: null,
        });
      } else {
        waves.push({ id: `lineage-wave-${index}`, kind: "single", stage, startIndex: index });
      }
      index = end;
      continue;
    }
    waves.push({ id: `lineage-wave-${index}`, kind: "single", stage, startIndex: index });
    index += 1;
  }
  return waves;
}

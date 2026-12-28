import type { MatchedEdge } from "./valhalla.ts";

/**
 * Which roads cars drive on right now, per directed edge, from sources that measure them. A
 * closure whose own road is driven the whole time isn't one for cars: works records often stay
 * "road closed" while the traffic goes past on a shifted lane (A7 Afsluitdijk, 2026-12-25).
 *
 * Two kinds of evidence, because they are not equally good:
 * - counters (loop detectors) count vehicles on exactly this road, and can say "nobody";
 * - travel times come from phones and navigation devices. Beside an open road they can be placed
 *   on the closed one (the A1's reversible lane), so silent counters overrule them.
 */

/** The traffic must have been seen for this long. */
export const DRIVEN_FOR_MS = 10 * 60_000;
/** Evidence older than this is gone: a quiet minute is no closure, a longer silence may be. */
export const EVIDENCE_TTL_MS = 6 * 60_000;
/** Closures younger than this are believed: after an accident the last cars are still measured. */
export const SETTLED_MS = 30 * 60_000;
/** This share of the closed road has to be driven. */
export const DRIVEN_SHARE = 0.6;

interface Seen {
  since: number;
  last: number;
}

interface SourceEvidence {
  at: number;
  driven: Map<number, Seen>;
  /** Edges with a working counter that counted nobody in the last poll. */
  silent: ReadonlySet<number>;
}

export class DrivenRoads {
  private readonly sources = new Map<string, SourceEvidence>();

  /** What one poll of a source saw. */
  report(
    source: string,
    now: number,
    driven: Iterable<number>,
    silent: ReadonlySet<number> = new Set(),
  ): void {
    const seen = new Map<number, Seen>();
    for (const [id, s] of this.sources.get(source)?.driven ?? [])
      if (now - s.last <= EVIDENCE_TTL_MS) seen.set(id, s);
    for (const id of driven) seen.set(id, { since: seen.get(id)?.since ?? now, last: now });
    this.sources.set(source, { at: now, driven: seen, silent });
  }

  /** Whether cars have been driving on most of these edges for a while. */
  isDriven(edges: readonly MatchedEdge[], now: number): boolean {
    const fresh = [...this.sources.values()].filter((s) => now - s.at <= EVIDENCE_TTL_MS);
    let total = 0;
    let driven = 0;
    let counted = false;
    let silent = false;
    for (const edge of edges) {
      total += edge.lengthM;
      let proven = false;
      for (const source of fresh) {
        const seen = source.driven.get(edge.id);
        const current = !!seen && now - seen.last <= EVIDENCE_TTL_MS;
        if (current && seen.last - seen.since >= DRIVEN_FOR_MS) proven = true;
        // only counters ever report silence, so only their word counts against it
        if (source.silent.has(edge.id) && !current) silent = true;
        else if (current && source.silent.size) counted = true;
      }
      if (proven) driven += edge.lengthM;
    }
    if (silent && !counted) return false;
    return total > 0 && driven >= total * DRIVEN_SHARE;
  }
}

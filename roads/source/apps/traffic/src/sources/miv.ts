import type { Position } from "../../../../packages/shared/src/index.ts";
import { path, textOf, type XmlNode } from "../xml.ts";
import { type Heading, laneHeading } from "./detectors.ts";

/**
 * Meten-in-Vlaanderen (MIV, Agentschap Wegen en Verkeer – Verkeerscentrum): 1-minute values of
 * ~5,100 loop detectors (one per lane) on the Flemish motorways and some regional roads.
 * Modellicentie Gratis Hergebruik v1.0 (free reuse with attribution).
 *
 * - configuratie/xml: the detectors (`meetpunt`) with carriageway (`Ident_8`), lane
 *   (`Rijstrook`) and position. Changes rarely; loaded once a day.
 * - verkeersdata: per detector and vehicle class the count and mean speed of the last minute.
 *
 * Quirks:
 * - Plain http: the https certificate chain is incomplete (no intermediate certificate).
 * - `Kmp_Rsys` is not a usable kilometre point (E19 "kmpt 3.3" has 0,335, "kmpt 13.3" 1,354),
 *   so detectors are ordered by position and the driving direction comes from the lanes:
 *   R10 is the rightmost lane, higher numbers lie further left (R09/R08 are extra lanes on the
 *   right).
 * - Decimal commas in the configuration.
 * - Speeds 251 (initial value), 252 (no vehicles) and 254 (not computable) are not speeds.
 */

export interface MivLane {
  id: string;
  /** Carriageway: road number + direction (`A0010001`). */
  carriageway: string;
  /** Kilometre point as written (only used to group the lanes of a cross-section). */
  kmp: string;
  /** Lane number, R10 = rightmost. */
  lane: number;
  position: Position;
}

const decimal = (s: string | undefined) => Number((s ?? "").replace(",", "."));

/**
 * One `meetpunt` of the configuration, or undefined when it isn't a lane of a main carriageway
 * (`Ident_8` ending in 0001/0002; ramps and junctions have other suffixes, lanes other than
 * `R…` are hard shoulders, bus and rush-hour lanes).
 */
export function parseMivLane(node: XmlNode): MivLane | undefined {
  const id = node.attrs.unieke_id;
  const carriageway = textOf(path(node, "Ident_8"));
  const kmp = textOf(path(node, "Kmp_Rsys"));
  const lane = /^R(\d\d)$/.exec(textOf(path(node, "Rijstrook")) ?? "")?.[1];
  const lon = decimal(textOf(path(node, "lengtegraad_EPSG_4326")));
  const lat = decimal(textOf(path(node, "breedtegraad_EPSG_4326")));
  if (!id || !carriageway || !kmp || !lane || !/000[12]$/.test(carriageway)) return undefined;
  if (!(lon > 2 && lon < 6.5 && lat > 50 && lat < 52)) return undefined;
  return { id, carriageway, kmp, lane: Number(lane), position: [lon, lat] };
}

export interface CrossSection {
  id: string;
  carriageway: string;
  /** Lane ids, rightmost first. */
  lanes: string[];
  position: Position;
  heading: Heading;
}

/**
 * Groups the lanes into cross-sections (same carriageway and kilometre point) with their
 * driving direction; cross-sections whose lanes give no direction (one lane, implausible
 * spacing) are left out.
 */
export function mivCrossSections(lanes: readonly MivLane[]): CrossSection[] {
  const groups = new Map<string, MivLane[]>();
  for (const lane of lanes) {
    const key = `${lane.carriageway}-${decimal(lane.kmp)}`;
    const list = groups.get(key);
    if (list) list.push(lane);
    else groups.set(key, [lane]);
  }
  const out: CrossSection[] = [];
  for (const [id, group] of groups) {
    group.sort((a, b) => a.lane - b.lane);
    const heading = laneHeading(group.map((l) => l.position));
    if (!heading) continue;
    const n = group.length;
    const lon = group.reduce((s, l) => s + l.position[0], 0) / n;
    const lat = group.reduce((s, l) => s + l.position[1], 0) / n;
    out.push({
      id,
      carriageway: (group[0] as MivLane).carriageway,
      lanes: group.map((l) => l.id),
      position: [lon, lat],
      heading,
    });
  }
  return out;
}

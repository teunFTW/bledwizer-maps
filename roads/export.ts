/**
 * Makes the table that ties Dutch and Flemish traffic data to the roads of one map: which pieces of road every travel
 * time and road counter is on, and the router's shortcuts over those pieces.
 *
 * The numbers of the measuring sites never change: the helper at home sends its values in the order of `sites.txt.gz`.
 * New sites come after those, and a site that is gone keeps its number without a road.
 *
 * node roads/export.ts <routing.tar> <planner address> <cache.sqlite> <travel-time sites.xml.gz> <counter sites.xml.gz>
 * <Flemish loops.xml> <build> <out>
 */
import { createReadStream, readFileSync, writeFileSync } from "node:fs";
import { createGunzip, gunzipSync, gzipSync } from "node:zlib";
import { Matcher } from "./source/apps/traffic/src/matcher.ts";
import { distanceToLineM, lineLengthM } from "./source/apps/traffic/src/polyline.ts";
import { linkDetectors, MAX_LINK_M, MAX_SNAP_M, referenceSpeed, splitLink } from "./source/apps/traffic/src/sources/detectors.ts";
import { mivCrossSections, type MivLane, parseMivLane } from "./source/apps/traffic/src/sources/miv.ts";
import { parseDetectorSite, parseTravelTimeSite } from "./source/apps/traffic/src/sources/ndw.ts";
import { ValhallaClient } from "./source/apps/traffic/src/valhalla.ts";
import { streamRecords, type XmlNode } from "./source/apps/traffic/src/xml.ts";
import { ShortcutIndex } from "./source/packages/valhalla-traffic/src/index.ts";

const [tar, planner, cache, travelSites, counterSites, loopSites, build, out] = process.argv.slice(2) as [string, string, string, string, string, string, string, string];
const FILE_MARK = 0x424c5733;
const EDGE_UNIT = 2 ** 25;
const AT_ONCE = 8;
/** The Netherlands and Belgium end before this longitude. Further east only motorways are reported. */
const EAST_OF_CLOSURES = 8;
const MOTORWAY_KPH = 90;
const MATCH_OPTIONS = { searchRadiusM: 30, breakageDistanceM: 8000 };

interface Piece { id: number; lengthM: number; speedKph: number; limitKph: number }
const numbers = new Map<number, number>();
const pieces: Piece[] = [];
function numberOf(id: number, lengthM: number, speedKph: number, limitKph = speedKph): number {
  const known = numbers.get(id);
  if (known !== undefined) return known;
  numbers.set(id, pieces.length);
  pieces.push({ id, lengthM, speedKph, limitKph });
  return pieces.length - 1;
}

// the sites with a fixed number: names with their length, then names with their lanes
const [first = "", ...known] = gunzipSync(readFileSync(new URL("./sites.txt.gz", import.meta.url))).toString("latin1").split("\n");
const [siteList = "", stretchCount = "0"] = first.split("\t");
const fixed = known.filter(Boolean).map((line) => line.split("\t") as [string, string]);
const fixedStretches = fixed.slice(0, Number(stretchCount));
const fixedCounters = fixed.slice(Number(stretchCount));

const matcher = new Matcher(new ValhallaClient(planner), cache, AT_ONCE);
const read = (file: string, use: (node: XmlNode) => void) =>
  streamRecords(createReadStream(file).pipe(createGunzip()), "measurementSite", use);

async function inParallel<T>(items: T[], work: (item: T) => Promise<void>): Promise<void> {
  let next = 0;
  await Promise.all(Array.from({ length: AT_ONCE }, async () => { while (next < items.length) await work(items[next++] as T); }));
}

interface Stretch { id: string; lengthM: number; on: number[] }
interface Counter { id: string; on: number; lanes: readonly { speed: string; flow: string }[] }
const stretches = new Map<string, Stretch>(fixedStretches.map(([id, meters]) => [id, { id, lengthM: Number(meters), on: [] }]));
const counters = new Map<string, Counter>(fixedCounters.map(([id, layout]) => {
  const indexes = layout.split(" ");
  return [id, { id, on: -1, lanes: indexes.flatMap((speed, i) => (i % 2 ? [] : [{ speed, flow: indexes[i + 1] as string }])) }];
}));

const travelTimes: NonNullable<ReturnType<typeof parseTravelTimeSite>>[] = [];
const detectors: NonNullable<ReturnType<typeof parseDetectorSite>>[] = [];
await read(travelSites, (node) => { const site = parseTravelTimeSite(node); if (site) travelTimes.push(site); });
await read(counterSites, (node) => { const site = parseDetectorSite(node); if (site) detectors.push(site); });
let placedStretches = 0;
let placedCounters = 0;
await inParallel(travelTimes, async (site) => {
  // a few lines cover only a part of their stretch
  const expectedLengthM = Math.min(site.lengthM, lineLengthM(site.line));
  const match = await matcher.match({ coords: site.line, options: MATCH_OPTIONS, expectedLengthM });
  if (!match) return;
  placedStretches++;
  stretches.set(site.id, { id: site.id, lengthM: site.lengthM, on: match.edges.map((e) => numberOf(e.id, e.lengthM, e.speedKph, referenceSpeed(e))) });
});
await inParallel(detectors, async (site) => {
  const edge = (await matcher.placePoint(site))?.edges[0];
  // a queue at an exit is not a jam on the motorway beside it
  if (!edge || (site.slipRoad && edge.use === "road")) return;
  placedCounters++;
  counters.set(site.id, { id: site.id, on: numberOf(edge.id, edge.lengthM, edge.speedKph, referenceSpeed(edge)), lanes: site.lanes });
});

// the Flemish loops: each measures the road up to halfway the next one, at most 1.5 km
const loopLanes: MivLane[] = [];
await streamRecords(createReadStream(loopSites), "meetpunt", (node) => { const lane = parseMivLane(node); if (lane) loopLanes.push(lane); });
const sections = mivCrossSections(loopLanes).map((s) => ({ ...s, chain: s.carriageway }));
const numberOfSection = new Map(sections.map((s, i) => [s.id, i]));
interface Reach { section: number; at: number; on: number[] }
const reaches: Reach[] = [];
let placedLinks = 0;
const links = linkDetectors(sections);
const linked: (Reach[] | undefined)[] = links.map(() => undefined);
await inParallel(links.map((link, i) => ({ link, i })), async ({ link, i }) => {
  const options = { searchRadiusM: 20, breakageDistanceM: MAX_LINK_M + 1000 };
  const match = await matcher.match({ coords: [link.from.position, link.to.position], options, expectedLengthM: link.distanceM });
  if (!match?.edges.length) return;
  // beside the loops is another road or the opposite carriageway
  if ([link.from, link.to].some((end) => distanceToLineM(end.position, match.shape) > MAX_SNAP_M)) return;
  placedLinks++;
  const halves = splitLink(match);
  const from = halves.from.edges.map((e) => numberOf(e.id, e.lengthM, e.speedKph, referenceSpeed(e)));
  const to = halves.to.edges.map((e) => numberOf(e.id, e.lengthM, e.speedKph, referenceSpeed(e)));
  linked[i] = [
    { section: numberOfSection.get(link.from.id) as number, at: from[0] as number, on: from },
    { section: numberOfSection.get(link.to.id) as number, at: to.at(-1) as number, on: to },
  ];
});
for (const both of linked) if (both) reaches.push(...both);
const travel = [...stretches.values()];
const counted = [...counters.values()];

// every shortcut, not only those over measured roads: a closure can be anywhere
const index = ShortcutIndex.fromTar(tar) as unknown as {
  tiles(): { tileKey: number; edgeCount: number }[];
  shortcutSpeeds(live: { ids: Float64Array; speedKph: Float64Array }): unknown;
  shortcuts: { size: number; at(n: number): number };
  edges: { at(n: number): number };
  start: Uint32Array; under: Uint32Array; lengths: Uint32Array; speeds: Uint8Array;
};
/** Level 0 has the main roads in tiles of four degrees, level 1 the regional ones in tiles of one. All of Germany's would make the table huge. */
const isEast = (edge: number) => {
  const tileKey = edge % EDGE_UNIT;
  const size = tileKey % 8 === 0 ? 4 : 1;
  return (Math.floor(tileKey / 8) % (360 / size)) * size - 180 >= EAST_OF_CLOSURES;
};
for (const { tileKey, edgeCount } of index.tiles()) {
  if (tileKey % 8 === 1 && isEast(tileKey)) continue;
  const ids = Float64Array.from({ length: edgeCount }, (_, i) => tileKey + i * EDGE_UNIT);
  index.shortcutSpeeds({ ids, speedKph: new Float64Array(edgeCount).fill(50) });
}
const shortcuts: { id: number; under: number[] }[] = [];
for (let n = 0; n < index.shortcuts.size; n++) {
  const under: number[] = [];
  if (isEast(index.shortcuts.at(n))) {
    const speeds = index.under.subarray(index.start[n], index.start[n + 1]).map((edge) => index.speeds[edge] as number);
    if (Math.max(...speeds) < MOTORWAY_KPH) continue;
  }
  for (let p = index.start[n] as number; p < (index.start[n + 1] as number); p++) {
    const edge = index.under[p] as number;
    under.push(numberOf(index.edges.at(edge), index.lengths[edge] as number, index.speeds[edge] as number));
  }
  if (under.length) shortcuts.push({ id: index.shortcuts.at(n), under });
}

// ascending ids, so that the app finds a piece without a table of its own
const order = pieces.map((_, i) => i).sort((a, b) => (pieces[a] as Piece).id - (pieces[b] as Piece).id);
const moved = new Int32Array(order.length);
order.forEach((old, now) => { moved[old] = now; });
const sorted = order.map((i) => pieces[i] as Piece);
const move = (values: number[]) => values.map((v) => (v < 0 ? v : (moved[v] as number)));

const parts: Buffer[] = [];
const ints = (values: number[]) => { const b = Buffer.alloc(4 * values.length); values.forEach((v, i) => { b.writeInt32BE(v, 4 * i); }); parts.push(b); };
const longs = (values: number[]) => { const b = Buffer.alloc(8 * values.length); values.forEach((v, i) => { b.writeBigInt64BE(BigInt(v), 8 * i); }); parts.push(b); };
const bytes = (values: number[]) => parts.push(Buffer.from(values.map((v) => Math.min(255, Math.max(0, Math.round(v))))));
const text = (value: string) => { const b = Buffer.from(value, "latin1"); parts.push(Buffer.from([b.length >> 8, b.length & 255]), b); };
const lists = (values: number[][]) => { ints([0, ...values.map(((sum) => (v: number[]) => (sum += v.length))(0))]); ints(values.flat()); };

ints([FILE_MARK]);
text(build);
text(siteList);
ints([fixedStretches.length, fixedCounters.length]);
ints([sorted.length]);
longs(sorted.map((p) => p.id));
ints(sorted.map((p) => Math.max(1, Math.round(p.lengthM))));
bytes(sorted.map((p) => p.speedKph));
bytes(sorted.map((p) => p.limitKph));
ints([travel.length]);
for (const s of travel) text(s.id);
ints(travel.map((s) => Math.round(s.lengthM)));
lists(travel.map((s) => move(s.on)));
ints([counted.length]);
for (const s of counted) text(s.id);
ints(move(counted.map((s) => s.on)));
lists(counted.map((s) => s.lanes.flatMap((lane) => [Number(lane.speed), Number(lane.flow)])));
ints([shortcuts.length]);
longs(shortcuts.map((s) => s.id));
lists(shortcuts.map((s) => move(s.under)));
// an app from before the Flemish loops stops reading here
const laneIds = [...new Set(sections.flatMap((s) => s.lanes))];
const laneNumbers = new Map(laneIds.map((id, i) => [id, i]));
ints([laneIds.length]);
for (const id of laneIds) text(id);
ints([sections.length]);
lists(sections.map((s) => s.lanes.map((id) => laneNumbers.get(id) as number)));
ints([reaches.length]);
ints(reaches.map((r) => r.section));
ints(move(reaches.map((r) => r.at)));
lists(reaches.map((r) => move(r.on)));
const packed = gzipSync(Buffer.concat(parts), { level: 9 });
writeFileSync(out, packed);
console.log({ travelTimes: travelTimes.length, placedStretches, stretches: travel.length, detectors: detectors.length, placedCounters, counters: counted.length, sections: sections.length, links: links.length, placedLinks, pieces: pieces.length, shortcuts: shortcuts.length, packedBytes: packed.length });
process.exit(0);

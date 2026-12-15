// Builds small, precomputed data files for the browser from the full exports
// in public/data. Runs before `astro dev` and `astro build` (see package.json).
//
// Outputs (gitignored, regenerated every build):
//   public/data/timeline.json  - timeline nodes with precomputed desktop + mobile
//                                positions, and links (drawn first)
//   public/data/timeline-details.json - artist ids and a compact show list (loaded after)
//   public/data/artists-index.json - the fields the Artists list needs
import { readFileSync, writeFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import path from 'node:path';
import { forceSimulation, forceX, forceY, forceCollide, scaleTime, scaleSqrt } from 'd3';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const dataDir = path.join(root, 'public/data');
const read = (f) => JSON.parse(readFileSync(path.join(dataDir, f), 'utf-8'));

const network = read('network.json');
const shows = read('shows.json');
const artists = read('artists.json');

const START = new Date('2006-01-01');
const END = new Date('2026-12-31');

const nodes = network.nodes.filter((n) => {
  if (!n.firstShowDate) return false;
  const y = +n.firstShowDate.slice(0, 4);
  return y >= 2006 && y <= 2026;
});
const index = new Map(nodes.map((n, i) => [n.id, i]));
const maxConn = Math.max(...nodes.map((n) => n.connectionCount), 1);

// Lay out a beeswarm: the time axis is fixed by first show date, the other
// axis is free and resolved by collision. Run to rest here so browsers draw
// the final picture at once.
function layout({ length, cross, rMin, rMax, vertical, ticks = 320 }) {
  const t = scaleTime().domain([START, END]).range([0, length]);
  const r = scaleSqrt().domain([1, maxConn]).range([rMin, rMax]);
  const sim = nodes.map((n) => {
    const pos = t(new Date(n.firstShowDate));
    return { pos, r: r(n.connectionCount), x: vertical ? cross / 2 : pos, y: vertical ? pos : cross / 2 };
  });
  const s = forceSimulation(sim)
    .force('t', (vertical ? forceY : forceX)((d) => d.pos).strength(1))
    .force('c', (vertical ? forceX : forceY)(cross / 2).strength(vertical ? 0.04 : 0.02))
    .force('collide', forceCollide((d) => d.r + 1.5).iterations(3))
    .stop();
  for (let i = 0; i < ticks; i++) s.tick();
  return sim.map((d) => [Math.round(d.x), Math.round(d.y), Math.round(d.r * 10) / 10]);
}

console.time('timeline layout');
const desktop = layout({ length: 12000, cross: 700, rMin: 4, rMax: 25, vertical: false });
const mobile = layout({ length: 9000, cross: 360, rMin: 3.5, rMax: 16, vertical: true });
console.timeEnd('timeline layout');

const links = network.links
  .map((l) => [index.get(l.source), index.get(l.target), l.weight])
  .filter(([a, b]) => a !== undefined && b !== undefined);

// Shows are only needed once someone taps an artist, so they go in a second
// file the page loads after first paint. Titles stay on the show pages.
const compactShows = shows
  .map((s) => [s.date, s.id, s.artists.map((a) => index.get(a.id)).filter((i) => i !== undefined)])
  .filter((s) => s[2].length > 0);

const timeline = {
  start: START.toISOString().slice(0, 10),
  end: END.toISOString().slice(0, 10),
  // [name, showCount, connectionCount, firstShowDate]
  nodes: nodes.map((n) => [n.name, n.showCount, n.connectionCount, n.firstShowDate]),
  desktop: { length: 12000, cross: 700, pos: desktop }, // [x, y, r]
  mobile: { length: 9000, cross: 360, pos: mobile },
  links, // [sourceIndex, targetIndex, weight]
};
writeFileSync(path.join(dataDir, 'timeline.json'), JSON.stringify(timeline));

const details = {
  ids: nodes.map((n) => n.id), // artist ids, same order as timeline nodes
  shows: compactShows, // [date, showId, [artistIndexes]]
};
writeFileSync(path.join(dataDir, 'timeline-details.json'), JSON.stringify(details));

// [id, name, showCount, firstYear, lastYear]
const artistsIndex = artists.map((a) => [a.id, a.name, a.showCount, a.firstYear, a.lastYear]);
writeFileSync(path.join(dataDir, 'artists-index.json'), JSON.stringify(artistsIndex));

console.log(`timeline.json: ${nodes.length} artists, ${links.length} links, ${compactShows.length} shows`);
console.log(`artists-index.json: ${artistsIndex.length} artists`);

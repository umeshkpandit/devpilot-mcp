// Renders demo.html frame by frame into PNGs.
// Usage: node capture.mjs <playwright-core dir> <out dir> [fps] [onlyMs,onlyMs,...]
import { createRequire } from 'node:module';
import { fileURLToPath, pathToFileURL } from 'node:url';
import path from 'node:path';
import fs from 'node:fs';

const [pwDir, outDir, fpsArg, only] = process.argv.slice(2);
const require = createRequire(import.meta.url);
const { chromium } = require(pwDir);
const fps = Number(fpsArg || 20);
const here = path.dirname(fileURLToPath(import.meta.url));

fs.mkdirSync(outDir, { recursive: true });
const browser = await chromium.launch({ channel: 'chrome' });
const page = await browser.newPage({ viewport: { width: 960, height: 620 }, deviceScaleFactor: 2 });
await page.goto(pathToFileURL(path.join(here, 'demo.html')).href);
const total = await page.evaluate(() => window.TOTAL);

const times = only
  ? only.split(',').map(Number)
  : Array.from({ length: Math.round(total / 1000 * fps) }, (_, i) => i * 1000 / fps);

let i = 0;
for (const t of times) {
  await page.evaluate(ms => window.seek(ms), t);
  const name = only ? `still-${t}.png` : `f${String(i).padStart(5, '0')}.png`;
  await page.screenshot({ path: path.join(outDir, name) });
  i++;
}
await browser.close();
console.log(`${i} frames -> ${outDir}`);

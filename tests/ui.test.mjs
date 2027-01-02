import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';

import { demoInvoke } from '../ui/demo.js';
import { clip, duration } from '../ui/dom.js';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const UI_DIR = path.join(ROOT, 'ui');
const EXPECTED_CSP =
  "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data: blob:; font-src 'self'; base-uri 'none'; form-action 'none'; object-src 'none'";

test('manifest meets Rocko host limits and v0.1.2 contract', () => {
  const manifestPath = path.join(ROOT, 'rocko-app.json');
  const raw = fs.readFileSync(manifestPath);
  assert.ok(raw.byteLength <= 65_536, `manifest exceeds 64 KiB: ${raw.byteLength}`);
  const manifest = JSON.parse(raw.toString('utf8'));
  assert.equal(manifest.app_id, 'rocko-flow-studio');
  assert.equal(manifest.version, '0.1.2');
  assert.deepEqual(manifest.python.requirements, []);
  assert.equal(manifest.python.allow_source_builds, false);
  assert.equal(manifest.ui.entrypoint, 'ui/index.html');
  assert.equal(manifest.tools.length, 14);
});

test('ui/index.html enforces strict offline CSP with zero inline code or handlers', () => {
  const html = fs.readFileSync(path.join(UI_DIR, 'index.html'), 'utf8');
  assert.ok(html.includes(`content="${EXPECTED_CSP}"`), 'missing exact strict CSP');
  assert.doesNotMatch(html, /<style[\s>]/i);
  assert.doesNotMatch(html, /<iframe[\s>]/i);
  assert.doesNotMatch(html, /\son[a-z]+\s*=/i);
  assert.doesNotMatch(html, /\sstyle\s*=/i);
  assert.doesNotMatch(html, /https?:\/\//i);

  const scripts = [...html.matchAll(/<script\b([^>]*)>/gi)];
  assert.equal(scripts.length, 1);
  assert.equal(scripts[0][1].trim(), 'type="module" src="app.js"');
});

test('ui/*.js pass syntax check, stay offline, and avoid unsafe DOM sinks', () => {
  const entries = fs.readdirSync(UI_DIR).filter((name) => name.endsWith('.js')).sort();
  assert.ok(entries.length >= 6);
  for (const name of entries) {
    const file = path.join(UI_DIR, name);
    execFileSync(process.execPath, ['--check', file], { stdio: 'pipe' });
    const src = fs.readFileSync(file, 'utf8');
    for (const banned of [
      'innerHTML',
      'outerHTML',
      'insertAdjacentHTML',
      'eval(',
      'new Function',
      'document.write',
      'confirm(',
    ]) {
      assert.ok(!src.includes(banned), `${banned} found in ui/${name}`);
    }
    const urls = src.match(/https?:\/\/[^\s'"()]+/g) || [];
    for (const url of urls) {
      assert.equal(url, 'http://www.w3.org/2000/svg', `unexpected URL ${url} in ui/${name}`);
    }
  }
});

test('ui/app.js implements coalesced onState live-sync contract', () => {
  const app = fs.readFileSync(path.join(UI_DIR, 'app.js'), 'utf8');
  assert.match(app, /onState:\s*\(\)\s*=>\s*\{\s*scheduleSync\(\);\s*\}/);
  assert.match(app, /let\s+pendingSync\s*=\s*false/);
  assert.match(app, /let\s+syncInFlight\s*=\s*false/);
  assert.match(app, /document\.hasFocus\(\)/);
  assert.match(app, /isContentEditable/);
  assert.match(app, /'TEXTAREA'/);
  assert.match(app, /'checkbox'/);
  assert.match(app, /'range'/);
  assert.doesNotMatch(app, /inspector'\)\.contains\(document\.activeElement\)/);
  assert.doesNotMatch(app, /now - state\.lastInvoke > 2500/);

  for (const evt of [
    'pointerup',
    'pointercancel',
    'blur',
    'focus',
    'visibilitychange',
    'focusout',
    'close',
  ]) {
    assert.ok(app.includes(`'${evt}'`), `missing flush listener for ${evt}`);
  }
  assert.match(app, /finally\s*\{[\s\S]*?syncInFlight\s*=\s*false[\s\S]*?if\s*\(pendingSync/);
  assert.match(app, /if\s*\(state\.draft\s*&&\s*!first\.steps\.some/);
  // Review-hardened live-sync guards: draft safety, mutation exclusivity, post-await block re-check.
  assert.match(app, /const\s+follow\s*=\s*!state\.draft\s*&&\s*session\.actor\s*!==\s*'human'\s*&&\s*session\.active_flow_id/);
  assert.match(app, /let\s+mutating\s*=\s*0/);
  assert.match(app, /mutating\s*>\s*0/);
  assert.match(app, /mutating\s*\+=\s*1/);
  assert.match(app, /mutating\s*=\s*Math\.max\(0,\s*mutating\s*-\s*1\)/);
  assert.match(app, /if\s*\(!mutating\s*&&\s*pendingSync\)\s*scheduleSync\(\)/);
  assert.match(app, /loadFlow\(follow\s*\|\|\s*state\.flow\?\.flow_id,\s*\{\s*fromSync:\s*true\s*\}\)/);
  assert.match(app, /if\s*\(fromSync\s*&&\s*isSyncBlocked\(\)\)\s*\{\s*pendingSync\s*=\s*true;\s*return\s+false;\s*\}/);
  assert.match(app, /if\s*\(!applied\s*\|\|\s*mySeq\s*!==\s*syncSeq\)/);
});

test('ui helpers clip, format durations, and demoInvoke stays read-only', async () => {
  assert.equal(clip('hello', 10), 'hello');
  assert.equal(clip('abcdefgh', 5), 'abcd…');
  assert.equal(duration(45_000), '45s');
  assert.equal(duration(125_000), '2m 05s');
  assert.equal(duration(3_660_000), '1h 01m');

  const list = await demoInvoke('flow_list');
  assert.equal(list.total, 1);
  await assert.rejects(() => demoInvoke('flow_create'), { code: 'demo.read_only' });
});

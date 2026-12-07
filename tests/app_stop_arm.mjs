// AB-D41 arm steps, no browser. First tap does not stop. The 3 s tick
// disarms and does not stop. The second tap stops once.

import assert from 'node:assert/strict';
import fs from 'node:fs';
import { fileURLToPath } from 'node:url';

const srcPath = fileURLToPath(new URL(
  '../src/agent_bridge/web/static/app/working-bubble.js',
  import.meta.url,
));
const src = fs.readFileSync(srcPath, 'utf8');
const mod = await import('data:text/javascript;charset=utf-8,' + encodeURIComponent(src));
const { reduceStop, STOP_ARM_MS } = mod;

assert.equal(STOP_ARM_MS, 3000);

let state = reduceStop({ phase: 'rest', until: 0 }, 'tap', 1000);
assert.equal(state.phase, 'armed');
assert.equal(state.call, false);
assert.equal(state.until, 4000);

state = reduceStop(state, 'tick', 3999);
assert.equal(state.phase, 'armed');
assert.equal(state.call, false);

state = reduceStop(state, 'tick', 4000);
assert.equal(state.phase, 'rest');
assert.equal(state.call, false);

state = reduceStop({ phase: 'rest', until: 0 }, 'tap', 0);
state = reduceStop(state, 'tap', 10);
assert.equal(state.phase, 'requesting');
assert.equal(state.call, true);

const again = reduceStop(state, 'tap', 20);
assert.equal(again.phase, 'requesting');
assert.equal(again.call, false);

const reset = reduceStop(state, 'reset', 30);
assert.equal(reset.phase, 'rest');
assert.equal(reset.call, false);

console.log('app_stop_arm: 6 checks passed');

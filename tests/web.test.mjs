import test from 'node:test';
import assert from 'node:assert/strict';
import { hashRate, numberSuffix, utcMilliseconds, ago, appPath, readRoute, twoHourAverage, groupWorkers, blockPage, ResourceBatch } from '../frontend/web/dashboard.mjs';

test('hashrate formatting handles zero nonfinite values and unit boundaries', () => {
  assert.equal(hashRate(0), '0 H/s'); assert.equal(hashRate(NaN), '0 H/s'); assert.equal(hashRate(-1), '0 H/s');
  assert.equal(hashRate(1e12), '1 TH/s'); assert.equal(numberSuffix(1234), '1.23K');
});
test('SQLite timestamps are UTC regardless of local timezone', () => {
  assert.equal(utcMilliseconds('2026-12-30 10:20:30.123'), Date.parse('2026-12-30T10:20:30.123Z'));
  assert.equal(utcMilliseconds('2026-12-30T10:20:30'), Date.parse('2026-12-30T10:20:30Z'));
  assert.ok(Number.isNaN(utcMilliseconds('12/30/26 10:20')));
  assert.equal(ago('2026-12-30T10:20:00Z', Date.parse('2026-12-30T10:22:00Z')), '2m');
});
test('worker identifiers roundtrip as individual path segments', () => {
  const parts = ['bc1address', 'rack/one?#<script>', 'session/1'];
  assert.deepEqual(readRoute(appPath(...parts)), { kind: 'session', parts });
  assert.equal(readRoute('/app/a/%zz').kind, 'invalid');
  assert.equal(readRoute('/app/a/b/c/d').kind, 'invalid');
});
test('averages use the two hour time window instead of assuming contiguous samples', () => {
  const average = twoHourAverage([{ label: '2026-12-30T00:00:00Z', data: 10 }, { label: '2026-12-30T01:00:00Z', data: 30 }, { label: '2026-12-30T03:00:01Z', data: 90 }]);
  assert.deepEqual(average.map(point => point.data), [10, 20, 90]);
});
test('worker aggregation handles prototype-looking names and independent sessions', () => {
  const grouped = groupWorkers([{ name: '__proto__', sessionId: 'a', hashRate: 3, bestDifficulty: '10' }, { name: '__proto__', sessionId: 'b', hashRate: 4, bestDifficulty: '20' }]);
  assert.equal(grouped.length, 1); assert.equal(grouped[0].hashRate, 7); assert.equal(grouped[0].bestDifficulty, 20); assert.equal(grouped[0].workers.length, 2);
});
test('block pagination clamps after refresh and preserves the selected page size', () => {
  const blocks = Array.from({ length: 27 }, (_, height) => ({ height }));
  assert.equal(blockPage(blocks, 99, 25).page, 1); assert.equal(blockPage(blocks, 99, 25).rows.length, 2);
  assert.deepEqual(blockPage([], 99, 10), { page: 0, pages: 1, size: 10, rows: [] });
});
test('late responses cannot publish into a newer route even if abort is ignored', async () => {
  let completeOld;
  const oldResponse = new Promise(resolve => { completeOld = resolve; });
  const batch = new ResourceBatch(url => url === '/old' ? oldResponse : Promise.resolve({ ok: true, json: async () => 'fresh' }));
  const old = batch.refresh(['/old']);
  const fresh = await batch.refresh(['/new']);
  completeOld({ ok: true, json: async () => 'stale' });
  assert.equal(await old, null); assert.equal(batch.get('/old'), undefined); assert.equal(batch.get('/new'), 'fresh'); assert.equal(fresh.length, 1);
});
test('failed refresh retains successful data and exposes the HTTP status', async () => {
  let fail = false;
  const batch = new ResourceBatch(async () => fail ? { ok: false, status: 503 } : { ok: true, json: async () => ({ workersCount: 2 }) });
  await batch.refresh(['/workers']); fail = true; const result = await batch.refresh(['/workers']);
  assert.equal(batch.get('/workers').workersCount, 2); assert.equal(result[0].status, 503);
});
test('resource cache is bounded across many visited addresses', async () => {
  const batch = new ResourceBatch(async url => ({ ok: true, json: async () => url }));
  for (let index = 0; index < 40; index++) await batch.refresh([`/${index}`]);
  assert.equal(batch.cache.size, 32); assert.equal(batch.get('/0'), undefined); assert.equal(batch.get('/39'), '/39');
});

test('test_refresh_when_using_default_browser_fetch_returns_response_data', async () => {
  const originalFetch = globalThis.fetch;
  // Browser host fetch rejects a foreign receiver; Node's fetch does not enforce this.
  globalThis.fetch = async function () {
    if (this !== globalThis && this !== undefined) throw new TypeError('Illegal invocation');
    return { ok: true, json: async () => ({ workersCount: 2 }) };
  };
  try {
    const batch = new ResourceBatch();
    await batch.refresh(['/data']);
    assert.deepEqual(batch.get('/data'), { workersCount: 2 });
  } finally {
    globalThis.fetch = originalFetch;
  }
});

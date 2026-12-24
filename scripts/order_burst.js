import http from 'k6/http';
import exec from 'k6/execution';
import { sleep } from 'k6';
import { Counter, Trend } from 'k6/metrics';
import { open as openFile } from 'k6/experimental/fs';
import csv from 'k6/experimental/csv';

const rows = await csv.parse(await openFile(__ENV.MANIFEST), { asObjects: true });
const credentials = JSON.parse(open(__ENV.TENANT_KEYS));
const users = Number(__ENV.USERS || 200);
const total = users * 2;
const base = (__ENV.BASE_URL || '').replace(/\/$/, '');
if (!/^https?:\/\//.test(base) || !Number.isSafeInteger(users) || users < 1 || rows.length !== total) {
  throw new Error('Provide BASE_URL and a manifest with exactly USERS × 2 orders');
}
const counts = new Map();
const quotes = new Set();
const keys = new Set();
const credentialsUsed = new Set();
for (const row of rows) {
  const tenant = row.tenant_id;
  const key = JSON.stringify([tenant, row.idempotency_key]);
  if (!tenant || typeof credentials[tenant] !== 'string' || !credentials[tenant] ||
      !row.idempotency_key || !row.quote_id || !row.receiver ||
      !['auto', 'manual'].includes(row.payment_mode) || (row.payment_mode === 'auto' && !row.payer_address) ||
      quotes.has(row.quote_id) || keys.has(key)) {
    throw new Error('Invalid manifest, repeated quote/key, or missing tenant credential');
  }
  counts.set(tenant, (counts.get(tenant) || 0) + 1);
  credentialsUsed.add(credentials[tenant]);
  keys.add(key);
  quotes.add(row.quote_id);
}
if (counts.size !== users || credentialsUsed.size !== users || [...counts.values()].some(n => n !== 2)) {
  throw new Error('Each distinct tenant needs its own credential and exactly two purchases');
}

const starts = new Counter('order_starts');
const accepted = new Counter('orders_accepted');
const launchDelay = new Trend('order_launch_delay_ms', true);
const elapsed = new Trend('order_elapsed_ms', true);

export const options = {
  scenarios: { burst: { executor: 'per-vu-iterations', vus: total, iterations: 1, maxDuration: '1m' } },
  thresholds: {
    order_starts: [`count==${total}`],
    orders_accepted: [`count==${total}`],
    order_launch_delay_ms: ['max<=1000'],
    order_elapsed_ms: ['p(95)<=1000', 'p(99)<=2000'],
  },
};

export default function () {
  const row = rows[exec.scenario.iterationInTest];
  const body = { quote_id: row.quote_id, receiver_address: row.receiver };
  if (row.payment_mode === 'auto') body.payer_address = row.payer_address;
  const payload = JSON.stringify(body);
  const params = {
    headers: { 'Content-Type': 'application/json', 'X-API-Key': credentials[row.tenant_id],
      'Idempotency-Key': row.idempotency_key },
    redirects: 0, timeout: '20s',
  };
  const release = exec.scenario.startTime + 2000;
  sleep(Math.max(0, release - Date.now()) / 1000);
  starts.add(1);
  const start = Date.now();
  const response = http.post(base + '/v1/orders', payload, params);
  const duration = Date.now() - start;
  let data;
  try { data = response.json(); } catch (_) { data = null; }
  const ok = response.status === 202 && typeof data?.order_id === 'string' && data.order_id.length > 0;
  accepted.add(ok ? 1 : 0);
  launchDelay.add(start - release);
  elapsed.add(duration);
  console.log(JSON.stringify({ tenant_id: row.tenant_id, idempotency_key: row.idempotency_key,
    quote_id: row.quote_id, started_ms: start, elapsed_ms: duration, status: response.status,
    order_id: data?.order_id || null, error: data?.code || data?.error?.code || response.error || null }));
}

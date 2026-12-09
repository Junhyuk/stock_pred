import assert from 'node:assert/strict';
import { createHash, generateKeyPairSync, verify } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import { checkMorning } from './worker.mjs';

const { privateKey, publicKey } = generateKeyPairSync('rsa', { modulusLength: 2048 });
const env = {
  GITHUB_APP_CLIENT_ID: 'test-app',
  GITHUB_APP_INSTALLATION_ID: '1',
  GITHUB_APP_PRIVATE_KEY: privateKey.export({ type: 'pkcs8', format: 'pem' }),
};
const now = Date.parse('2026-12-08T07:36:01+09:00');
const event = { cron: '36 22 * * *', scheduledTime: now - 1000 };
const logger = { info() {}, warn() {}, error() {} };
const snapshot = '{"markets":[]}';
const checksums = Object.fromEntries([
  'model_b_forecast.json', 'model_c_forecast.json',
  'reliable_index_forecast.json', 'reliable_publication.json',
].map(name => [name, createHash('sha256').update(snapshot).digest('hex')]));
const receipt = {
  schema_version: 1, kst_date: '2026-12-08', complete: true,
  checked_at: '2026-12-07T22:33:00Z',
  run_url: 'https://github.com/Junhyuk/stock_pred/actions/runs/123',
  payload_checksums: checksums,
};

function upstream({ stored = receipt, archived = snapshot, pagesStatus = 200, dispatchStatus = 200 } = {}) {
  const calls = [];
  const fetch = async (url, init) => {
    const path = new URL(url).pathname;
    calls.push({ path, init });
    if (path.endsWith('/stock-radar-morning-v1.json')) return Response.json(stored, { status: pagesStatus });
    if (path.endsWith('/stock-radar-morning-model-b-v1.json')) return new Response(archived);
    if (path.endsWith('/access_tokens')) return Response.json({ token: 'test-installation-token' }, { status: 201 });
    if (path.endsWith('/dispatches')) {
      return dispatchStatus === 204
        ? new Response(null, { status: 204 })
        : Response.json({ workflow_run_id: 123 }, { status: dispatchStatus });
    }
    assert.fail('unexpected request');
  };
  return { calls, fetch, now, logger };
}

test('only calls GitHub when the current morning receipt is incomplete or missing', async () => {
  const up = upstream();
  assert.equal(await checkMorning(event, {}, up), 'published');
  assert.equal(up.calls.length, 2);
});

test('a missed morning sends a current dated recovery with an installation token', async () => {
  const up = upstream({ stored: { ...receipt, kst_date: '2026-12-05' } });
  assert.equal(await checkMorning(event, env, up), 'dispatched');
  const [tokenCall, dispatch] = up.calls.slice(-2);
  assert.equal(tokenCall.init.redirect, 'manual');
  assert.equal(dispatch.init.redirect, 'manual');
  const token = tokenCall.init.headers.Authorization.split(' ')[1];
  const [header, claims, signature] = token.split('.');
  assert.equal(JSON.parse(Buffer.from(header, 'base64url')).alg, 'RS256');
  assert.equal(JSON.parse(Buffer.from(claims, 'base64url')).iss, env.GITHUB_APP_CLIENT_ID);
  assert(verify('RSA-SHA256', Buffer.from([header, claims].join('.')), publicKey, Buffer.from(signature, 'base64url')));
  assert.deepEqual(JSON.parse(tokenCall.init.body), { repositories: ['stock_pred'], permissions: { actions: 'write' } });
  assert.equal(dispatch.path, '/repos/Junhyuk/stock_pred/actions/workflows/margin-credit.yml/dispatches');
  assert.equal(dispatch.init.headers.Authorization, 'Bearer test-installation-token');
  assert.deepEqual(JSON.parse(dispatch.init.body), {
    ref: 'master', inputs: { recovery_date: '2026-12-08', recovery_slot: '07:36' },
  });
});

test('a missing receipt at 07:30 dispatches recovery for the scheduled KST date', async () => {
  const scheduledTime = Date.parse('2026-12-09T07:30:00+09:00');
  const up = upstream();
  assert.equal(await checkMorning({ cron: '30 22 * * *', scheduledTime }, env, { ...up, now: scheduledTime }), 'dispatched');
  assert.deepEqual(JSON.parse(up.calls.at(-1).init.body), {
    ref: 'master', inputs: { recovery_date: '2026-12-09', recovery_slot: '07:30' },
  });
});

test('stale ticks must not dispatch for a different KST date or after the 08:35 cutoff', async () => {
  for (const instant of ['2026-12-09T07:36:00+09:00', '2026-12-08T08:35:00+09:00']) {
    const up = upstream();
    assert.equal(await checkMorning(event, env, { ...up, now: Date.parse(instant) }), 'slot_closed');
    assert.equal(up.calls.length, 0);
  }
});

test('after the deadline, request final audit and market-only recovery if Pages is down', async () => {
  const scheduledTime = Date.parse('2026-12-08T09:07:00+09:00');
  const up = upstream({ pagesStatus: 503, dispatchStatus: 204 });
  assert.equal(await checkMorning({ cron: '7 0 * * *', scheduledTime }, env, { ...up, now: scheduledTime }), 'dispatched');
  assert.equal(JSON.parse(up.calls.at(-1).init.body).inputs.recovery_slot, '09:07');
});

test('the 09:07 audit still checks the market deployment when a current forecast is public', async () => {
  const scheduledTime = Date.parse('2026-12-08T09:07:00+09:00');
  const up = upstream();
  assert.equal(await checkMorning({ cron: '7 0 * * *', scheduledTime }, env, { ...up, now: scheduledTime }), 'dispatched');
  const inputs = JSON.parse(up.calls.at(-1).init.body).inputs;
  assert.deepEqual(inputs, { recovery_date: '2026-12-08', recovery_slot: '09:07' });
});

test('bad stored B hash causes a recovery check', async () => {
  const up = upstream({ archived: '{}' });
  assert.equal(await checkMorning(event, env, up), 'dispatched');
});

test('smoke reaches the runner with publishing disabled', async () => {
  const up = upstream();
  assert.equal(await checkMorning({ cron: '*/5 * * * *', scheduledTime: now }, { ...env, WATCHDOG_SMOKE: 'true' }, up), 'dispatched');
  assert.equal(up.calls.length, 2);
  assert.deepEqual(JSON.parse(up.calls.at(-1).init.body).inputs, {
    recovery_date: '2026-12-08', recovery_slot: '07:30', check_morning_recovery: true,
  });
});

test('GitHub rejection is an invocation failure and the body is never logged', async () => {
  const up = upstream({ stored: {}, dispatchStatus: 503 });
  await assert.rejects(checkMorning(event, env, up), /^Error: GitHub dispatch HTTP 503$/);
});

test('configured production slots match the worker and public routes are disabled', () => {
  const config = readFileSync(new URL('wrangler.toml', import.meta.url), 'utf8');
  assert.match(config, /workers_dev = false\npreview_urls = false/);
  assert.match(config, /crons = \["30 22 \* \* \*", "36 22 \* \* \*", "57 22 \* \* \*", "17 23 \* \* \*", "7 0 \* \* \*"\]/);
});

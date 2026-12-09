const SLOTS = new Map([
  ['30 22 * * *', '07:30'],
  ['36 22 * * *', '07:36'],
  ['57 22 * * *', '07:57'],
  ['17 23 * * *', '08:17'],
  ['7 0 * * *', '09:07'],
]);
const SEOUL_DATE = new Intl.DateTimeFormat('sv-SE', {
  timeZone: 'Asia/Seoul', year: 'numeric', month: '2-digit', day: '2-digit',
});
const SEOUL_TIME = new Intl.DateTimeFormat('sv-SE', {
  timeZone: 'Asia/Seoul', hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
});
const PAGES = 'https://junhyuk.github.io/stock_pred/data/';
const API = 'https://api.github.com';
const DISPATCH = API + '/repos/Junhyuk/stock_pred/actions/workflows/margin-credit.yml/dispatches';
const PAYLOADS = [
  'model_b_forecast.json', 'model_c_forecast.json',
  'reliable_index_forecast.json', 'reliable_publication.json',
];
const encode = new TextEncoder();

function b64url(bytes) {
  return btoa(String.fromCharCode(...bytes)).replaceAll('+', '-').replaceAll('/', '_').replace(/=+$/, '');
}

async function appJwt(env, now) {
  const installationId = env.GITHUB_APP_INSTALLATION_ID;
  if (!env.GITHUB_APP_CLIENT_ID || !/^[0-9]+$/.test(installationId ?? '') || !env.GITHUB_APP_PRIVATE_KEY) {
    throw new Error('GitHub App bindings are missing or invalid');
  }
  const pkcs8 = env.GITHUB_APP_PRIVATE_KEY.match(/-----BEGIN PRIVATE KEY-----\s*([A-Za-z0-9+/=\s]+?)\s*-----END PRIVATE KEY-----/);
  if (!pkcs8) throw new Error('GitHub App key must be PKCS#8 PEM');
  const der = Uint8Array.from(atob(pkcs8[1].replace(/\s/g, '')), c => c.charCodeAt(0));
  const key = await crypto.subtle.importKey(
    'pkcs8', der, { name: 'RSASSA-PKCS1-v1_5', hash: 'SHA-256' }, false, ['sign'],
  );
  const issued = Math.floor(now / 1000);
  const header = b64url(encode.encode(JSON.stringify({ alg: 'RS256', typ: 'JWT' })));
  const claims = b64url(encode.encode(JSON.stringify({
    iss: env.GITHUB_APP_CLIENT_ID, iat: issued - 60, exp: issued + 300,
  })));
  const message = header + '.' + claims;
  const signature = await crypto.subtle.sign('RSASSA-PKCS1-v1_5', key, encode.encode(message));
  return message + '.' + b64url(new Uint8Array(signature));
}

function githubPost(fetch, url, authorization, payload) {
  return fetch(url, {
    method: 'POST',
    redirect: 'manual', // Reject redirect responses without forwarding the authorization header.
    signal: AbortSignal.timeout(10000),
    headers: {
      Authorization: 'Bearer ' + authorization,
      Accept: 'application/vnd.github+json',
      'Content-Type': 'application/json',
      'User-Agent': 'stock-pred-morning-recovery',
      'X-GitHub-Api-Version': '2026-03-10',
    },
    body: JSON.stringify(payload),
  });
}

async function publicCompletion(fetch, day, now) {
  async function read(name) {
    const response = await fetch(PAGES + name + '?check=' + now, {
      headers: { 'Cache-Control': 'no-cache' }, signal: AbortSignal.timeout(8000),
    });
    if (!response.ok) throw new Error('Pages HTTP ' + response.status);
    return response;
  }
  const receipt = await (await read('stock-radar-morning-v1.json')).json();
  const clock = receipt?.checked_at;
  if (receipt?.schema_version !== 1 || receipt.complete !== true || receipt.kst_date !== day
      || typeof clock !== 'string' || !/(?:Z|[+-]\d{2}:\d{2})$/.test(clock)
      || !Number.isFinite(Date.parse(clock)) || SEOUL_DATE.format(Date.parse(clock)) !== day
      || !/^https:\/\/github\.com\/Junhyuk\/stock_pred\/actions\/runs\/[1-9]\d*$/.test(receipt.run_url ?? '')
      || !PAYLOADS.every(name => /^[a-f0-9]{64}$/.test(receipt.payload_checksums?.[name] ?? ''))) {
    return false;
  }
  const snapshot = await (await read('stock-radar-morning-model-b-v1.json')).arrayBuffer();
  const hash = await crypto.subtle.digest('SHA-256', snapshot);
  const hex = Array.from(new Uint8Array(hash), b => b.toString(16).padStart(2, '0')).join('');
  return hex === receipt.payload_checksums['model_b_forecast.json'];
}

export async function checkMorning(event, env, {
  fetch = globalThis.fetch, now = Date.now(), logger = console,
} = {}) {
  const smoke = env.WATCHDOG_SMOKE === 'true';
  const slot = smoke ? '07:30' : SLOTS.get(event.cron);
  const day = SEOUL_DATE.format(event.scheduledTime);
  const report = { day, slot, smoke };
  if (!slot || SEOUL_DATE.format(now) !== day
      || (!smoke && (SEOUL_TIME.format(event.scheduledTime) !== slot
        || now < event.scheduledTime || (slot !== '09:07' && SEOUL_TIME.format(now) >= '08:35')))) {
    logger.info({ ...report, outcome: 'slot_closed' });
    return 'slot_closed';
  }

  // The final audit also verifies the day's market deployment on GitHub.
  if (!smoke && slot !== '09:07') {
    try {
      if (await publicCompletion(fetch, day, now)) {
        logger.info({ ...report, outcome: 'published' });
        return 'published';
      }
    } catch {
      logger.warn({ ...report, outcome: 'pages_unavailable' });
    }
  }

  try {
    const jwt = await appJwt(env, now);
    const installation = await githubPost(fetch, API + '/app/installations/' + env.GITHUB_APP_INSTALLATION_ID + '/access_tokens',
      jwt, { repositories: ['stock_pred'], permissions: { actions: 'write' } });
    if (!installation.ok) throw new Error('GitHub installation token HTTP ' + installation.status);
    const { token } = await installation.json();
    if (typeof token !== 'string' || !token) throw new Error('GitHub installation token is missing');
    const inputs = { recovery_date: day, recovery_slot: slot };
    if (smoke) inputs.check_morning_recovery = true;
    const dispatch = await githubPost(fetch, DISPATCH, token, { ref: 'master', inputs });
    if (!dispatch.ok) throw new Error('GitHub dispatch HTTP ' + dispatch.status);
    const response = dispatch.status === 200 ? await dispatch.json() : {};
    const runId = Number.isSafeInteger(response.workflow_run_id) ? response.workflow_run_id : null;
    logger.info({ ...report, outcome: 'dispatched', run_id: runId });
    return 'dispatched';
  } catch (error) {
    logger.error({ ...report, outcome: 'dispatch_failed' });
    throw error;
  }
}

export default {
  scheduled(event, env, ctx) {
    ctx.waitUntil(checkMorning(event, env));
  },
};

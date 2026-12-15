import { pathToFileURL, fileURLToPath } from 'node:url';
import path from 'node:path';

const fail = code => Object.assign(new Error(code), { publicCode: code });
const deadCodes = new Set(['account_deactivated', 'account_deleted', 'account_banned']);

function mfaDiagnostic(flow, response, payload) {
  const value = typeof payload?.continue_url === 'string' ? payload.continue_url : '';
  const url = new URL(value || '/', 'https://auth.openai.com');
  const page = String(payload?.page?.type || '');
  const pages = new Set(['mfa_challenge', 'totp', 'external_url', 'oauth_consent', 'email_verification']);
  const paths = new Set(['/log-in', '/log-in/password', '/authorize/resume', '/api/accounts/authorize/resume',
    '/email-verification', '/sign-in-with-chatgpt/consent', '/api/auth/callback/openai']);
  return {
    http_status: response.status,
    has_error: Boolean(payload?.error),
    has_continue: Boolean(value),
    nested_continue: Boolean(payload?.page?.payload?.continue_url || payload?.payload?.continue_url),
    page: !page ? 'missing' : pages.has(page) ? page : 'other',
    path: !value ? 'missing' : paths.has(url.pathname) ? url.pathname : 'other',
    query_mentions_mfa: /mfa|2fa/i.test(url.search),
    is_mfa: Boolean(flow.isMfaChallenge({ pageType: page, continueUrl: value })),
  };
}

function observeMfa(flow) {
  let diagnostic;
  if (typeof flow.mfaValidate !== 'function') return () => diagnostic;
  const validate = flow.mfaValidate;
  flow.mfaValidate = async function (...args) {
    // Session setup replaces fetch, so observe only the active MFA operation.
    const fetch = this.fetch;
    const observed = async (...request) => {
      const response = await fetch.apply(this, request);
      try {
        if (new URL(String(request[0])).pathname === '/api/accounts/mfa/verify') {
          diagnostic = mfaDiagnostic(this, response, await response.clone().json().catch(() => null));
        }
      } catch { /* Diagnostics must not change authentication behavior. */ }
      return response;
    };
    this.fetch = observed;
    try { return await validate.apply(this, args); }
    finally { if (this.fetch === observed) this.fetch = fetch; }
  };
  return () => diagnostic;
}

export async function loadRuntime(root) {
  const load = name => import(pathToFileURL(path.join(root, name)).href);
  return {
    ...await load('account-login-worker/flow.mjs'),
    ...await load('account-login-worker/login-trace.mjs'),
    ...await load('third_party/gpt_auth_bridge/login-service/src/services/request-scope.js'),
    ...await load('third_party/gpt_auth_bridge/login-service/lib/execution-limits.js'),
    ...await load('third_party/gpt_auth_bridge/login-service/lib/curl-cffi-fetch.js'),
  };
}

export async function runLogin(input, runtime, { signal } = {}) {
  const controller = new AbortController();
  const abort = () => controller.abort(fail('LOGIN_TIMEOUT'));
  signal?.addEventListener('abort', abort, { once: true });
  if (signal?.aborted) abort();
  const timeout = Math.max(1000, Math.min(600000, Number(input?.timeout_ms) || 240000));
  const timer = setTimeout(abort, timeout);
  const execution = { signal: controller.signal, cleanups: new Set() };
  const trace = runtime.createLoginTrace();
  trace.begin('start');
  let flow, account, reply, readMfa, upstreamCode = '';
  try {
    const email = String(input?.email || '').trim().toLowerCase();
    if (!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email)
      || typeof input.password !== 'string' || !input.password || input.password.length > 4096) throw fail('INVALID_INPUT');
    const proxy = String(input.proxy_url || '');
    if (proxy) {
      const url = new URL(proxy);
      if (!['http:', 'https:', 'socks5:', 'socks5h:'].includes(url.protocol) || !url.hostname
        || url.search || url.hash || (url.pathname && url.pathname !== '/')) throw fail('INVALID_INPUT');
    }
    account = { email, openai_password: input.password,
      two_factor_secret: runtime.validateTotpSecret(String(input.totp || '').replaceAll(' ', '').toUpperCase()),
      two_factor_factor_id: '' };
    reply = await runtime.executions.run(execution, async () => {
      controller.signal.throwIfAborted();
      flow = runtime.createFlow(account, proxy, trace);
      // This is the login preference used before reset-2FA, without the reset steps.
      flow.preferEmailPasswordAlternative = true;
      // OAuth codes/state can contain "mfa"; only the page and path identify a challenge.
      const isMfaChallenge = flow.isMfaChallenge?.bind(flow);
      if (isMfaChallenge) flow.isMfaChallenge = ({ continueUrl = '', ...result } = {}) =>
        isMfaChallenge({ ...result, continueUrl: flow.pathOf(continueUrl) });
      readMfa = observeMfa(flow);
      const formatError = flow.formatErrorResponse.bind(flow);
      flow.formatErrorResponse = async response => {
        const payload = await response.clone().json().catch(() => null);
        if (deadCodes.has(payload?.error?.code)) upstreamCode = payload.error.code;
        return formatError(response);
      };
      const result = await runtime.untilAborted(flow.loginChatGptWebWithPasswordTotp(), controller.signal);
      const session = result?.session;
      if (!result?.accessToken || !session || typeof session !== 'object') throw fail('UPSTREAM_FAILED');
      if (String(session.user?.email || '').trim().toLowerCase() !== email) throw fail('TOKEN_IDENTITY');
      // Transfer only the Web session fields consumed by 5000, never Cookie storage or RT.
      const pick = (source, keys) => Object.fromEntries(keys.filter(key => source?.[key] != null).map(key => [key, source[key]]));
      trace.record('start', 'succeeded');
      return { ok: true, session: { accessToken: result.accessToken,
        user: pick(session.user, ['id', 'name', 'email']),
        account: pick(session.account, ['id', 'planType', 'structure']),
        ...(typeof session.expires === 'string' ? { expires: session.expires } : {}) }, steps: trace.snapshot() };
    });
  } catch (error) {
    trace.capture(error);
    reply = { ok: false, code: upstreamCode || runtime.safeFailure(error),
      diagnostic: { ...runtime.failureDiagnostic(error, 'start'), ...(readMfa?.() ? { mfa: readMfa() } : {}) } };
  } finally {
    clearTimeout(timer);
    signal?.removeEventListener('abort', abort);
    execution.closed = true;
    controller.abort();
    const cleaned = await Promise.allSettled([
      ...[...execution.cleanups].map(cleanup => Promise.resolve().then(cleanup)),
      Promise.resolve().then(() => flow?.dispose()),
      Promise.resolve().then(() => runtime.loginBrowserPool.close()),
      Promise.resolve().then(() => runtime.closeHttpWorkers()),
    ]);
    execution.cleanups.clear();
    if (account) { account.openai_password = ''; account.two_factor_secret = ''; }
    if (cleaned.some(result => result.status === 'rejected') && reply?.ok) {
      reply = { ok: false, code: 'LOGIN_CLEANUP_FAILED' };
    }
  }
  return reply;
}

async function main() {
  const controller = new AbortController();
  const stop = () => controller.abort();
  process.on('SIGTERM', stop);
  process.on('SIGINT', stop);
  let reply;
  try {
    const runtime = await loadRuntime(path.resolve(process.argv[2]));
    if (process.argv[3] === '--check') {
      reply = { ok: true, mode: 'web_login_only' };
      await runtime.loginBrowserPool.close();
      await runtime.closeHttpWorkers();
    } else {
      let raw = '';
      for await (const chunk of process.stdin) {
        raw += chunk;
        if (raw.length > 65536) throw fail('INVALID_INPUT');
      }
      const input = JSON.parse(raw);
      raw = '';
      reply = await runLogin(input, runtime, { signal: controller.signal });
      input.password = ''; input.totp = '';
    }
  } catch {
    reply = { ok: false, code: 'LOGIN_RUNTIME_UNAVAILABLE' };
  } finally {
    process.removeListener('SIGTERM', stop);
    process.removeListener('SIGINT', stop);
  }
  process.stdout.write(JSON.stringify(reply) + '\n');
  process.exitCode = reply.ok ? 0 : 1;
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) await main();

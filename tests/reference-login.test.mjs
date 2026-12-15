import assert from 'node:assert/strict';
import test from 'node:test';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { loadRuntime, runLogin } from '../tools/reference-login.mjs';

const root = process.env.ACCOUNT_LOGIN_REFERENCE_ROOT
  || fileURLToPath(new URL('../../../sub9007/wuli29008/', import.meta.url));
const reference = await loadRuntime(root);
const { createLoginChallengeMethods } = await import(pathToFileURL(
  `${root}/third_party/gpt_auth_bridge/login-service/src/services/auth/flow/login-challenges.js`).href);
const input = () => ({ email: 'User@example.com', password: 'private-password', totp: 'JBSWY3DPEHPK3PXP',
  proxy_url: 'socks5h://fixture:password@proxy.invalid:1080', timeout_ms: 1000 });

function fixture(operation) {
  const calls = [];
  let savedAccount;
  const flow = {
    pathOf: value => new URL(value || '/', 'https://auth.openai.com').pathname,
    async formatErrorResponse(response) { return `${response.status} ${await response.text()}`; },
    async loginChatGptWebWithPasswordTotp() {
      calls.push('web_login');
      assert.equal(this.preferEmailPasswordAlternative, true);
      assert(reference.executions.getStore()?.signal);
      return operation ? operation(this) : { accessToken: 'private-web-token', storageState: 'private-cookie',
        session: { accessToken: 'private-web-token', refresh_token: 'private-refresh-token',
          user: { email: 'user@example.com', id: 'user-1' }, account: { id: 'account-1', planType: 'free' } } };
    },
    async dispose() { calls.push('dispose'); },
  };
  for (const method of ['enrollTotpMfa', 'activateTotpEnrollment', 'disableTotpMfa', 'logoutAllChatGptSessions',
    'loginCodexWithPhone', 'exchangeCodeForToken']) flow[method] = () => assert.fail(`unexpected ${method}`);
  const runtime = { ...reference,
    createFlow(account, proxy) {
      savedAccount = account;
      assert.equal(account.email, 'user@example.com');
      assert.equal(account.openai_password, 'private-password');
      assert.equal(account.two_factor_secret, 'JBSWY3DPEHPK3PXP');
      assert.equal(proxy, input().proxy_url);
      reference.registerRequestCleanup(() => { calls.push('scope_cleanup'); });
      return flow;
    },
    loginBrowserPool: { async close() { calls.push('browser_close'); } },
    async closeHttpWorkers() { calls.push('http_close'); },
  };
  return { runtime, calls, get account() { return savedAccount; } };
}

test('MFA diagnostics preserve rejection and never include response secrets', async () => {
  const f = fixture(async flow => {
    // The real Web login also resets fetch before reaching the MFA stage.
    flow.fetch = async () => new Response(JSON.stringify({
      continue_url: 'https://auth.openai.com/authorize/resume?state=private-mfa-state',
      page: { type: 'private-page-type' }, error: { message: 'private-token' },
    }));
    const currentFetch = flow.fetch;
    await assert.rejects(flow.mfaValidate(), /MFA_UNCONFIRMED/);
    assert.equal(flow.fetch, currentFetch);
    throw Object.assign(new Error('MFA_UNCONFIRMED'), { publicCode: 'MFA_UNCONFIRMED' });
  });
  const create = f.runtime.createFlow;
  f.runtime.createFlow = (...args) => {
    const flow = create(...args);
    flow.isMfaChallenge = result => result.continueUrl.includes('mfa');
    flow.mfaValidate = async function () {
      const response = await this.fetch('https://auth.openai.com/api/accounts/mfa/verify');
      assert.equal((await response.json()).error.message, 'private-token');
      throw new Error('MFA_UNCONFIRMED');
    };
    return flow;
  };
  const reply = await runLogin(input(), f.runtime);
  assert.equal(reply.code, 'MFA_UNCONFIRMED');
  assert.deepEqual(reply.diagnostic.mfa, { http_status: 200, has_error: true, has_continue: true,
    nested_continue: false, page: 'other', path: '/authorize/resume', query_mentions_mfa: true, is_mfa: false });
  assert.doesNotMatch(JSON.stringify(reply), /private-|JBSWY/);
});

test('real MFA validation ignores callback query/fragment but still requires a successful transition', async () => {
  const callback = 'https://chatgpt.com/api/auth/callback/openai?code=private-mfa-code&state=private-2fa-state#totp';
  for (const [name, status, payload, valid] of [
    ['callback', 200, { continue_url: callback, page: { type: 'external_url' } }, true],
    ['relative callback', 200, { continue_url: '/api/auth/callback/openai?code=mfa&state=2fa' }, true],
    ['missing continuation', 200, {}, false],
    ['error payload', 200, { error: { code: 'invalid_otp' }, continue_url: callback }, false],
    ['MFA page', 200, { continue_url: callback, page: { type: 'mfa_challenge' } }, false],
    ['TOTP page', 200, { continue_url: callback, page: { type: 'totp' } }, false],
    ['MFA path', 200, { continue_url: 'https://auth.openai.com/mfa-challenge/factor?code=ok' }, false],
    ['2FA path', 200, { continue_url: 'https://auth.openai.com/two-factor' }, false],
    ['login path', 200, { continue_url: 'https://auth.openai.com/log-in?code=mfa' }, false],
    ['password path', 200, { continue_url: 'https://auth.openai.com/log-in/password' }, false],
    ['invalid code', 401, { error: { code: 'invalid_otp' } }, false],
  ]) {
    let savedFlow, writes = 0;
    const f = fixture(async flow => {
      const result = await flow.mfaValidate({ continueUrl: 'https://auth.openai.com/mfa-challenge/factor' });
      if (name === 'callback') assert.equal(result.continueUrl, callback);
      return { accessToken: 'private-web-token', session: { user: { email: 'user@example.com' } } };
    });
    const create = f.runtime.createFlow;
    f.runtime.createFlow = (...args) => {
      savedFlow = create(...args);
      return Object.assign(savedFlow, createLoginChallengeMethods({ generateTotpCode: () => '123456' }), {
        account: args[0], browserHeaders: value => value, log() {}, assertSupportedAuthStep() {},
        fetchSentinelToken: async () => '',
        async fetch(url, options) {
          if (options.method === 'GET') return new Response('');
          writes += 1;
          assert.equal(JSON.parse(options.body).id, 'factor');
          return new Response(JSON.stringify(payload), { status });
        },
      });
    };
    const reply = await runLogin(input(), f.runtime);
    assert.equal(reply.ok, valid, name);
    assert.equal(savedFlow.verifiedMfaFactorId, valid ? 'factor' : undefined, name);
    assert.equal(writes, 1, name);
    if (!valid) assert(!JSON.stringify(reply).includes('private-'), name);
  }
});

test('uses the reset-2FA login preference, returns Web AT only, and releases resources', async () => {
  const f = fixture();
  const reply = await runLogin(input(), f.runtime);
  assert.equal(reply.ok, true);
  assert.equal(reply.session.accessToken, 'private-web-token');
  assert.equal(reply.session.account.planType, 'free');
  assert.doesNotMatch(JSON.stringify(reply), /private-cookie|private-refresh-token|private-password|JBSWY/);
  assert.equal(f.account.openai_password, '');
  assert.equal(f.account.two_factor_secret, '');
  assert.deepEqual(f.calls.sort(), ['browser_close', 'dispose', 'http_close', 'scope_cleanup', 'web_login']);
});

test('a session for a different account is rejected', async () => {
  const f = fixture(async () => ({ accessToken: 'private-web-token', session: { user: { email: 'other@example.com' } } }));
  const reply = await runLogin(input(), f.runtime);
  assert.equal(reply.code, 'TOKEN_IDENTITY');
  assert.equal(reply.ok, false);
  assert(!JSON.stringify(reply).includes('private-web-token'));
  assert(f.calls.includes('dispose'));
});

test('structured account suspension remains distinct from a network 403', async () => {
  for (const code of ['account_deactivated', 'account_deleted', 'account_banned', 'forbidden']) {
    const f = fixture(async flow => {
      await flow.formatErrorResponse(new Response(JSON.stringify({ error: { code } }), { status: 403 }));
      throw Object.assign(new Error('private-password private-cookie'), { status: 403 });
    });
    const reply = await runLogin(input(), f.runtime);
    assert.equal(reply.code, code === 'forbidden' ? 'UPSTREAM_FORBIDDEN' : code);
    assert.equal(reply.diagnostic.http_status, 403);
    assert.doesNotMatch(JSON.stringify(reply), /private-password|private-cookie/);
    assert(f.calls.includes('browser_close'));
  }
});

test('arbitrary error text cannot classify an account as suspended or leak secrets', async () => {
  const f = fixture(async () => { throw new Error('private-password account_deactivated private-cookie'); });
  const reply = await runLogin(input(), f.runtime);
  assert.equal(reply.code, 'UPSTREAM_FAILED');
  assert.doesNotMatch(JSON.stringify(reply), /private-password|private-cookie|account_deactivated/);
});

test('an unavailable password choice reports the required email step without another login', async () => {
  const f = fixture(async () => { throw Object.assign(new Error('email required'), {
    code: 'EMAIL_VERIFICATION_REQUIRED', authPath: '/email-verification', authStep: 'email_verification',
  }); });
  const reply = await runLogin(input(), f.runtime);
  assert.equal(reply.code, 'EMAIL_VERIFICATION_REQUIRED');
  assert.equal(reply.diagnostic.auth_path, '/email-verification');
  assert.equal(f.calls.filter(value => value === 'web_login').length, 1);
});

test('deadline aborts a stalled operation and completes cleanup', async () => {
  const f = fixture(() => new Promise(() => {}));
  const reply = await runLogin(input(), f.runtime);
  assert.equal(reply.code, 'LOGIN_TIMEOUT');
  for (const call of ['dispose', 'scope_cleanup', 'browser_close', 'http_close']) assert(f.calls.includes(call));
});

test('caller cancellation propagates to the isolated request', async () => {
  const controller = new AbortController();
  const f = fixture(() => { controller.abort(); return new Promise(() => {}); });
  const reply = await runLogin(input(), f.runtime, { signal: controller.signal });
  assert.equal(reply.code, 'LOGIN_TIMEOUT');
  assert(f.calls.includes('dispose'));
});

test('cleanup failure cannot report a completed login', async () => {
  const f = fixture();
  f.runtime.loginBrowserPool.close = async () => { throw new Error('private-cookie'); };
  const reply = await runLogin(input(), f.runtime);
  assert.deepEqual(reply, { ok: false, code: 'LOGIN_CLEANUP_FAILED' });
});

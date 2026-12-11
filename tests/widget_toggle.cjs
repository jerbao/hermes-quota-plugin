// Drives the account switch of desktop/plugin.js (AccountControls) on top of widget_multicard.cjs:
// quotaCli and invalidateQueries are replaced by promises the scenario resolves by hand.
const { renderWidget } = require('./widget_multicard.cjs');

const OWNER = { connectionId: 'c1', profile: 'p1' };
const tick = () => new Promise((r) => setTimeout(r, 0));
const unhandled = [];
process.on('unhandledRejection', (e) => unhandled.push(String(e && e.message)));
const deferred = () => { let resolve, reject; const p = new Promise((a, b) => { resolve = a; reject = b; }); return { p, resolve, reject }; };

function* walk(n) {
  if (Array.isArray(n)) { for (const i of n) yield* walk(i); return; }
  if (!n || typeof n !== 'object') return;
  yield n;
  if (n.props && n.props.children != null) yield* walk(n.props.children);
}

const data = (enabled) => ({ fetched_at: '2026-01-02T03:04:05Z', age_s: 3, providers: { 'proxy-claude:a': {
  label: 'proxy-claude · a', provider: 'proxy-claude', account_id: 'a', account_label: 'a',
  enabled, state: enabled ? 'ready' : 'disabled', windows: [{ label: '5h', used_percent: 10 }] } } });

function setup() {
  const h = renderWidget({ data: data(true), owner: OWNER, expose: true });
  const sw = () => [...walk(h.runPass())].find((n) => n.type === 'input' && n.props['aria-label'] === 'Enabled');
  const rename = () => [...walk(h.runPass())].find((n) => n.props && n.props.title === 'Rename account');
  const atom = () => JSON.stringify(require('node:vm').runInContext('toggleAtom.get()', h.context));
  const cli = deferred(); const inval = deferred();
  h.calls.cli = []; h.calls.invalidated = 0;
  h.context.quotaCli = (scope, argv) => { h.calls.cli.push(argv); return cli.p; };
  h.context.useQueryClient = () => ({ invalidateQueries: () => { h.calls.invalidated++; return inval.p; } });
  h.context.window = { prompt: () => ' newname ' };
  return { h, sw, rename, atom, cli, inval };
}

async function scenario(name) {
  const { h, sw, rename, atom, cli, inval } = setup();
  const out = { checkedBefore: sw().props.checked, atomBefore: atom() };
  if (name === 'rename') {
    rename().props.onClick();
    await tick();
    out.atomDuring = atom();
    cli.resolve({ output: '{"ok":true}' }); await tick();
    inval.resolve(); await tick(); await tick();
    out.cli = h.calls.cli; out.atomAfter = atom(); out.checkedAfter = sw().props.checked;
    return out;
  }
  if (name === 'pending') {
    sw().props.onCheckedChange(false);
    out.checkedNow = sw().props.checked;             // before quotaCli answers
    out.atomNow = atom();
    out.cli = h.calls.cli.slice();
    h.options.data = data(true);                     // new poll, old data
    out.afterPoll = sw().props.checked;
    h.remount();                                     // card re-created
    out.afterRemount = sw().props.checked;
    out.disabledAfterRemount = sw().props.disabled;
    out.renameDisabledAfterRemount = rename().props.disabled;
    cli.resolve({ output: '{"ok":true}' }); await tick(); await tick();
    out.afterCliBeforeInvalidate = [sw().props.checked, atom()];
    h.options.data = data(false);
    inval.resolve(); await tick(); await tick();
    out.disabledAfter = sw().props.disabled;
    out.renameDisabledAfter = rename().props.disabled;
    out.atomAfter = atom();
    out.followsProviderFalse = sw().props.checked;
    h.options.data = data(true);
    out.followsProviderTrue = sw().props.checked;
    out.invalidated = h.calls.invalidated;
    return out;
  }
  if (name === 'invalidate-rejects') {
    sw().props.onCheckedChange(false);
    cli.resolve({ output: '{"ok":true}' }); await tick(); await tick();
    h.options.data = data(false);
    inval.reject(new Error('net')); await tick(); await tick();
    out.atomAfter = atom(); out.checkedAfter = sw().props.checked; out.disabledAfter = sw().props.disabled;
    out.unhandled = unhandled.slice();
    return out;
  }
  // failures
  sw().props.onCheckedChange(false);
  out.checkedNow = sw().props.checked;
  if (name === 'fail-throws') cli.reject(new Error('boom')); else cli.resolve({ output: '{"ok":false}' });
  await tick(); await tick();
  out.beforeInvalidate = [sw().props.checked, atom()];   // invalidate still pending
  inval.resolve(); await tick(); await tick();
  out.checkedAfter = sw().props.checked; out.atomAfter = atom(); out.toasts = h.calls.toasts.slice();
  return out;
}

(async () => {
  const res = {};
  for (const n of ['pending', 'fail-ok-false', 'fail-throws', 'invalidate-rejects', 'rename']) res[n] = await scenario(n);
  process.stdout.write(JSON.stringify(res));
})();

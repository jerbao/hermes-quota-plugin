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

const T_DRAIN = 'Drain: no new chats; turns off when its chats go idle';
const T_NOW = 'Turn off now: chats in progress move to another account';
const T_UNDRAIN = 'Cancel drain: take new chats again';
const data = (enabled, state = enabled ? 'ready' : 'disabled') => ({ fetched_at: '2026-01-02T03:04:05Z', age_s: 3, providers: { 'proxy-claude:a': {
  label: 'proxy-claude · a', provider: 'proxy-claude', account_id: 'a', account_label: 'a',
  enabled, state, windows: [{ label: '5h', used_percent: 10 }] } } });

function setup(d = data(true)) {
  const h = renderWidget({ data: d, owner: OWNER, expose: true });
  const sw = () => [...walk(h.runPass())].find((n) => n.type === 'input' && (n.props['aria-label'] === 'Enabled' || n.props['aria-label'] === T_NOW));
  const drain = () => [...walk(h.runPass())].find((n) => n.props && n.props.title === T_DRAIN);
  const rename = () => [...walk(h.runPass())].find((n) => n.props && n.props.title === 'Rename account');
  const undrain = () => [...walk(h.runPass())].find((n) => n.props && n.props.title === T_UNDRAIN);
  const atom = () => JSON.stringify(require('node:vm').runInContext('toggleAtom.get()', h.context));
  const cli = deferred(); const inval = deferred();
  h.calls.cli = []; h.calls.invalidated = 0;
  h.context.quotaCli = (scope, argv) => { h.calls.cli.push(argv); return cli.p; };
  h.context.useQueryClient = () => ({ invalidateQueries: () => { h.calls.invalidated++; return inval.p; } });
  h.context.window = { prompt: () => ' newname ' };
  return { h, sw, rename, drain, undrain, atom, cli, inval };
}

async function drainStates() {
  const out = {};
  for (const [k, d] of [['ready', data(true)], ['draining', data(true, 'draining')], ['auto', data(true, 'auto_draining')], ['disabled', data(false)]]) {
    const { h, sw, drain, undrain } = setup(d);
    out[k] = { drain: !!drain(), undrain: !!undrain(), checked: sw().props.checked, label: sw().props['aria-label'], draining: JSON.stringify(h.runPass()).includes('"draining"'), saving: JSON.stringify(h.runPass()).includes('"saving quota until the reset"') };
  }
  return out;
}

// Card header (first child of the data-provider node) and whole card, as text, for an account with a plan.
function planCards() {
  const text = (n) => Array.isArray(n) ? n.map(text).join(' ') : n && typeof n === 'object' ? text(n.props && n.props.children) : n == null || typeof n === 'boolean' ? '' : String(n);
  const out = {};
  for (const state of ['auto_draining', 'draining', 'ready']) {
    const d = data(true, state);
    Object.assign(d.providers['proxy-claude:a'], { plan: 'Max', account_label: 'alice' });
    const cards = [...walk(setup(d).h.runPass())].filter((n) => n.props && n.props['data-provider']);
    out[state] = { cards: cards.length, header: text([].concat(cards[0].props.children)[0]), card: text(cards[0]) };
  }
  return out;
}

async function drainClick() {
  const { h, sw, rename, drain, cli, inval } = setup();
  const out = {};
  drain().props.onClick();
  out.cli = h.calls.cli.slice();
  out.locked = [sw().props.disabled, rename().props.disabled, drain().props.disabled];
  cli.resolve({ output: '{"ok":true}' }); await tick(); await tick();
  out.lockedBeforeInvalidate = [sw().props.disabled, rename().props.disabled, drain().props.disabled];
  h.options.data = data(true, 'draining');
  inval.resolve(); await tick(); await tick();
  out.after = { sw: sw().props.disabled, rename: rename().props.disabled, drain: !!drain() };
  return out;
}

async function undrainClick() {
  const { h, sw, rename, drain, undrain, cli, inval } = setup(data(true, 'draining'));
  const out = {};
  undrain().props.onClick();
  out.cli = h.calls.cli.slice();
  out.locked = [sw().props.disabled, rename().props.disabled, undrain().props.disabled];
  cli.resolve({ output: '{"ok":true}' }); await tick(); await tick();
  out.lockedBeforeInvalidate = [sw().props.disabled, rename().props.disabled, undrain().props.disabled];
  h.options.data = data(true);
  inval.resolve(); await tick(); await tick();
  out.after = { sw: sw().props.disabled, rename: rename().props.disabled, undrain: !!undrain(), drain: !!drain() };
  return out;
}

async function switchInDraining() {
  const { h, sw, cli, inval } = setup(data(true, 'draining'));
  const out = { label: sw().props['aria-label'] };
  sw().props.onCheckedChange(false);
  out.cli = h.calls.cli.slice();
  cli.resolve({ output: '{"ok":true}' }); inval.resolve(); await tick(); await tick();
  return out;
}

async function drainFails(how) {
  const { h, drain, cli, inval } = setup();
  drain().props.onClick();
  if (how === 'throws') cli.reject(new Error('boom')); else cli.resolve({ output: '{"ok":false}' });
  inval.resolve(); await tick(); await tick();
  return h.calls.toasts.slice();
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
  res.drainStates = await drainStates(); res.planCards = planCards(); res.drainClick = await drainClick(); res.undrainClick = await undrainClick();
  res.switchInDraining = await switchInDraining(); res.drainFailsOk = await drainFails('ok'); res.drainFailsThrows = await drainFails('throws');
  process.stdout.write(JSON.stringify(res));
})().catch((e) => { process.stderr.write(String(e && e.stack)); process.exit(1); });

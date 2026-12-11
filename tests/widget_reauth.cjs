// Drives the reauth flow of desktop/plugin.js on top of widget_multicard.cjs:
// quotaCli is replaced, clicks/typing go through the rendered props, and the
// pane is re-rendered (a new poll, or a remount that drops every useState slot).
const { renderWidget } = require('./widget_multicard.cjs');

const OWNER = { connectionId: 'c1', profile: 'p1' };
const tick = () => new Promise((r) => setTimeout(r, 0));

function* walk(n) {
  if (Array.isArray(n)) { for (const i of n) yield* walk(i); return; }
  if (!n || typeof n !== 'object') return;
  yield n;
  if (n.props && n.props.children != null) yield* walk(n.props.children);
}
const text = (n) => (n == null || typeof n === 'boolean' ? '' : Array.isArray(n) ? n.map(text).join('')
  : typeof n !== 'object' ? String(n) : text(n.props && n.props.children));

function record(state, used) {
  const r = { label: 'proxy-claude · a', provider: 'proxy-claude', account_id: 'a', account_label: 'a',
    enabled: true, state, windows: [{ label: '5h', used_percent: used }] };
  if (state === 'reauth_required') r.unavailable_reason = 'reauth-required';
  return r;
}
const data = (state, used = 10) => ({ fetched_at: '2026-01-02T03:04:05Z', age_s: 3,
  providers: { 'proxy-claude:a': record(state, used) } });

async function scenario(name) {
  const h = renderWidget({ data: data('reauth_required'), owner: OWNER, expose: true });
  const tree = () => h.runPass();
  const button = (label) => [...walk(tree())].find((n) => n.type === 'button' && text(n) === label);
  const area = () => [...walk(tree())].find((n) => n.type === 'textarea');
  let reply = { ok: true, login: { stage_id: 's1', authorization_url: 'https://claude.ai/x' } };
  h.context.quotaCli = async (scope, argv) => {
    h.calls.cli = (h.calls.cli || []).concat([argv]);
    if (reply instanceof Error) throw reply;
    return { output: JSON.stringify(reply) };
  };
  const out = { calls: h.calls };
  if (name === 'render') {
    out.reauthText = text(tree());
    out.hasButton = !!button('Sign in again');
    h.options.data = data('ready');
    out.readyHasButton = !!button('Sign in again');
    out.readyText = text(tree());
    h.options.data = data('disabled');
    out.disabledHasButton = !!button('Sign in again');
    return out;
  }
  if (name === 'refresh') {
    button('Sign in again').props.onClick();
    await tick();
    out.panel = !!area();
    out.opened = h.calls.opened.slice();
    const typed = 'http://localhost:1455/cb?code=abc&state=xyz';
    area().props.onChange({ target: { value: typed } });
    out.typed = area().props.value;
    h.options.data = data('reauth_required', 55);      // new poll, new numbers
    out.afterPoll = area().props.value;
    h.options.data = { ...data('reauth_required', 70), age_s: 9 };
    out.afterSecondPoll = area().props.value;
    h.remount();                                        // card re-created: every useState slot is gone
    out.afterRemount = area().props.value;
    return out;
  }
  if (name === 'non-https') {
    for (const url of ['http://claude.ai/x', 'javascript:alert(1)', '', undefined]) {
      reply = { ok: true, login: { stage_id: 's1', authorization_url: url } };
      button('Sign in again').props.onClick();
      await tick();
      (out.panels = out.panels || []).push(!!area());
    }
    out.opened = h.calls.opened.slice();
    out.toasts = h.calls.toasts.slice();
    return out;
  }
  // submit scenarios
  button('Sign in again').props.onClick();
  await tick();
  area().props.onChange({ target: { value: '  http://localhost:1455/cb?code=SECRET  ' } });
  reply = name === 'submit-ok' ? { ok: true, login: { status: 'connected' } }
    : name === 'submit-pending' ? { ok: true, login: { status: 'pending' } }
    : name === 'submit-throws' ? new Error('boom')
    : { ok: false, error: 'ValueError' };
  const submit = [...walk(tree())].find((n) => n.type === 'button' && text(n) === 'Finish sign-in');
  out.submitDisabledBefore = !!submit.props.disabled;
  submit.props.onClick();
  await tick(); await tick();
  out.panelAfter = !!area();
  out.toasts = h.calls.toasts.slice();
  out.cli = h.calls.cli;
  return out;
}

(async () => {
  const names = ['render', 'refresh', 'non-https', 'submit-ok', 'submit-pending', 'submit-throws', 'submit-error'];
  const res = {};
  for (const n of names) res[n] = await scenario(n);
  process.stdout.write(JSON.stringify(res));
})();

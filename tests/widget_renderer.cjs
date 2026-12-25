// Run the actual uncompiled widget with SDK/hook boundaries stubbed offline.
const fs = require('node:fs');
const vm = require('node:vm');
function renderWidget(options = {}) {
  const jsx = (type, props) => typeof type === 'function' ? type(props || {}) : {type, props: props || {}};
  const atom = value => ({get: () => value, set: v => { value = v; }});
  let translations = {};
  // `persistMemo`: useMemo keeps its value across renders like React (slot by
  // call order, deps compared with Object.is); a script calls RERENDER between them.
  const memos = [];
  let memoSlot = 0;
  const memo = (factory, deps) => {
    const slot = memoSlot++;
    const prev = memos[slot];
    if (prev && deps && prev.deps.every((d, i) => Object.is(d, deps[i]))) return prev.value;
    memos[slot] = {deps, value: factory()};
    return memos[slot].value;
  };
  const Clock = options.now === undefined ? Date : class extends Date {
    constructor(...args) { super(...(args.length ? args : [options.now])); }
    static now() { return Date.parse(options.now); }
  };
  const context = {
    atom, jsx, jsxs: jsx, cn: (...args) => args.filter(Boolean).join(' '),
    useValue: a => a.get(), useEffect: () => {}, useMemo: options.persistMemo ? memo : f => f(),
    RERENDER: owner => { options.owner = owner; memoSlot = 0; },
    useRef: v => ({current: v}), useState: v => [v === 'list' && options.view ? options.view : typeof v === 'function' ? v() : v, () => {}],
    usePluginI18n: () => (key, ...args) => typeof translations[key] === 'function' ? translations[key](...args) : translations[key] || key,
    // With `storage`, the quota query mimics React Query around the real
    // useQuota options: placeholderData shows while pending, never after an error.
    useQuery: opts => {
      if (!options.storage) return {data: options.data, isError: !!options.isError, isPlaceholderData: !!options.isPlaceholderData, dataUpdatedAt: options.dataUpdatedAt};
      if (opts.queryKey?.[0] !== 'quota' || opts.queryKey[1] !== 'widget') return {};
      context.QUERY = opts;
      if (options.isError) return {data: undefined, isError: true, dataUpdatedAt: options.dataUpdatedAt};
      return {data: opts.placeholderData, isError: false, isPlaceholderData: opts.placeholderData !== undefined};
    },
    useQueryClient: () => ({invalidateQueries: () => {}}), useMutation: () => ({}),
    // Keep tooltip labels separate from trigger text/native title. This is a
    // structural test seam, not a simulation of hover (see hover test).
    Tip: props => ({type: 'Tip', props}),
    // Radix Popover.Root renders no element, and the card is only built while
    // open (useState(false) here): a closed chip stays Tip > trigger > button.
    Popover: props => { const kids = [].concat(props.children).filter(Boolean); return kids.length === 1 ? kids[0] : {type: 'Popover', props}; },
    PopoverTrigger: props => props.children,
    PopoverContent: props => ({type: 'PopoverContent', props}),
    StatusDot: ({tone}) => jsx('span', {'data-tone': tone}),
    Input: 'input', Switch: 'input', SegmentedControl: 'span', icons: {},
    // Quota commands route to the focused profile's owner (#26); the pane reads
    // `host.state.focusedSessionOwner` before it can render, so the offline
    // harness has to provide the same read-only atom shape as the SDK.
    host: {
      state: {focusedSessionOwner: {get: () => options.owner || null, set: () => {}, subscribe: () => () => {}}},
      // Only reached by a legacy owner (no connectionId) running a queryFn.
      request: async (method, {argv}) => { cliCalls.push(argv); return {code: 0, output: options.cliOutput}; },
    },
    PANES_AREA: '', ROUTES_AREA: '', SIDEBAR_NAV_AREA: '', STATUSBAR_AREAS: {right: ''},
    fmtDayTime: new Intl.DateTimeFormat('en-US'), console,
    Date: Clock, Intl, setTimeout, clearTimeout,
  };
  const openedExternal = [];
  const cliCalls = [];
  const storage = new Map(Object.entries(options.storage || {}));
  const file = options.source || require('node:path').join(__dirname, '../desktop/plugin.js');
  const source = fs.readFileSync(file, 'utf8').replace(/^import[\s\S]*?from ["'][^"']+["'];/gm, '').replace('export default {', 'const plugin = {');
  vm.createContext(context);
  vm.runInContext(source + '\nplugin.register(TEST_CTX); paneDetailAtom.set(TEST_MODE);', Object.assign(context, {
    TEST_MODE: options.mode || 'dense',
    TEST_CTX: {storage: {get: key => storage.get(key), set: (key, value) => storage.set(key, value)}, os: {openExternal: async url => { openedExternal.push(url); return true; }}, i18n: {register: v => {translations = v.en;}}, register: () => () => {}},
  }));
  vm.runInContext('statusbarModeAtom.set(TEST_STATUS_MODE); disabledProvidersAtom.set(TEST_DISABLED);', Object.assign(context, { TEST_STATUS_MODE: options.statusMode || 'all', TEST_DISABLED: options.disabled || [] }));
  context.PROVIDER = options.provider;
  context.WIDGET_ID = options.id || 'deepseek';
  const expression = options.component === 'status' ? 'StatusBar()' : options.component === 'chip' ? 'ProviderChip({pid:WIDGET_ID,provider:PROVIDER})' : options.component === 'row' ? 'ProviderRow({id:WIDGET_ID,provider:PROVIDER})' : options.component === 'worst' ? 'QuotaChipWithBar()' : options.component === 'card' ? 'QuotaCard({close(){}})' : 'QuotaPane()';
  // `script` runs inside the plugin's own scope and resolves to plain JSON.
  if (options.script) return Promise.resolve(vm.runInContext(options.script, context))
    .then(result => ({result, cliCalls, storage: Object.fromEntries(storage)}));
  const tree = vm.runInContext(expression, context);
  if (options.clickLinks) {
    const visit = node => {
      if (Array.isArray(node)) return node.forEach(visit);
      if (!node || typeof node !== 'object') return;
      if (node.type === 'a' && typeof node.props.onClick === 'function') node.props.onClick({preventDefault() {}});
      visit(node.props?.children);
    };
    visit(tree);
  }
  tree.openedExternal = openedExternal;
  return tree;
}
module.exports = {renderWidget};
if (require.main === module) Promise.resolve(renderWidget(JSON.parse(fs.readFileSync(0, 'utf8'))))
  .then(out => process.stdout.write(JSON.stringify(out)));

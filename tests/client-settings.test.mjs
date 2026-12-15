// Tests for the hand-written settings page in client.js.
// The page is rendered with a tiny createElement/hook stub, so no UI dependency is needed.
import test from 'node:test';
import assert from 'node:assert/strict';
import { pathToFileURL, fileURLToPath } from 'node:url';

const CLIENT = fileURLToPath(new URL('../client.js', import.meta.url));

const doc = { documentElement: { lang: 'en' }, head: { appendChild() {} }, createElement: () => ({ setAttribute() {}, remove() {} }) };
let spec;
globalThis.document = doc;
globalThis.window = { __ModuleLoader__: { load: (s) => { spec = s; } } };
await import(pathToFileURL(CLIENT).href);

const element = (type, props, ...children) => ({
  type,
  props: props ?? {},
  children: children.flat(Infinity).filter((c) => c !== null && c !== undefined && c !== false),
});
const React = {
  createElement: element,
  Fragment: 'fragment',
  useState: (init) => [typeof init === 'function' ? init() : init, () => {}],
  useEffect: () => {},
  useRef: () => ({ current: false }),
  useCallback: (fn) => fn,
};
const loaded = spec.factory((name) => {
  assert.equal(name, 'react');
  return React;
});

let Page;
loaded.apply({
  effect: (fn) => { fn(); },
  slots: { inject: (_name, register) => register(), register: (_options, component) => { Page = component; return () => {}; } },
});

const find = (node, pred, out = []) => {
  if (node && typeof node === 'object') {
    if (pred(node)) out.push(node);
    for (const c of node.children ?? []) find(c, pred, out);
  }
  return out;
};
const textOf = (node) => (typeof node === 'string' ? node : (node.children ?? []).map(textOf).join(''));
const render = (lang) => {
  doc.documentElement.lang = lang;
  return Page({});
};

test('every size follows the conversation font size', () => {
  const { CSS, F } = loaded.__test;
  assert.doesNotMatch(CSS, /font-size:\s*[\d.]+px/);
  for (const value of Object.values(F)) assert.match(value, /--dsh-(content|code)-font-size/);
  assert.match(F.body, /--dsh-content-font-size,/);
  assert.match(F.small, /--dsh-content-font-size-secondary/);
  assert.match(F.code, /--dsh-code-font-size/);
});

test('draws the details as a collapsed tree under a one-line hint', () => {
  const { CSS, TREE_CLASS } = loaded.__test;
  assert.match(CSS, new RegExp('\\.' + TREE_CLASS + ' li::before'));
  const tree = render('en');
  const details = find(tree, (n) => n.type === 'details');
  assert.deepEqual(details.map((d) => d.props['data-setting-help']), ['home', 'model', 'backend']);
  for (const d of details) {
    assert.equal(d.props.open, undefined, 'collapsed by default');
    assert.equal(textOf(d.children[0]), 'Details and advice');
    const lists = find(d, (n) => n.type === 'ul' && n.props.className === TREE_CLASS);
    assert.ok(lists.length >= 1);
  }
  const hints = find(tree, (n) => n.props?.className === 'ul_hint');
  assert.equal(hints.length, 3);
  for (const h of hints) assert.ok(textOf(h).length > 0);
});

test('the help trees end with advice and stay two levels deep', () => {
  const { HELP } = loaded.__test;
  const last = { zh: '建议', en: 'Advice' };
  const depth = (nodes) => Math.max(...nodes.map((n) => (typeof n === 'string' ? 1 : 1 + depth(n[1]))));
  for (const [key, entry] of Object.entries(HELP)) {
    for (const lang of ['zh', 'en']) {
      const nodes = entry[lang];
      assert.equal(nodes.at(-1)[0], last[lang], key + ' ' + lang);
      assert.ok(depth(nodes) <= 3, key + ' ' + lang);
    }
    assert.equal(entry.zh.length, entry.en.length, key);
  }
});

test('visible text follows <html lang> without a reload', () => {
  const zh = textOf(render('zh-CN'));
  assert.ok(zh.includes('说明与建议'));
  assert.ok(zh.includes('运行目录'));
  const en = textOf(render('en-US'));
  assert.ok(en.includes('Details and advice'));
  assert.ok(en.includes('Runtime directory'));
  assert.ok(!en.includes('运行目录'));
  assert.equal(loaded.__test.activeLocale.call(null), 'en');
});

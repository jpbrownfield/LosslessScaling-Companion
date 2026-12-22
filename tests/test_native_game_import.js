const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const html = require('node:fs').readFileSync('companion/ui/dashboard.html', 'utf8');
const code = html.slice(html.indexOf('    async function chooseNativeGames('),
  html.indexOf("    document.getElementById('addProfileBtn').onclick"));

test('LS import previews, cancels, and sends only selected hashes', async () => {
  const nodes = {}, sent = [];
  const node = () => ({children: [], style: {}, append(...items) { this.children.push(...items); },
    appendChild(item) { this.append(item); }, remove() {}});
  const document = {getElementById(id) { return nodes[id] ||= node(); }, createElement: node};
  let close;
  const context = vm.createContext({document, WebSocket: {OPEN: 1},
    ws: {readyState: 1, send: s => sent.push(JSON.parse(s))},
    confirmDialog: () => new Promise(resolve => { close = resolve; })});
  vm.runInContext(code, context);
  nodes.importNativeGamesBtn.onclick();
  assert.deepEqual(sent.pop(), {type: 'PREVIEW_NATIVE_GAMES'});
  const preview = {profiles: [{title: '<game>', hash: 'first'}, {title: 'Two', hash: 'second'}]};
  const cancelled = context.chooseNativeGames(preview);
  close(false);
  await cancelled;
  assert.equal(sent.length, 0);
  const pending = context.chooseNativeGames(preview);
  const list = nodes.confirmModalMessage.children.at(-1);
  assert.equal(list.children[0].children[1].textContent, '<game>');
  for (const row of list.children) row.children[0].checked = false;
  list.onchange();
  assert.equal(nodes.confirmModalOkBtn.disabled, true);
  list.children[1].children[0].checked = true;
  list.onchange();
  assert.equal(nodes.confirmModalOkBtn.disabled, false);
  close(true);
  await pending;
  assert.deepEqual(sent, [{type: 'IMPORT_NATIVE_GAMES', hashes: ['second']}]);
});

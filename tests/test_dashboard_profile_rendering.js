const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const html = fs.readFileSync('companion/ui/dashboard.html', 'utf8');
const code = html.slice(html.indexOf('    function renderProfiles()'),
  html.indexOf('    function renderReshadeProfileChoices('));

test('unchanged config pushes preserve profile buttons and loaded icons', () => {
  let replacements = 0;
  const list = {dataset: {}, set innerHTML(value) { replacements++; this.markup = value; }};
  const nodes = {profileList: list, profileSearch: {value: ''}, profileCount: {textContent: ''}};
  const context = vm.createContext({
    document: {getElementById: id => nodes[id]},
    profiles: [{id: 'game', name: 'Game', target_process: 'game.exe', iconVersion: '1'}],
    dashboardSessionToken: 'session',
    profileTargets: p => p.target_process || '', profileHasTarget: () => true,
    profileAvatar: () => '<img>', escapeHtml: value => value,
  });
  vm.runInContext(code, context);
  context.renderProfiles();
  for (let i = 0; i < 10; i++) {
    context.profiles = JSON.parse(JSON.stringify(context.profiles));
    context.renderProfiles();
  }
  assert.equal(replacements, 1);
  context.profiles[0].name = 'Renamed';
  context.renderProfiles();
  assert.equal(replacements, 2);
  assert.match(list.markup, /Renamed/);
  context.profiles[0].iconVersion = '2';
  context.renderProfiles();
  assert.equal(replacements, 3);
  nodes.profileSearch.value = 'no match';
  context.renderProfiles();
  assert.match(list.markup, /No matching profiles/);
  context.dashboardSessionToken = 'new-session';
  context.renderProfiles();
  assert.equal(replacements, 5);
});

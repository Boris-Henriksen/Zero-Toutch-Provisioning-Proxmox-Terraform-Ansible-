import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';
import { JSDOM } from 'jsdom';
import { configurationMatches, initTerraform } from '../src/terraform.js';

const source = fs.readFileSync(new URL('../src/main.js', import.meta.url), 'utf8');
const markup = source.slice(source.indexOf('<h4>Services via Terraform'), source.indexOf('const localeComboboxes'));
const options = {
  api_ip: '10.70.0.11',
  network: { cidr: '10.70.0.0/23', gateway: '10.70.0.254', dns: ['10.70.0.53'],
    domain: 'example.test', start_ip: '10.70.0.100' },
  template: { node: 'north', storage: 'shared-custom' },
  nodes: [
    { name: 'north', storages: [{ name: 'shared-custom', shared: true }, { name: 'ssd-north' }], bridges: ['br-north'] },
    { name: 'south', storages: [{ name: 'ssd-south' }], bridges: ['br-south'] },
  ],
};

async function waitFor(condition) {
  for (let i = 0; i < 30; i++) {
    if (condition()) return;
    await new Promise(resolve => setImmediate(resolve));
  }
  assert.ok(condition(), 'UI did not reach expected state');
}

function harness(t, saved = {}, liveOptions = options) {
  const dom = new JSDOM(markup);
  const before = { document: globalThis.document, Option: globalThis.Option };
  globalThis.document = dom.window.document;
  globalThis.Option = dom.window.Option;
  t.after(() => {
    globalThis.document = before.document;
    globalThis.Option = before.Option;
    dom.window.close();
  });
  t.mock.method(globalThis, 'setInterval', () => 0);
  const requests = [];
  const savedStates = [];
  let state = {};
  let generateError = null;
  t.mock.method(globalThis, 'fetch', async (url, init) => {
    if (init) requests.push({ url, body: JSON.parse(init.body) });
    if (url.endsWith('/options')) return { ok: true, json: async () => liveOptions };
    if (url === '/api/generate') {
      if (generateError) return { ok: false, json: async () => ({ detail: generateError }) };
      const input = JSON.parse(init.body);
      input.vms.forEach(vm => { vm.ip ||= '10.70.0.100'; });
      state = { revision: 'revision-1', status: 'planning', input, vms: input.vms, changes: [],
        files: { 'main.tf': '# provider', 'vm-monitor.tf': '# selected VM' } };
    }
    return { ok: true, json: async () => state };
  });
  const ui = initTerraform({
    presets: [{ id: 'monitor', name: 'Monitor' }, { id: 'proxy', name: 'Proxy' }],
    getSavedState: () => saved,
    saveState() { savedStates.push(ui.collectState()); },
    isVisible: () => true,
  });
  return {
    ui, requests, savedStates, document: dom.window.document, window: dom.window,
    ready(changes) { state = { ...state, status: 'ready', changes }; },
    setState(next) { state = { ...state, ...next }; },
    rejectGenerate(error) { generateError = error; },
  };
}

test('duplicate Proxmox name shows a popup and blocks planning until renamed', async t => {
  const app = harness(t, { vms: { monitor: { active: true, name: 'Monitor', node: 'north' } } });
  const doc = app.document;
  const alert = t.mock.method(app.window, 'alert', () => {});
  await waitFor(() => !doc.getElementById('tf-config').disabled);
  app.rejectGenerate({ code: 'duplicate_vm_name', name: 'Monitor',
    message: "VM-navnet 'Monitor' er allerede i brug. Vælg et andet navn." });
  doc.getElementById('submit-btn').click();
  await waitFor(() => alert.mock.callCount() === 1);
  assert.match(alert.mock.calls[0].arguments[0], /allerede i brug/);
  assert.equal(doc.activeElement, doc.querySelector('.vm-name'));
  assert.equal(doc.getElementById('tf-preview').hidden, true);
  app.rejectGenerate(null);
  doc.querySelector('.vm-name').value = 'NewName';
  doc.getElementById('submit-btn').click();
  await waitFor(() => app.requests.filter(request => request.url === '/api/generate').length === 2);
  assert.equal(app.requests.filter(request => request.url === '/api/generate')[1].body.vms[0].name, 'NewName');
});

test('Terraform progress counts completed creations and errors appear in a red box', async t => {
  const app = harness(t);
  const doc = app.document;
  await waitFor(() => !doc.getElementById('tf-config').disabled);
  app.setState({ revision: 'r1', status: 'applying', message: 'Kører', changes: [],
    progress: { completed: 1, total: 3 } });
  await app.ui.refresh();
  assert.equal(doc.getElementById('tf-progress').hidden, false);
  assert.equal(doc.getElementById('tf-progress').nextElementSibling.id, 'tf-status');
  assert.equal(doc.getElementById('tf-progress-bar').value, 1);
  assert.equal(doc.getElementById('tf-progress-bar').max, 3);
  assert.equal(doc.getElementById('tf-progress-label').textContent, 'VM-oprettelser: 1 / 3');
  app.setState({ status: 'error', message: 'Terraform fejlede:\nFejlbesked' });
  await app.ui.refresh();
  assert.equal(doc.getElementById('tf-status').textContent, 'Terraform fejlede:\nFejlbesked');
  assert.equal(doc.getElementById('tf-status').classList.contains('tf-error'), true);
  assert.equal(doc.getElementById('tf-progress-bar').value, 1);
  app.setState({ status: 'done', message: 'Færdig', progress: { completed: 3, total: 3 } });
  await app.ui.refresh();
  assert.equal(doc.getElementById('tf-status').classList.contains('tf-error'), false);
  assert.equal(doc.getElementById('tf-progress-bar').value, 3);
  app.setState({ status: 'applying', progress: { completed: 0, total: 0 } });
  await app.ui.refresh();
  assert.equal(doc.getElementById('tf-progress').hidden, true);
});

test('nodes, storage, network and bridge come from live options', async t => {
  const app = harness(t);
  const doc = app.document;
  await waitFor(() => !doc.getElementById('tf-config').disabled);
  const node = doc.querySelector('.vm-node');
  assert.deepEqual(Array.from(node.options).map(o => o.value), ['', 'north', 'south']);
  assert.equal(node.value, '');
  assert.match(doc.getElementById('tf-network').textContent, /10.70.0.0\/23/);
  node.value = 'south';
  node.dispatchEvent(new app.window.Event('change', { bubbles: true }));
  assert.equal(doc.querySelector('.vm-storage').value, 'ssd-south');
  assert.equal(doc.querySelector('.vm-bridge').value, 'br-south');
  assert.equal(doc.querySelectorAll('#tf-services tr').length, 2);
});

test('parallel switch is saved, included in plans and invalidates prior approval', async t => {
  const app = harness(t, { vms: { monitor: { active: true, name: 'Monitor', node: 'north' } } });
  const doc = app.document;
  await waitFor(() => !doc.getElementById('tf-config').disabled);
  const toggle = doc.getElementById('tf-parallel');
  assert.equal(toggle.checked, false);
  assert.equal(toggle.getAttribute('role'), 'switch');
  assert.equal(toggle.getAttribute('aria-describedby'), 'tf-parallel-description');
  doc.getElementById('submit-btn').click();
  await waitFor(() => doc.getElementById('tf-files').children.length === 2);
  assert.equal(app.requests.find(request => request.url === '/api/generate').body.parallel, false);
  app.ready([{ name: 'Monitor', node: 'north', actions: ['create'] }]);
  await app.ui.refresh();
  assert.equal(doc.getElementById('tf-approve').disabled, false);
  toggle.click();
  assert.equal(toggle.checked, true);
  assert.equal(doc.getElementById('tf-approve').disabled, true);
  assert.equal(app.savedStates.at(-1).parallel, true);
  app.ui.restoreState(app.ui.collectState());
  assert.equal(toggle.checked, true);
  doc.getElementById('submit-btn').click();
  await waitFor(() => app.requests.filter(request => request.url === '/api/generate').length === 2);
  assert.equal(app.requests.filter(request => request.url === '/api/generate')[1].body.parallel, true);
});

test('existing plans without a parallel setting match serial mode only', () => {
  assert.equal(configurationMatches({ parallel: false }, {}), true);
  assert.equal(configurationMatches({ parallel: true }, {}), false);
});

test('portal SSH access is recommended for new setups, supplements personal keys and invalidates old approvals', async t => {
  const app = harness(t);
  const doc = app.document;
  await waitFor(() => !doc.getElementById('tf-config').disabled);
  const checkbox = doc.getElementById('tf-portal-ssh-key');
  assert.equal(checkbox.checked, true);
  doc.querySelector('.vm-toggle').checked = true;
  doc.querySelector('.vm-node').value = 'north';
  doc.querySelector('.vm-node').dispatchEvent(new app.window.Event('change', { bubbles: true }));
  doc.getElementById('ssh-keys').value = 'ssh-ed25519 personal-key';
  doc.getElementById('submit-btn').click();
  await waitFor(() => doc.getElementById('tf-files').children.length === 2);
  const generated = app.requests.find(request => request.url === '/api/generate').body;
  assert.equal(generated.portal_ssh_key, true);
  assert.deepEqual(generated.ssh_keys, ['ssh-ed25519 personal-key']);
  app.ready([{ name: 'Monitor', node: 'north', actions: ['create'] }]);
  await app.ui.refresh();
  assert.equal(doc.getElementById('tf-approve').disabled, false);
  checkbox.checked = false;
  checkbox.dispatchEvent(new app.window.Event('change', { bubbles: true }));
  assert.equal(doc.getElementById('tf-approve').disabled, true);
  assert.equal(app.savedStates.at(-1).portalSshKey, false);
  app.ui.restoreState(app.ui.collectState());
  assert.equal(checkbox.checked, false);
  assert.equal(doc.getElementById('ssh-keys').value, 'ssh-ed25519 personal-key');
});

test('saved setups do not silently enable portal SSH access and the key field grows and shrinks automatically', async t => {
  const keys = Array.from({ length: 6 }, (_, index) => `ssh-ed25519 personal-${index}`).join('\n');
  const app = harness(t, { sshKeys: keys });
  const doc = app.document;
  await waitFor(() => !doc.getElementById('tf-config').disabled);
  const field = doc.getElementById('ssh-keys');
  assert.equal(doc.getElementById('tf-portal-ssh-key').checked, false);
  assert.equal(field.rows, 6);
  assert.equal(field.style.resize, 'none');
  let scrollHeight = 160;
  Object.defineProperties(field, {
    scrollHeight: { get: () => scrollHeight },
    offsetHeight: { get: () => 134 },
    clientHeight: { get: () => 132 },
  });
  field.dispatchEvent(new app.window.Event('input', { bubbles: true }));
  assert.equal(field.style.height, '162px');
  field.value = 'ssh-ed25519 personal-key';
  scrollHeight = 72;
  field.dispatchEvent(new app.window.Event('input', { bubbles: true }));
  assert.equal(field.rows, 3);
  assert.equal(field.style.height, '74px');
  app.ui.restoreState({ portalSshKey: true, sshKeys: keys });
  assert.equal(doc.getElementById('tf-portal-ssh-key').checked, true);
  assert.equal(field.rows, 6);
});

test('distribution balances selected VMs across all discovered nodes and saves valid placements', async t => {
  const liveOptions = {
    ...options,
    nodes: [...options.nodes, { name: 'east', storages: [{ name: 'shared-custom', shared: true }],
      bridges: ['br-east', 'br-north'] }],
  };
  const vms = {
    monitor: { active: true, name: 'Monitor' },
    proxy: { active: false, name: 'Proxy', node: 'south', storage: 'ssd-south', bridge: 'br-south' },
    ...Object.fromEntries(Array.from({ length: 6 }, (_, index) =>
      [`svc-${index}`, { active: true, name: `extra-${index}`, ip: `10.70.0.${110 + index}` }])),
  };
  const app = harness(t, { sshKeys: 'ssh-ed25519 test-key', vms }, liveOptions);
  const doc = app.document;
  assert.equal(doc.getElementById('tf-distribute-controls').hidden, true);
  await waitFor(() => !doc.getElementById('tf-config').disabled);
  assert.equal(doc.getElementById('tf-distribute-controls').hidden, false);
  const inactive = app.ui.collectState().vms.proxy;
  doc.getElementById('tf-distribute').click();
  const saved = app.savedStates.at(-1);
  const selected = Object.values(saved.vms).filter(vm => vm.active);
  assert.deepEqual(selected.map(vm => vm.node), ['north', 'south', 'east', 'north', 'south', 'east', 'north']);
  assert.deepEqual(liveOptions.nodes.map(node => selected.filter(vm => vm.node === node.name).length), [3, 2, 2]);
  for (const vm of selected) {
    const node = liveOptions.nodes.find(node => node.name === vm.node);
    assert.ok(node.storages.some(storage => storage.name === vm.storage));
    assert.ok(node.bridges.includes(vm.bridge));
  }
  assert.equal(saved.vms['svc-1'].storage, 'shared-custom');
  assert.equal(saved.vms['svc-1'].bridge, 'br-east');
  assert.equal(saved.vms['svc-0'].ip, '10.70.0.110');
  assert.deepEqual(saved.vms.proxy, inactive);
  doc.getElementById('submit-btn').click();
  await waitFor(() => app.requests.some(request => request.url === '/api/generate'));
  const generated = app.requests.find(request => request.url === '/api/generate').body.vms;
  assert.deepEqual(generated.map(vm => [vm.node, vm.storage, vm.bridge]),
    selected.map(vm => [vm.node, vm.storage, vm.bridge]));
  await waitFor(() => doc.getElementById('tf-files').children.length === 2);
  assert.equal(doc.getElementById('tf-distribute').disabled, true);
});

test('distribution can be enabled before selecting a VM even with one node', async t => {
  const liveOptions = { ...options, nodes: options.nodes.slice(0, 1) };
  const app = harness(t, {}, liveOptions);
  const doc = app.document;
  await waitFor(() => !doc.getElementById('tf-config').disabled);
  assert.equal(doc.getElementById('tf-distribute-controls').hidden, false);
  assert.equal(doc.getElementById('tf-distribute').disabled, false);
  doc.getElementById('tf-distribute').click();
  const toggle = doc.querySelector('.vm-toggle');
  toggle.checked = true;
  toggle.dispatchEvent(new app.window.Event('change', { bubbles: true }));
  assert.equal(doc.querySelector('.vm-node').value, 'north');
});

test('automatic distribution updates selected VMs and disabling it requires manual node choices', async t => {
  const app = harness(t, { vms: {
    monitor: { active: true, name: 'Monitor' }, proxy: { active: false, name: 'Proxy' },
  } });
  const doc = app.document;
  await waitFor(() => !doc.getElementById('tf-config').disabled);
  const nodes = doc.querySelectorAll('.vm-node');
  const toggles = doc.querySelectorAll('.vm-toggle');
  const distribute = doc.getElementById('tf-distribute');
  assert.equal(nodes[0].value, '');
  assert.equal(doc.getElementById('submit-btn').disabled, true);
  assert.match(doc.getElementById('tf-node-reason').textContent, /Vælg en node/);
  distribute.click();
  assert.equal(nodes[0].value, 'north');
  assert.equal(nodes[0].disabled, true);
  assert.equal(doc.getElementById('submit-btn').disabled, false);
  toggles[1].click();
  assert.equal(nodes[1].value, 'south');
  assert.equal(app.savedStates.at(-1).distribute, true);
  doc.getElementById('tf-add-service').click();
  assert.equal(doc.querySelector('#tf-extra-vms .vm-node').value, 'north');
  toggles[0].click();
  assert.equal(nodes[1].value, 'north');
  assert.equal(doc.querySelector('#tf-extra-vms .vm-node').value, 'south');
  toggles[0].click();
  doc.querySelector('#tf-extra-vms .vm-remove').click();
  distribute.click();
  assert.deepEqual(Array.from(nodes, node => node.value), ['', '']);
  assert.equal(nodes[0].disabled, false);
  assert.equal(doc.getElementById('submit-btn').disabled, true);
  nodes[0].value = 'south';
  nodes[0].dispatchEvent(new app.window.Event('change', { bubbles: true }));
  assert.equal(doc.getElementById('submit-btn').disabled, true);
  nodes[1].value = 'north';
  nodes[1].dispatchEvent(new app.window.Event('change', { bubbles: true }));
  assert.equal(doc.getElementById('submit-btn').disabled, false);
});

test('saved automatic distribution restores and rebalances selected VMs', async t => {
  const app = harness(t, { distribute: true, vms: {
    monitor: { active: true, name: 'Monitor', node: 'south' },
    proxy: { active: true, name: 'Proxy', node: 'south' },
  } });
  const doc = app.document;
  await waitFor(() => !doc.getElementById('tf-config').disabled);
  assert.equal(doc.getElementById('tf-distribute').checked, true);
  assert.deepEqual(Array.from(doc.querySelectorAll('.vm-node'), node => node.value), ['north', 'south']);
  assert.equal(doc.getElementById('submit-btn').disabled, false);
});

test('turning off distribution preserves storage and bridge until a new node is selected', async t => {
  const liveOptions = { ...options, nodes: [
    { ...options.nodes[0], bridges: ['br-north', 'br-extra'] },
    { name: 'south', storages: [{ name: 'shared-custom', shared: true }, { name: 'ssd-south' }],
      bridges: ['br-extra', 'br-south'] },
  ] };
  const app = harness(t, { distribute: true, vms: {
    monitor: { active: true, name: 'Monitor', node: 'north', storage: 'shared-custom', bridge: 'br-extra' },
  } }, liveOptions);
  const doc = app.document;
  await waitFor(() => !doc.getElementById('tf-config').disabled);
  doc.getElementById('tf-distribute').click();
  let node = doc.querySelector('.vm-node');
  let storage = doc.querySelector('.vm-storage');
  let bridge = doc.querySelector('.vm-bridge');
  assert.equal(node.value, '');
  assert.equal(storage.value, 'shared-custom');
  assert.equal(bridge.value, 'br-extra');
  assert.equal(storage.disabled, true);
  assert.equal(bridge.disabled, true);
  assert.equal(doc.getElementById('submit-btn').disabled, true);
  const saved = app.savedStates.at(-1);
  assert.equal(saved.vms.monitor.storage, 'shared-custom');
  assert.equal(saved.vms.monitor.bridge, 'br-extra');
  app.ui.restoreState(saved);
  node = doc.querySelector('.vm-node');
  storage = doc.querySelector('.vm-storage');
  bridge = doc.querySelector('.vm-bridge');
  assert.equal(storage.value, 'shared-custom');
  assert.equal(bridge.value, 'br-extra');
  node.value = 'south';
  node.dispatchEvent(new app.window.Event('change', { bubbles: true }));
  assert.equal(storage.disabled, false);
  assert.equal(bridge.disabled, false);
  assert.equal(storage.value, 'shared-custom');
  assert.equal(bridge.value, 'br-extra');
  node.value = 'north';
  node.dispatchEvent(new app.window.Event('change', { bubbles: true }));
  storage.value = 'ssd-north';
  bridge.value = 'br-north';
  node.value = 'south';
  node.dispatchEvent(new app.window.Event('change', { bubbles: true }));
  assert.equal(storage.value, 'shared-custom');
  assert.equal(bridge.value, 'br-extra');
});

test('distribution invalidates an approved placement until a new plan is generated', async t => {
  const app = harness(t, { vms: {
    monitor: { active: true, name: 'Monitor', node: 'north' },
    proxy: { active: true, name: 'Proxy', node: 'north' },
  } });
  const doc = app.document;
  await waitFor(() => !doc.getElementById('tf-config').disabled);
  doc.getElementById('submit-btn').click();
  await waitFor(() => doc.getElementById('tf-files').children.length === 2);
  app.ready([{ name: 'Monitor', node: 'north', actions: ['create'] }]);
  await app.ui.refresh();
  assert.equal(doc.getElementById('tf-approve').disabled, false);
  doc.getElementById('tf-distribute').click();
  assert.equal(doc.getElementById('tf-approve').disabled, true);
  assert.equal(doc.getElementById('tf-dirty').hidden, false);
  assert.equal(app.requests.filter(request => request.url.endsWith('/apply')).length, 0);
});

test('distribution reports nodes without usable placement without partially changing rows', async t => {
  const liveOptions = { ...options, nodes: [options.nodes[0], { ...options.nodes[1], bridges: [] }] };
  const app = harness(t, { vms: {
    monitor: { active: true, name: 'Monitor' }, proxy: { active: true, name: 'Proxy' },
  } }, liveOptions);
  const doc = app.document;
  await waitFor(() => !doc.getElementById('tf-config').disabled);
  const before = app.ui.collectState();
  doc.getElementById('tf-distribute').click();
  assert.match(doc.getElementById('tf-distribute-error').textContent, /south.*mangler storage eller netværksbro/);
  assert.deepEqual(app.ui.collectState().vms, before.vms);
  assert.equal(doc.getElementById('submit-btn').disabled, true);
});

test('adding extra VMs works over HTTP without randomUUID and preserves the separate table on restore', async t => {
  const descriptor = Object.getOwnPropertyDescriptor(globalThis, 'crypto');
  const getRandomValues = globalThis.crypto.getRandomValues.bind(globalThis.crypto);
  Object.defineProperty(globalThis, 'crypto', { configurable: true, value: { getRandomValues } });
  t.after(() => Object.defineProperty(globalThis, 'crypto', descriptor));
  const app = harness(t);
  const doc = app.document;
  await waitFor(() => !doc.getElementById('tf-config').disabled);
  doc.getElementById('tf-add-service').click();
  doc.getElementById('tf-add-service').click();
  assert.equal(doc.querySelectorAll('#tf-services tr').length, 2);
  const extras = Array.from(doc.querySelectorAll('#tf-extra-vms tr'));
  assert.equal(extras.length, 2);
  assert.notEqual(extras[0].dataset.key, extras[1].dataset.key);
  assert.match(extras[0].dataset.key, /^svc-[a-f0-9]{32}$/);
  assert.deepEqual(extras.map(row => row.querySelector('.vm-name').value), ['ekstra-vm-1', 'ekstra-vm-2']);
  assert.equal(doc.activeElement, extras[1].querySelector('.vm-name'));
  const retainedKey = extras[1].dataset.key;
  extras[1].querySelector('.vm-ip').value = '10.70.0.111';
  extras[0].querySelector('.vm-remove').click();
  app.ui.restoreState(app.ui.collectState());
  const restored = doc.querySelector('#tf-extra-vms tr');
  assert.equal(restored.dataset.key, retainedKey);
  assert.equal(restored.querySelector('.vm-ip').value, '10.70.0.111');
  assert.equal(doc.querySelectorAll('#tf-services tr').length, 2);
});

test('previously saved custom rows move to the extra table and both tables contribute selected VMs', async t => {
  const app = harness(t, { sshKeys: 'ssh-ed25519 test-key', vms: {
    monitor: { active: true, name: 'Monitor', node: 'north' },
    'svc-previous': { active: true, name: 'Custom', node: 'south', storage: 'ssd-south',
      bridge: 'br-south', ip: '10.70.0.111' },
  } });
  const doc = app.document;
  await waitFor(() => !doc.getElementById('tf-config').disabled);
  assert.equal(doc.querySelector('#tf-extra-vms tr').dataset.key, 'svc-previous');
  assert.equal(doc.querySelector('#tf-extra-vms .vm-storage').value, 'ssd-south');
  doc.getElementById('submit-btn').click();
  await waitFor(() => doc.getElementById('tf-files').children.length === 2);
  const generated = app.requests.find(r => r.url === '/api/generate').body.vms;
  assert.deepEqual(generated.map(vm => vm.key), ['monitor', 'svc-previous']);
  assert.equal(generated[1].ip, '10.70.0.111');
  assert.equal(generated[1].storage, 'ssd-south');
});

test('only checked services are generated; edits invalidate approval and deletion requires confirmation', async t => {
  const app = harness(t, { sshKeys: 'ssh-ed25519 test-key', username: 'ubuntu',
    vms: { monitor: { active: true, name: 'Monitor', node: 'north' }, proxy: { active: false, name: 'Proxy' } } });
  const doc = app.document;
  await waitFor(() => !doc.getElementById('tf-config').disabled);
  doc.getElementById('submit-btn').click();
  await waitFor(() => doc.getElementById('tf-files').children.length === 2);
  const generated = app.requests.find(r => r.url === '/api/generate');
  assert.deepEqual(generated.body.vms.map(vm => vm.key), ['monitor']);
  assert.equal(doc.querySelector('.vm-ip').value, '10.70.0.100');
  assert.equal(doc.getElementById('tf-approve').disabled, true);

  app.ready([{ name: 'Monitor', node: 'north', actions: ['create'] }]);
  await app.ui.refresh();
  assert.equal(doc.getElementById('tf-approve').disabled, false);
  const name = doc.querySelector('.vm-name');
  name.value = 'Renamed';
  name.dispatchEvent(new app.window.Event('input', { bubbles: true }));
  assert.equal(doc.getElementById('tf-approve').disabled, true);
  assert.equal(doc.getElementById('tf-dirty').hidden, false);
  name.value = 'Monitor';
  name.dispatchEvent(new app.window.Event('input', { bubbles: true }));

  app.ready([{ name: 'old-service', node: 'south', actions: ['delete'] }]);
  await app.ui.refresh();
  assert.equal(doc.getElementById('tf-delete-warning').hidden, false);
  assert.equal(doc.getElementById('tf-approve').disabled, true);
  const confirmation = doc.getElementById('tf-confirm-delete');
  confirmation.checked = true;
  confirmation.dispatchEvent(new app.window.Event('change'));
  assert.equal(doc.getElementById('tf-approve').disabled, false);
  doc.getElementById('tf-approve').click();
  await waitFor(() => app.requests.some(r => r.url.endsWith('/apply')));
  assert.deepEqual(app.requests.find(r => r.url.endsWith('/apply')).body,
    { revision: 'revision-1', confirm_deletions: true });
  await waitFor(() => !doc.getElementById('tf-config').disabled);
});

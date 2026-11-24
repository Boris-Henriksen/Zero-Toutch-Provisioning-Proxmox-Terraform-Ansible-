import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
import test from 'node:test';

const source = fs.readFileSync(new URL('../src/main.js', import.meta.url), 'utf8');
const templateCode = source.slice(source.indexOf('const TEMPLATE_STEPS ='));

function deferred() {
  let resolve;
  const promise = new Promise(r => { resolve = r; });
  return { promise, resolve };
}

function harness(fetch, activeStep = 2) {
  const elements = new Map();
  function element(id) {
    if (!elements.has(id)) {
      elements.set(id, {
        style: {}, value: '', options: [], handlers: {}, disabled: false,
        addEventListener(type, handler) { this.handlers[type] = handler; },
        replaceChildren(...options) {
          this.options = options;
          this.value = options[0]?.value || '';
        },
      });
    }
    return elements.get(id);
  }
  const button = source.match(/<button id="btn-build-template"[^>]*>/)[0];
  assert.match(button, /\bdisabled\b/);
  element('btn-build-template').disabled = true;
  element('tpl-location').disabled = true;
  const context = vm.createContext({
    activeStep, STRIPES: '', fetch,
    Option: class {
      constructor(text, value) { this.text = text; this.value = value; }
    },
    document: { getElementById: element },
    setInterval() {}, setTimeout() {},
    alert(message) { throw new Error(message); },
  });
  vm.runInContext(templateCode, context);
  return { element, refresh: () => vm.runInContext('refreshTemplate()', context) };
}

function status(template = {}) {
  return {
    ready: true,
    plan: { name: 'ubuntu-test', vmid: 9000, node: 'hv-a', storage: 'custom-ceph', bridge: 'vmbr0' },
    template,
  };
}

const response = body => ({ ok: true, json: async () => body });
const locations = {
  locations: [{ node: 'hv-b', storage: 'fast-local', shared: false }],
};

test('status is fetched immediately on Step 1; completed location stays visible and locked', async () => {
  const pending = deferred();
  let requests = 0;
  const ui = harness(async () => { requests++; return pending.promise; }, 1);
  assert.equal(requests, 1);
  assert.equal(ui.element('btn-build-template').disabled, true);
  await ui.element('btn-build-template').handlers.click();
  assert.equal(requests, 1);

  pending.resolve(response(status({
    status: 'done', name: 'ubuntu-test', vmid: 9000, node: 'hv-a', storage: 'custom-ceph',
  })));
  await ui.refresh();
  assert.equal(ui.element('tpl-location').options[0].text, 'hv-a / custom-ceph');
  assert.equal(ui.element('tpl-location').disabled, true);
  assert.equal(ui.element('btn-build-template').disabled, true);
});

test('failed status requests leave build locked and show an error', async () => {
  const ui = harness(async () => { throw new Error('Connection lost'); });
  await ui.refresh();
  assert.equal(ui.element('btn-build-template').disabled, true);
  assert.equal(ui.element('tpl-location').disabled, true);
  assert.match(ui.element('tpl-reason').textContent, /Connection lost/);
});

test('build locks immediately, prevents duplicate clicks and stays locked during polling', async () => {
  const pending = deferred();
  const posted = [];
  let template = {};
  const ui = harness(async (url, init) => {
    if (url.endsWith('/build')) {
      posted.push(JSON.parse(init.body));
      return pending.promise;
    }
    return response(url.endsWith('/locations') ? locations : status(template));
  });
  await ui.refresh();
  assert.equal(ui.element('btn-build-template').disabled, false);
  const build = ui.element('btn-build-template').handlers.click();
  assert.equal(ui.element('btn-build-template').disabled, true);
  await ui.element('btn-build-template').handlers.click();
  await ui.refresh();
  assert.equal(ui.element('btn-build-template').disabled, true);
  assert.deepEqual(posted, [{ node: 'hv-b', storage: 'fast-local' }]);

  template = { status: 'running', node: 'hv-b', storage: 'fast-local' };
  pending.resolve(response({ status: 'started' }));
  await build;
  await ui.refresh();
  assert.equal(ui.element('btn-build-template').disabled, true);
});

test('location selection offers node-local storage and configured shared pool', async () => {
  const targets = { locations: [
    { node: 'hv-a', storage: 'local-lvm', shared: false },
    { node: 'hv-a', storage: 'custom-ceph', shared: true },
    { node: 'hv-b', storage: 'local-lvm', shared: false },
  ] };
  const ui = harness(async url => response(url.endsWith('/locations') ? targets : status()));
  await ui.refresh();
  const select = ui.element('tpl-location');
  assert.deepEqual(select.options.map(option => option.text), [
    'hv-a / local-lvm (lokal)', 'hv-a / custom-ceph (delt)', 'hv-b / local-lvm (lokal)',
  ]);
  assert.deepEqual(JSON.parse(select.value), { node: 'hv-a', storage: 'custom-ceph' });
  select.value = select.options[2].value;
  await ui.refresh();
  assert.deepEqual(JSON.parse(select.value), { node: 'hv-b', storage: 'local-lvm' });
});

test('an older location response cannot unlock a completed template', async () => {
  const pending = deferred();
  let template = {};
  const ui = harness(async url => url.endsWith('/locations')
    ? pending.promise : response(status(template)));
  const oldRefresh = ui.refresh();
  await new Promise(resolve => setImmediate(resolve));
  template = { status: 'done', name: 'ubuntu-test', vmid: 9000, node: 'hv-a', storage: 'custom-ceph' };
  await ui.refresh();
  pending.resolve(response(locations));
  await oldRefresh;
  assert.equal(ui.element('tpl-location').options[0].text, 'hv-a / custom-ceph');
  assert.equal(ui.element('tpl-location').disabled, true);
  assert.equal(ui.element('btn-build-template').disabled, true);
});

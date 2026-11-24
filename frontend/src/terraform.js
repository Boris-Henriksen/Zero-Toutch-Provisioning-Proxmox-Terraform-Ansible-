function canonical(value) {
  if (Array.isArray(value)) return value.map(canonical);
  if (value && typeof value === 'object') {
    return Object.fromEntries(Object.keys(value).sort().map(key => [key, canonical(value[key])]));
  }
  return value;
}

export function configurationMatches(payload, input) {
  return JSON.stringify(canonical({ portal_ssh_key: false, parallel: false, ...payload }))
    === JSON.stringify(canonical({ portal_ssh_key: false, parallel: false, ...input }));
}

export function initTerraform({ presets, getSavedState, saveState, isVisible }) {
  const byId = id => document.getElementById(id);
  const body = byId('tf-services');
  const extraBody = byId('tf-extra-vms');
  const presetKeys = new Set(presets.map(vm => vm.id));
  const rows = () => [...body.rows, ...extraBody.rows];
  let options = null;
  let state = {};
  let requesting = false;
  let refreshing = false;
  let optionsLoading = false;
  let distributionError = '';
  let previewRevision = '';
  let hasSavedForm = !!getSavedState();

  function collectVMs() {
    return Object.fromEntries(rows().map(row => [row.dataset.key, {
      active: row.querySelector('.vm-toggle').checked,
      name: row.querySelector('.vm-name').value.trim(),
      node: options ? row.querySelector('.vm-node').value : row._savedPlacement?.node || '',
      storage: options ? row.querySelector('.vm-storage').value : row._savedPlacement?.storage || '',
      bridge: options ? row.querySelector('.vm-bridge').value : row._savedPlacement?.bridge || '',
      ip: row.querySelector('.vm-ip').value.trim(),
      cores: row.querySelector('.vm-cores').value,
      ram: row.querySelector('.vm-ram').value,
      disk: row.querySelector('.vm-disk').value,
    }]));
  }

  function collectState() {
    return { startIp: byId('start-ip').value, username: byId('vm-username').value,
      sshKeys: byId('ssh-keys').value, portalSshKey: byId('tf-portal-ssh-key').checked,
      parallel: byId('tf-parallel').checked, distribute: byId('tf-distribute').checked, vms: collectVMs() };
  }

  function payload() {
    return {
      start_ip: byId('start-ip').value.trim(),
      username: byId('vm-username').value.trim(),
      ssh_keys: byId('ssh-keys').value.split('\n').map(s => s.trim()).filter(Boolean),
      portal_ssh_key: byId('tf-portal-ssh-key').checked,
      parallel: byId('tf-parallel').checked,
      vms: Object.entries(collectVMs()).filter(([, vm]) => vm.active).map(([key, vm]) => ({
        key, name: vm.name, node: vm.node, storage: vm.storage, bridge: vm.bridge, ip: vm.ip,
        cores: Number(vm.cores), memory: Number(vm.ram), disk: Number(vm.disk),
      })),
    };
  }

  function fillSelect(select, values, preferred) {
    const previous = select.value || preferred;
    select.replaceChildren(...values.map(value => new Option(value.label || value.name, value.name)));
    if (values.some(value => value.name === previous)) select.value = previous;
  }

  function fillPlacement(row, preferred = {}) {
    if (!options) return;
    const nodeSelect = row.querySelector('.vm-node');
    const previousNode = nodeSelect.options.length ? nodeSelect.value : preferred.node;
    nodeSelect.replaceChildren(new Option('Vælg node', ''),
      ...options.nodes.map(node => new Option(node.name, node.name)));
    if (options.nodes.some(node => node.name === previousNode)) nodeSelect.value = previousNode;
    const node = options.nodes.find(n => n.name === nodeSelect.value);
    const storage = row.querySelector('.vm-storage');
    const bridge = row.querySelector('.vm-bridge');
    storage.disabled = !node;
    bridge.disabled = !node;
    if (!node) {
      for (const [select, saved] of [[storage, preferred.storage], [bridge, preferred.bridge]]) {
        const value = select.value || saved;
        select.replaceChildren(...(value ? [new Option(value, value)] : []));
      }
      return;
    }
    fillSelect(storage, node.storages.map(s => ({
      ...s, label: `${s.name}${s.shared ? ' (delt)' : ' (lokal)'}`,
    })), preferred.storage || options.template.storage);
    fillSelect(bridge, node.bridges.map(name => ({ name })), preferred.bridge);
  }

  function addRow(key, vm) {
    const extra = !presetKeys.has(key);
    const row = document.createElement('tr');
    row.dataset.key = key;
    row.innerHTML = `
      <td><input type="checkbox" class="vm-toggle" aria-label="Aktiv service"></td>
      <td><input class="vm-name" style="width: 110px;" aria-label="VM-navn"></td>
      <td><select class="vm-node" aria-label="Node"></select></td>
      <td><select class="vm-storage" aria-label="Storage"></select></td>
      <td><select class="vm-bridge" aria-label="Netværksbro"></select></td>
      <td><input class="vm-ip" placeholder="Automatisk" style="width: 105px;" aria-label="IP-adresse"></td>
      <td><input type="number" min="1" max="128" class="vm-cores" style="width: 45px;" aria-label="CPU-kerner"></td>
      <td><input type="number" min="256" class="vm-ram" style="width: 65px;" aria-label="RAM i MB"></td>
      <td><input type="number" min="1" class="vm-disk" style="width: 50px;" aria-label="Disk i GB"></td>
      ${extra ? '<td><button type="button" class="vm-remove">Fjern</button></td>' : ''}`;
    row.querySelector('.vm-toggle').checked = !!vm.active;
    for (const [selector, value] of Object.entries({
      '.vm-name': vm.name || key, '.vm-ip': vm.ip || '', '.vm-cores': vm.cores || 2,
      '.vm-ram': vm.ram || vm.memory || 2048, '.vm-disk': vm.disk || 20,
    })) row.querySelector(selector).value = value;
    (extra ? extraBody : body).appendChild(row);
    row._savedPlacement = vm;
    fillPlacement(row, vm);
    row.querySelector('.vm-node').addEventListener('change', () => fillPlacement(row));
    if (extra) {
      row.querySelector('.vm-remove').addEventListener('click', () => {
        row.remove();
        changed();
      });
    }
    return row;
  }

  function resizeSshKeys() {
    const field = byId('ssh-keys');
    field.rows = Math.max(3, field.value.split('\n').length);
    field.style.height = 'auto';
    if (field.scrollHeight) field.style.height = `${field.scrollHeight + field.offsetHeight - field.clientHeight}px`;
  }

  function restoreState(saved) {
    if (!saved) return;
    if (saved.startIp && String(saved.startIp).includes('.')) byId('start-ip').value = saved.startIp;
    byId('vm-username').value = saved.username || 'ubuntu';
    byId('ssh-keys').value = saved.sshKeys || '';
    byId('tf-portal-ssh-key').checked = saved.portalSshKey ?? Object.keys(saved).length === 0;
    byId('tf-parallel').checked = saved.parallel ?? false;
    byId('tf-distribute').checked = saved.distribute ?? false;
    resizeSshKeys();
    body.replaceChildren();
    extraBody.replaceChildren();
    const vms = { ...Object.fromEntries(presets.map(vm => [vm.id, { name: vm.name }])), ...saved.vms };
    for (const [key, vm] of Object.entries(vms)) addRow(key, vm);
    distribute();
    updateButtons();
  }

  function updateButtons() {
    resizeSshKeys();
    const busy = requesting || ['planning', 'applying'].includes(state.status);
    const matches = state.input && configurationMatches(payload(), state.input);
    const deletes = (state.changes || []).some(change => change.actions.includes('delete'));
    const missingNode = rows().some(row => row.querySelector('.vm-toggle').checked && !row.querySelector('.vm-node').value);
    byId('tf-config').disabled = busy || !options;
    byId('tf-distribute-controls').hidden = !options?.nodes.length;
    byId('tf-distribute').disabled = busy || !options?.nodes.length;
    for (const row of rows()) {
      row.querySelector('.vm-node').disabled = byId('tf-distribute').checked && row.querySelector('.vm-toggle').checked;
    }
    byId('submit-btn').disabled = busy || !options || missingNode || !!distributionError;
    byId('tf-node-reason').textContent = missingNode ? 'Vælg en node for hver markeret VM før generering af planen.' : '';
    byId('tf-approve').disabled = busy || state.status !== 'ready' || !matches
      || missingNode || !!distributionError || !(state.changes || []).length
      || (deletes && !byId('tf-confirm-delete').checked);
    byId('tf-delete-warning').hidden = !deletes;
    byId('tf-dirty').hidden = !state.revision || !!matches || busy;
    byId('tf-approve').textContent = deletes ? 'Godkend og anvend ændringer / sletninger' : 'Godkend og opret / opdater VM’er';
  }

  function changed() {
    hasSavedForm = true;
    distribute();
    updateButtons();
    saveState();
  }

  function showStatus(message, error = false) {
    const status = byId('tf-status');
    status.textContent = message;
    status.classList.toggle('tf-error', error);
  }

  function renderState(next) {
    state = next;
    byId('tf-preview').hidden = !state.revision;
    showStatus(state.message || '', state.status === 'error');
    const progress = state.progress;
    byId('tf-progress').hidden = !progress || !progress.total;
    if (progress?.total) {
      byId('tf-progress-bar').max = progress.total;
      byId('tf-progress-bar').value = progress.completed;
      byId('tf-progress-label').textContent = `VM-oprettelser: ${progress.completed} / ${progress.total}`;
    }
    byId('tf-log').textContent = (state.log || []).join('\n');
    if (state.revision && state.revision !== previewRevision) {
      previewRevision = state.revision;
      byId('tf-confirm-delete').checked = false;
      const container = byId('tf-files');
      container.replaceChildren();
      for (const [name, content] of Object.entries(state.files || {})) {
        const details = document.createElement('details');
        details.open = true;
        const summary = document.createElement('summary');
        summary.textContent = name;
        const pre = document.createElement('pre');
        pre.style.cssText = 'white-space: pre-wrap; overflow-wrap: anywhere; max-height: 350px; overflow: auto; font-size: 12px;';
        pre.textContent = content;
        details.append(summary, pre);
        container.appendChild(details);
      }
    }
    const changes = byId('tf-changes');
    changes.replaceChildren();
    const labels = { create: 'Opret', update: 'Opdater', delete: 'SLET', read: 'Læs' };
    for (const change of state.changes || []) {
      const item = document.createElement('li');
      item.textContent = `${change.actions.map(a => labels[a] || a).join(' + ')}: ${change.name} (${change.node})`;
      if (change.actions.includes('delete')) item.style.color = '#b02a37';
      changes.appendChild(item);
    }
    if (state.status === 'ready' && !state.changes.length) changes.textContent = 'Ingen ændringer.';
    byId('tf-results').textContent = state.outputs
      ? Object.values(state.outputs).map(vm => `${vm.name}: VM ${vm.id} på ${vm.node}, IP ${vm.ip}`).join('\n') : '';
    updateButtons();
  }

  async function jsonRequest(url, init) {
    const response = await fetch(url, init);
    const result = await response.json();
    if (!response.ok) {
      const detail = result.detail;
      const error = new Error(typeof detail === 'string' ? detail : detail?.message || JSON.stringify(detail));
      error.code = detail?.code;
      error.nameTaken = detail?.name;
      throw error;
    }
    return result;
  }

  async function refreshOptions() {
    if (optionsLoading) return;
    optionsLoading = true;
    try {
      options = await jsonRequest('/api/terraform/options');
      byId('tf-network').textContent = `API: ${options.api_ip} · Netværk: ${options.network.cidr} · Gateway: ${options.network.gateway} · DNS: ${options.network.dns.join(', ')} · Domæne: ${options.network.domain}`;
      if (!byId('start-ip').value) byId('start-ip').value = options.network.start_ip;
      for (const row of rows()) fillPlacement(row, row._savedPlacement);
      distribute();
      byId('tf-options-error').textContent = '';
      updateButtons();
    } catch (error) {
      options = null;
      byId('tf-options-error').textContent = error.message;
      updateButtons();
    } finally {
      optionsLoading = false;
    }
  }

  async function refresh() {
    if (refreshing) return;
    refreshing = true;
    try {
      const next = await jsonRequest('/api/terraform/status');
      if (!hasSavedForm && next.input) {
        restoreState({ startIp: next.input.start_ip, username: next.input.username,
          sshKeys: next.input.ssh_keys.join('\n'), portalSshKey: next.input.portal_ssh_key ?? false,
          parallel: next.input.parallel ?? false,
          vms: Object.fromEntries(next.input.vms.map(vm => [vm.key, { ...vm, active: true }])) });
        hasSavedForm = true;
        saveState();
      }
      renderState(next);
      if (!options && isVisible()) await refreshOptions();
    } catch (error) {
      showStatus(`Kunne ikke hente Terraform-status: ${error.message}`, true);
      byId('tf-approve').disabled = true;
    } finally {
      refreshing = false;
    }
  }

  function distribute() {
    distributionError = '';
    byId('tf-distribute-error').textContent = '';
    if (!byId('tf-distribute').checked || !options?.nodes.length
        || !rows().some(row => row.querySelector('.vm-toggle').checked)) return;
    const unavailable = options.nodes.find(node => !node.storages.length || !node.bridges.length);
    if (unavailable) {
      distributionError = `Kan ikke fordele VM'er: ${unavailable.name} mangler storage eller netværksbro. Opdatér node-/storagevalg efter rettelse.`;
      byId('tf-distribute-error').textContent = distributionError;
      return;
    }
    rows().filter(row => row.querySelector('.vm-toggle').checked).forEach((row, index) => {
      row.querySelector('.vm-node').value = options.nodes[index % options.nodes.length].name;
      fillPlacement(row);
    });
  }
  byId('tf-distribute').addEventListener('change', () => {
    if (!byId('tf-distribute').checked) {
      for (const row of rows().filter(row => row.querySelector('.vm-toggle').checked)) {
        row.querySelector('.vm-node').value = '';
        fillPlacement(row);
      }
    }
  });
  byId('tf-add-service').addEventListener('click', () => {
    const bytes = crypto.getRandomValues(new Uint8Array(16));
    const id = Array.from(bytes, byte => byte.toString(16).padStart(2, '0')).join('');
    let number = 1;
    const names = new Set(rows().map(row => row.querySelector('.vm-name').value));
    while (names.has(`ekstra-vm-${number}`)) number++;
    const row = addRow(`svc-${id}`, { name: `ekstra-vm-${number}`, active: true });
    changed();
    row.querySelector('.vm-name').focus();
  });
  byId('tf-refresh-options').addEventListener('click', refreshOptions);
  byId('ssh-keys').ownerDocument.defaultView.addEventListener('resize', resizeSshKeys);
  byId('tf-config').addEventListener('input', changed);
  byId('tf-config').addEventListener('change', changed);
  byId('tf-confirm-delete').addEventListener('change', updateButtons);
  byId('submit-btn').addEventListener('click', async () => {
    if (requesting || byId('submit-btn').disabled) return;
    requesting = true;
    updateButtons();
    let duplicateName = '';
    try {
      const next = await jsonRequest('/api/generate', {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload()),
      });
      for (const vm of next.vms || []) {
        const row = rows().find(r => r.dataset.key === vm.key);
        if (row) row.querySelector('.vm-ip').value = vm.ip;
      }
      hasSavedForm = true;
      saveState();
      renderState(next);
    } catch (error) {
      if (error.code === 'duplicate_vm_name') {
        byId('tf-config').ownerDocument.defaultView.alert(error.message);
        duplicateName = String(error.nameTaken || '').toLowerCase();
      }
      showStatus(`Generering fejlede: ${error.message}`, true);
    } finally {
      requesting = false;
      updateButtons();
      if (duplicateName) {
        rows().find(row => row.querySelector('.vm-toggle').checked
          && row.querySelector('.vm-name').value.trim().toLowerCase() === duplicateName)
          ?.querySelector('.vm-name').focus();
      }
    }
  });
  byId('tf-approve').addEventListener('click', async () => {
    if (requesting || byId('tf-approve').disabled) return;
    requesting = true;
    updateButtons();
    try {
      await jsonRequest('/api/terraform/apply', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ revision: state.revision, confirm_deletions: byId('tf-confirm-delete').checked }),
      });
      await refresh();
    } catch (error) {
      if (error.code === 'duplicate_vm_name') {
        byId('tf-config').ownerDocument.defaultView.alert(error.message);
      }
      showStatus(error.message, true);
    } finally {
      requesting = false;
      updateButtons();
    }
  });
  restoreState(getSavedState() || {});
  setInterval(() => { if (isVisible()) refresh(); }, 2000);
  refresh();
  return { collectState, restoreState, refresh };
}

import { connect, APP_ID } from './bridge.js';
import { $, h, s, clip, duration } from './dom.js';
import { renderGraph, tidyPositions, TYPE_LABEL, NODE_W } from './graph.js';
import { renderInspector, CONFIG_FIELDS } from './inspector.js';
import { demoInvoke } from './demo.js';

const standalone = window.parent === window;
const state = {
  flows: [], flow: null, selected: '', connectFrom: '', connecting: false, zoom: 1,
  draft: null, trace: null, reveal: 0, failStep: '', choices: {}, tab: 'trace',
  sessionRevision: 0, activity: [], lastInvoke: 0, lastPoll: 0, busy: 0,
};

let pendingSync = false;
let syncInFlight = false;
let pointerDown = false;
let mutating = 0;
let syncSeq = 0;

function isTextEditing() {
  const el = document.activeElement;
  if (!el) return false;
  if (el.isContentEditable) return true;
  if (el.tagName === 'TEXTAREA') return !el.readOnly && !el.disabled;
  if (el.tagName === 'INPUT') {
    const type = (el.getAttribute('type') || 'text').toLowerCase();
    if (['checkbox', 'radio', 'range', 'button', 'submit', 'reset', 'color', 'file', 'image'].includes(type)) {
      return false;
    }
    return !el.readOnly && !el.disabled;
  }
  return false;
}

function isSyncBlocked() {
  return (
    standalone ||
    mutating > 0 ||
    document.hidden ||
    pointerDown ||
    Boolean($('dialog')?.open) ||
    (document.hasFocus() && isTextEditing())
  );
}

function scheduleSync() {
  if (standalone) return;
  pendingSync = true;
  flushSync();
}

const bridge = standalone ? null : connect(APP_ID, {
  onInit: () => hideBanner(),
  onState: () => {
    scheduleSync();
  },
});

async function call(tool, args = {}) {
  state.busy += 1;
  document.body.dataset.busy = 'true';
  try {
    return await (standalone ? demoInvoke(tool, args) : bridge.invoke(tool, args));
  } finally {
    state.busy -= 1;
    state.lastInvoke = Date.now();
    if (!state.busy) {
      delete document.body.dataset.busy;
      if (pendingSync && !syncInFlight && !isSyncBlocked()) {
        queueMicrotask(flushSync);
      }
    }
  }
}

// ---------- feedback ----------
function showBanner(text, { error = false, action, label } = {}) {
  $('banner-text').textContent = text;
  $('banner').className = error ? 'banner error' : 'banner';
  const button = $('banner-action');
  button.hidden = !action;
  button.textContent = label || '';
  button.onclick = action || null;
  $('banner').hidden = false;
}
const hideBanner = () => { $('banner').hidden = true; };

let toastTimer = 0;
function toast(text) {
  $('toast').textContent = text;
  $('toast').hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { $('toast').hidden = true; }, 4000);
}

async function fail(error) {
  const conflict = error?.isRevisionConflict || error?.code === 'apps.revision_conflict';
  if (conflict) {
    await loadFlow(state.flow?.flow_id);
    await loadList();
    showBanner('This flow changed elsewhere. The latest version is loaded and your unsaved fields are kept; save again to apply them.', { error: true });
    return;
  }
  showBanner(error?.message || 'Something went wrong.', { error: true, action: () => { hideBanner(); refresh(); }, label: 'Reload' });
}

/** Run a flow mutation guarded by the live revision when the mutation executes. */
let chain = Promise.resolve();
function mutate(tool, args) {
  const flow_id = state.flow?.flow_id;
  if (!flow_id) return Promise.resolve(null);
  const run = async () => {
    if (state.flow?.flow_id !== flow_id) return null;
    const expected_revision = state.flow.revision;
    mutating += 1;
    try {
      const result = await call(tool, { flow_id, expected_revision, actor: 'human', ...args });
      if (state.flow?.flow_id !== flow_id) return null;
      state.trace = null;
      hideBanner();
      await loadFlow(result.flow_id);
      await loadList();
      return state.flow?.flow_id === flow_id ? result : null;
    } catch (error) {
      await fail(error);
      return null;
    } finally {
      mutating = Math.max(0, mutating - 1);
      if (!mutating && pendingSync) scheduleSync();
    }
  };
  chain = chain.then(run, run);
  return chain;
}

// ---------- loading ----------
async function loadList() {
  const flows = [];
  do {
    const page = await call('flow_list', { limit: 100, offset: flows.length });
    flows.push(...page.flows);
    if (!page.flows.length || flows.length >= page.total) break;
  } while (flows.length < 100);
  state.flows = flows;
  renderList();
}

let loadSequence = 0;
async function loadFlow(flowId, { fromSync = false } = {}) {
  const sequence = ++loadSequence;
  if (!flowId) {
    state.flow = null;
    render();
    return true;
  }
  const first = await call('flow_get', { flow_id: flowId, run_limit: 5 });
  // Large flows are paged; collect the rest before drawing.
  for (let page = 0; page < 40 && (first.steps.length < first.step_total || first.edges.length < first.edge_total); page += 1) {
    const more = await call('flow_get', { flow_id: flowId, step_offset: first.steps.length, edge_offset: first.edges.length, run_limit: 0 });
    if (sequence !== loadSequence) return false;
    if (more.revision !== first.revision || (!more.steps.length && !more.edges.length)) {
      throw new Error('Flow changed while loading pages. Reload to see the latest version.');
    }
    first.steps.push(...more.steps);
    first.edges.push(...more.edges);
  }
  if (sequence !== loadSequence) return false;
  if (fromSync && isSyncBlocked()) {
    pendingSync = true;
    return false;
  }
  const opened = state.flow?.flow_id !== flowId;
  if (opened) {
    state.trace = null;
    state.draft = null;
    if (state.flow) state.selected = '';
    state.connecting = false;
    state.connectFrom = '';
    $('btn-connect').setAttribute('aria-pressed', 'false');
    $('connect-hint').hidden = true;
    state.choices = {};
    state.failStep = '';
  } else if (state.flow.revision !== first.revision) {
    state.trace = null;
  }
  state.flow = first;
  if (!first.steps.some((p) => p.id === state.failStep)) state.failStep = '';
  for (const [id, choice] of Object.entries(state.choices)) {
    if (!first.steps.some((p) => p.id === id && p.type === 'branch') ||
        !first.edges.some((e) => e.from_step === id && e.condition === choice)) delete state.choices[id];
  }
  if (!first.steps.some((p) => p.id === state.selected)) {
    state.selected = '';
    if (state.draft) state.draft = null;
  }
  if (state.draft && !first.steps.some((p) => p.id === state.draft.id)) {
    state.draft = null;
  }
  if (opened) fitZoom();
  render();
  return true;
}

async function openFlow(flowId, { share = true } = {}) {
  try {
    await loadFlow(flowId);
    if (share && state.flow?.flow_id === flowId) shareSelection();
  } catch (error) {
    fail(error);
  }
}

let shareTimer = 0;
function shareSelection() {
  if (standalone) return;
  clearTimeout(shareTimer);
  const flowId = state.flow?.flow_id || '';
  const selected = state.selected;
  shareTimer = setTimeout(async () => {
    try {
      const session = await call('session_state', { action: 'get' });
      if (state.flow?.flow_id !== flowId || selected !== state.selected) return;
      if (session.revision !== state.sessionRevision && session.actor !== 'human') return;
      const data = await call('session_state', { action: 'update', active_flow_id: flowId,
        selected_step_id: selected, expected_revision: session.revision, actor: 'human' });
      state.sessionRevision = data.revision;
      state.activity = data.activity;
    } catch {
      // Selection sync is best effort; the next poll recovers.
    }
  }, 600);
}

async function flushSync() {
  if (syncInFlight || !pendingSync || state.busy > 0 || isSyncBlocked()) return;
  pendingSync = false;
  syncInFlight = true;
  const mySeq = ++syncSeq;
  state.lastPoll = Date.now();
  try {
    const session = await call('session_state', { action: 'get' });
    if (mySeq !== syncSeq || isSyncBlocked()) {
      pendingSync = true;
      return;
    }
    if (session.revision === state.sessionRevision) return;
    state.activity = session.activity;
    await loadList();
    if (mySeq !== syncSeq || isSyncBlocked()) {
      pendingSync = true;
      return;
    }
    const follow = !state.draft && session.actor !== 'human' && session.active_flow_id;
    const applied = await loadFlow(follow || state.flow?.flow_id, { fromSync: true });
    if (!applied || mySeq !== syncSeq) {
      pendingSync = true;
      return;
    }
    state.sessionRevision = session.revision;
  } catch {
    // Transient host hiccup; keep the current view.
  } finally {
    syncInFlight = false;
    if (pendingSync && state.busy === 0 && !isSyncBlocked()) {
      queueMicrotask(flushSync);
    }
  }
}

function poll() {
  scheduleSync();
}

async function refresh() {
  $('loading').hidden = false;
  try {
    const session = await call('session_state', { action: 'get' });
    state.sessionRevision = session.revision;
    state.activity = session.activity;
    await loadList();
    const wanted = state.flows.some((f) => f.flow_id === session.active_flow_id) ? session.active_flow_id : state.flows[0]?.flow_id;
    state.selected = session.selected_step_id || '';
    await loadFlow(wanted);
    if (standalone) showBanner('Standalone preview: this is a read-only sample. Open the app in Agent Rocko Canvas to edit and save.');
  } catch (error) {
    fail(error);
  } finally {
    $('loading').hidden = true;
  }
}

// ---------- rendering ----------
function renderList() {
  $('flow-list').replaceChildren(...state.flows.map((flow) => h('li', {},
    h('button', { type: 'button', class: 'flow-item', 'aria-current': flow.flow_id === state.flow?.flow_id ? 'true' : 'false', onclick: () => openFlow(flow.flow_id) },
      h('strong', { text: flow.name }),
      h('small', { class: 'num', text: `${flow.step_count} steps · ${flow.edge_count} links · r${flow.revision} · ${flow.valid ? flow.last_run_status === 'never' ? 'not run' : flow.last_run_status : 'needs fixes'}` })))));
  const picker = $('flow-picker');
  picker.replaceChildren(...state.flows.map((f) => h('option', { value: f.flow_id, text: f.name })),
    h('option', { value: '__new', text: '+ New flow…' }), h('option', { value: '__template', text: '+ From template…' }));
  picker.value = state.flow?.flow_id || '__new';
}

function statuses() {
  if (!state.trace) return null;
  return Object.fromEntries(state.trace.steps.map((r) => [r.step_id, r.wave <= state.reveal ? r.status : 'pending']));
}

function renderCanvas() {
  const flow = state.flow;
  renderGraph($('canvas'), {
    flow: state.flow, selected: state.selected, connectFrom: state.connectFrom, statuses: statuses(), zoom: state.zoom,
  }, {
    current: () => state.flow === flow,
    select: selectStep,
    connect: (from, to) => mutate('edge_connect', { action: 'add', from_step: from, to_step: to }),
    move: (id, x, y) => mutate('step_manage', { action: 'move', step_id: id, x, y }),
    nudge: queueNudge,
  });
}

let nudgeTimer = 0;
function queueNudge(id, x, y) {
  clearTimeout(nudgeTimer);
  const flow = state.flow;
  nudgeTimer = setTimeout(() => {
    if (state.flow === flow) mutate('step_manage', { action: 'move', step_id: id, x, y });
  }, 450);
}

const inspectorActions = {
  select: selectStep,
  draft: (id, key, value) => {
    const values = state.draft?.id === id ? state.draft.values : {};
    state.draft = { id, values: { ...values, [key]: value } };
  },
  rerender: () => renderSide(),
  save: saveStep,
  remove: confirmDelete,
  connect: (from, to) => mutate('edge_connect', { action: 'add', from_step: from, to_step: to }),
  disconnect: (from, to) => mutate('edge_connect', { action: 'remove', from_step: from, to_step: to }),
  condition: (from, to, condition) => mutate('edge_connect', { action: 'add', from_step: from, to_step: to, condition }),
};

function renderSide() {
  renderInspector($('inspector'), state, inspectorActions);
}

function render() {
  const flow = state.flow;
  $('flow-title').textContent = flow ? flow.name : 'No flow open';
  const chip = $('validity-chip');
  chip.hidden = !flow;
  $('revision-chip').hidden = !flow;
  if (flow) {
    const v = flow.validation;
    chip.className = `chip ${v.error_count ? 'fail' : v.warning_count ? 'warn' : 'ok'}`;
    chip.textContent = v.error_count ? `${v.error_count} errors` : v.warning_count ? `${v.warning_count} warnings` : 'Valid';
    $('revision-chip').textContent = `r${flow.revision}`;
  }
  for (const id of ['btn-dry-run', 'btn-compile']) $(id).disabled = !flow?.validation.valid;
  for (const id of ['btn-mermaid', 'btn-add-step', 'btn-connect', 'btn-layout']) $(id).disabled = !flow;
  const empty = !flow || !flow.steps.length;
  $('empty').hidden = !empty;
  $('empty-title').textContent = flow ? 'No steps yet' : 'No flows yet';
  $('empty-add').textContent = flow ? 'Add a step' : 'Create a blank flow';
  $('loading').hidden = true;
  renderList();
  renderCanvas();
  renderSide();
  renderTrace();
  if (state.tab === 'runs') renderRuns();
}

function selectStep(id) {
  if (state.connecting && id) {
    if (!state.connectFrom) {
      state.connectFrom = id;
      updateConnectHint();
      renderCanvas();
    } else if (state.connectFrom !== id) {
      const from = state.connectFrom;
      setConnecting(false);
      mutate('edge_connect', { action: 'add', from_step: from, to_step: id });
    }
    return;
  }
  if (state.draft && state.draft.id !== id) state.draft = null;
  state.selected = id;
  renderCanvas();
  renderSide();
  shareSelection();
}

function updateConnectHint() {
  const name = state.flow?.steps.find((p) => p.id === state.connectFrom)?.name;
  $('connect-hint').textContent = name ? `Choose the step that runs after “${name}”. Esc cancels.` : 'Choose the step that runs first. Esc cancels.';
}

function setConnecting(on) {
  state.connecting = on && Boolean(state.flow);
  state.connectFrom = state.connecting ? state.selected : '';
  $('btn-connect').setAttribute('aria-pressed', String(state.connecting));
  $('connect-hint').hidden = !state.connecting;
  if (state.connecting) updateConnectHint();
  renderCanvas();
}

// ---------- step editing ----------
async function saveStep(id) {
  const step = state.flow.steps.find((p) => p.id === id);
  const values = state.draft?.id === id ? state.draft.values : {};
  if (!Object.keys(values).length) return toast('No changes to save.');
  const args = { action: 'update', step_id: id };
  const config = {};
  if (values.name !== undefined) args.name = values.name;
  if (values.type !== undefined) args.type = values.type;
  for (const key of ['retry_count', 'timeout_s']) {
    if (values[key] !== undefined && values[key] !== '') args[key] = Number.parseInt(values[key], 10);
  }
  for (const [key] of CONFIG_FIELDS[args.type || step.type]) {
    if (values[key] !== undefined) config[key] = values[key];
  }
  if (values.estimate_s !== undefined) config.estimate_s = Number.parseInt(values.estimate_s, 10) || 0;
  if (values.inputs !== undefined) config.inputs = values.inputs.split(',').map((v) => v.trim()).filter(Boolean);
  if (Object.keys(config).length) args.config = config;
  const submitted = state.draft;
  const saved = await mutate('step_manage', args);
  if (saved && state.draft === submitted) {
    state.draft = null;
    renderSide();
    toast('Step saved.');
  }
  return saved;
}

async function addStep(type, name, config) {
  const args = { action: 'add', type, name };
  if (config && Object.keys(config).length) args.config = config;
  const result = await mutate('step_manage', args);
  if (result) selectStep(result.step_id);
}

// ---------- dialogs ----------
function openDialog(title, body, foot = []) {
  $('dialog-title').textContent = title;
  $('dialog-body').replaceChildren(...[body].flat());
  $('dialog-foot').replaceChildren(...foot);
  if (!$('dialog').open) $('dialog').showModal();
}
const closeDialog = () => $('dialog').close();

function namePrompt(title, label, initial, submitLabel, onSubmit, extra = []) {
  const input = h('input', { maxlength: 80 });
  input.value = initial;
  const go = () => {
    const value = input.value.trim();
    if (!value) return input.focus();
    closeDialog();
    return onSubmit(value);
  };
  input.addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); go(); } });
  openDialog(title, [h('label', { class: 'field' }, label, input), ...extra],
    [h('button', { type: 'button', class: 'btn btn-primary', text: submitLabel, onclick: go })]);
  input.focus();
  input.select();
}

function newFlowDialog() {
  const description = h('input', { maxlength: 400 });
  namePrompt('New flow', 'Name', 'Untitled runbook', 'Create flow', async (name) => {
    try {
      const made = await call('flow_create', { name, description: description.value, actor: 'human' });
      await loadList();
      await openFlow(made.flow_id);
    } catch (error) {
      fail(error);
    }
  }, [h('label', { class: 'field' }, 'Description (optional)', description)]);
}

function addStepDialog(type = $('add-type').value) {
  if (!state.flow) return newFlowDialog();
  if (type === 'rocko_app_tool') {
    const appId = h('input', { maxlength: 64, placeholder: 'e.g. rocko-api-studio' });
    appId.value = 'rocko-api-studio';
    const toolName = h('input', { maxlength: 48, placeholder: 'e.g. preflight' });
    toolName.value = 'preflight';
    return namePrompt(
      `Add ${TYPE_LABEL[type].toLowerCase()} step`,
      'Step name',
      '',
      'Add step',
      (name) => addStep(type, name, {
        app_id: appId.value.trim() || 'rocko-api-studio',
        tool_name: toolName.value.trim() || 'preflight',
      }),
      [
        h('label', { class: 'field' }, 'App id', appId),
        h('label', { class: 'field' }, 'Tool name', toolName),
      ],
    );
  }
  return namePrompt(`Add ${TYPE_LABEL[type].toLowerCase()} step`, 'Step name', '', 'Add step', (name) => addStep(type, name));
}

const TEMPLATE_CHOICES = [
  ['ci_release_pipeline', 'CI release', 'Lint and test, pick the version bump, sign off, announce.'],
  ['media_production_pipeline', 'Media production', 'Script, voice and visuals in parallel, assemble, review.'],
  ['research_digest', 'Research digest', 'Three source scans, synthesis, fact check, publish.'],
  ['nightly_qa_sweep', 'Nightly QA sweep', 'Parallel checks that page someone only when red.'],
];

function templateDialog() {
  openDialog('Start from a template', TEMPLATE_CHOICES.map(([id, name, text]) =>
    h('button', {
      type: 'button', class: 'choice', onclick: async () => {
        closeDialog();
        try {
          const made = await call('template_apply', { template_id: id, actor: 'human' });
          await loadList();
          await openFlow(made.flow_id);
          toast('Template added as a new flow.');
        } catch (error) {
          fail(error);
        }
      },
    }, h('strong', { text: name }), h('span', { class: 'meta', text }))));
}

function confirmDelete(id) {
  const step = state.flow?.steps.find((p) => p.id === id);
  if (!step) return;
  openDialog('Delete step?', h('p', { text: `“${step.name}” and its links will be removed.` }), [
    h('button', { type: 'button', class: 'btn', text: 'Keep step', onclick: closeDialog }),
    h('button', {
      type: 'button', class: 'btn btn-danger', text: 'Delete step', onclick: () => {
        closeDialog();
        state.selected = '';
        if (state.draft?.id === id) state.draft = null;
        mutate('step_manage', { action: 'delete', step_id: id });
      },
    }),
  ]);
}

function textDialog(title, text, notes) {
  const area = h('textarea', { readonly: true, spellcheck: 'false', 'aria-label': title });
  area.value = text;
  const copy = async () => {
    area.select();
    try {
      await navigator.clipboard.writeText(text);
      toast('Copied.');
    } catch {
      toast('Clipboard is blocked here. The text is selected: press Ctrl+C.');
    }
  };
  openDialog(title, [...notes, area], [h('button', { type: 'button', class: 'btn btn-primary', text: 'Copy', onclick: copy })]);
}

async function compileDialog() {
  const inputs = ['owner_capsule_id', 'worker_capsule_id', 'reviewer_capsule_id'].map((key) => {
    const node = h('input', { maxlength: 192, placeholder: 'optional until you submit', 'data-arg': key });
    return h('label', { class: 'field' }, key.replaceAll('_', ' '), node);
  });
  const mode = h('select', {}, h('option', { value: 'final', text: 'One final reviewer' }), h('option', { value: 'per_step', text: 'A reviewer per step' }));
  const run = async () => {
    const args = { flow_id: state.flow.flow_id, review_mode: mode.value };
    for (const node of $('dialog-body').querySelectorAll('input[data-arg]')) {
      if (node.value.trim()) args[node.dataset.arg] = node.value.trim();
    }
    try {
      const data = await call('rocko_workflow_export', args);
      textDialog(`Workflow spec · ${data.workload_count} workloads`, JSON.stringify(data.spec, null, 2),
        data.warnings.map((w) => h('p', { class: 'note', text: w })));
    } catch (error) {
      closeDialog();
      fail(error);
    }
  };
  openDialog('Compile to Agent Rocko workflow', [...inputs, h('label', { class: 'field' }, 'Review', mode)],
    [h('button', { type: 'button', class: 'btn btn-primary', text: 'Compile', onclick: run })]);
}

async function mermaidDialog() {
  try {
    const data = await call('export_mermaid', { flow_id: state.flow.flow_id });
    if (data.truncated) {
      openDialog('Mermaid diagram', h('p', { text: 'Preview exceeds the size limit. Save the complete diagram to a file.' }));
    } else {
      textDialog('Mermaid diagram', data.mermaid, []);
    }
    $('dialog-foot').prepend(h('button', {
      type: 'button', class: 'btn', text: 'Save .mmd file', onclick: async () => {
        try {
          const saved = await call('export_mermaid', { flow_id: data.flow_id, write_file: true });
          toast(`Saved to ${saved.path}`);
        } catch (error) {
          closeDialog();
          fail(error);
        }
      },
    }));
  } catch (error) {
    fail(error);
  }
}

function commands() {
  return [
    ['Dry run this flow', dryRun],
    ['Compile to workflow spec', () => state.flow?.validation.valid && compileDialog()],
    ['Export Mermaid diagram', () => state.flow && mermaidDialog()],
    ['New flow', newFlowDialog],
    ['Start from a template', templateDialog],
    ...Object.keys(TYPE_LABEL).map((type) => [`Add ${TYPE_LABEL[type].toLowerCase()} step`, () => addStepDialog(type)]),
    ['Tidy layout', tidy],
    ...state.flows.map((f) => [`Open ${f.name}`, () => openFlow(f.flow_id)]),
    ...(state.flow?.steps || []).map((p) => [`Go to step ${p.name}`, () => selectStep(p.id)]),
  ];
}

function palette() {
  const search = h('input', { placeholder: 'Type a command, flow or step', 'aria-label': 'Search commands' });
  search.setAttribute('role', 'combobox');
  search.setAttribute('aria-expanded', 'true');
  search.setAttribute('aria-controls', 'command-options');
  const list = h('div', { id: 'command-options', class: 'dialog-body', role: 'listbox', 'aria-label': 'Commands' });
  let matches = [];
  let index = 0;
  const run = (command) => { closeDialog(); command?.[1](); };
  const draw = () => {
    matches = commands().filter(([label]) => label.toLowerCase().includes(search.value.toLowerCase())).slice(0, 12);
    index = Math.min(index, Math.max(0, matches.length - 1));
    list.replaceChildren(...(matches.length ? matches.map((command, i) => h('button', {
      type: 'button', role: 'option', id: 'cmd-' + i, tabindex: -1, class: 'choice', 'aria-selected': String(i === index), text: command[0], onclick: () => run(command),
    })) : [h('p', { class: 'meta', text: 'Nothing matches.' })]));
    if (matches.length) search.setAttribute('aria-activedescendant', 'cmd-' + index);
    else search.removeAttribute('aria-activedescendant');
    list.children[index]?.scrollIntoView({ block: 'nearest' });
  };
  search.addEventListener('input', () => { index = 0; draw(); });
  search.addEventListener('keydown', (e) => {
    if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
      e.preventDefault();
      index = (index + (e.key === 'ArrowDown' ? 1 : -1) + matches.length) % Math.max(1, matches.length);
      draw();
    } else if (e.key === 'Enter') {
      e.preventDefault();
      run(matches[index]);
    }
  });
  openDialog('Commands', [search, list]);
  draw();
  search.focus();
}

function helpDialog() {
  openDialog('Keyboard shortcuts', [
    ['Ctrl K', 'Command palette'], ['R', 'Dry run'], ['C', 'Connect steps'], ['1 – 6', 'Add a step by type'],
    ['Arrows', 'Move the focused step'], ['Delete', 'Delete the selected step'], ['Esc', 'Cancel or deselect'],
  ].map(([key, text]) => h('div', { class: 'inline' }, h('span', { text }), h('kbd', { text: key }))));
}

// ---------- dry run + history ----------
async function dryRun() {
  if (!state.flow?.validation.valid) return toast('Fix the errors before a dry run.');
  const args = { flow_id: state.flow.flow_id, actor: 'human', expected_revision: state.flow.revision };
  const choices = Object.entries(state.choices).filter(([, choice]) => choice).map(([step_id, choice]) => ({ step_id, choice }));
  if (choices.length) args.branch_choices = choices;
  if (state.failStep) args.fail_steps = [state.failStep];
  try {
    const result = await call('dry_run_simulate', args);
    if (state.flow?.flow_id !== args.flow_id || state.flow.revision !== args.expected_revision) return;
    state.trace = result;
    state.reveal = result.waves.length;
    showTab('trace');
    renderCanvas();
    renderTrace();
    await loadList();
  } catch (error) {
    fail(error);
  }
  return null;
}

function renderSimOptions() {
  const flow = state.flow;
  const root = $('sim-options');
  root.replaceChildren();
  if (!flow?.steps.length) return;
  const fail_ = h('select', { onchange: (e) => { state.failStep = e.target.value; } },
    h('option', { value: '', text: 'Nothing fails' }), flow.steps.map((p) => h('option', { value: p.id, text: p.name })));
  fail_.value = state.failStep;
  root.append(h('label', {}, 'Inject failure', fail_));
  for (const step of flow.steps.filter((p) => p.type === 'branch')) {
    const options = [...new Set(flow.edges.filter((e) => e.from_step === step.id && e.condition).map((e) => e.condition))];
    if (!options.length) continue;
    const select = h('select', { onchange: (e) => { state.choices[step.id] = e.target.value; } },
      h('option', { value: '', text: 'Default path' }), options.map((o) => h('option', { value: o, text: o })));
    select.value = options.includes(state.choices[step.id]) ? state.choices[step.id] : '';
    root.append(h('label', {}, clip(step.name, 28), select));
  }
  if (state.trace) {
    const total = state.trace.waves.length;
    const move = (delta) => { state.reveal = Math.min(total, Math.max(0, state.reveal + delta)); renderCanvas(); renderTrace(); };
    root.append(
      h('button', { type: 'button', class: 'btn btn-small', text: 'Previous wave', disabled: state.reveal <= 0, onclick: () => move(-1) }),
      h('span', { class: 'meta num', text: `wave ${state.reveal} of ${total}` }),
      h('button', { type: 'button', class: 'btn btn-small', text: 'Next wave', disabled: state.reveal >= total, onclick: () => move(1) }));
  }
}

function renderTrace() {
  renderSimOptions();
  const root = $('trace');
  const trace = state.trace;
  if (!trace) {
    root.replaceChildren(h('p', { class: 'meta', text: 'Run a dry run to see the wave-by-wave schedule. Nothing is executed.' }));
    return;
  }
  const span = Math.max(1, trace.wall_clock_ms);
  const stat = (label, value, cls) => h('div', { class: 'stat' }, h('span', { text: label }), h('strong', { class: cls, text: value }));
  root.replaceChildren(
    h('div', { class: 'stats' }, stat('Result', trace.status, `status-${trace.status}`), stat('Wall clock', duration(trace.wall_clock_ms)),
      stat('If serial', duration(trace.serial_ms)), stat('Saved', duration(Math.max(0, trace.serial_ms - trace.wall_clock_ms)))),
    ...trace.steps.map((row) => h('button', { type: 'button', class: row.wave > state.reveal ? 'trace-row pending' : 'trace-row', onclick: () => selectStep(row.step_id), 'aria-label': `${row.name}: ${row.status}, wave ${row.wave}, ${duration(row.duration_ms)}. ${row.output}` },
      h('span', { class: 'wave', text: `W${row.wave}` }),
      h('span', { class: `name status-${row.status}`, text: row.name }),
      s('svg', { viewBox: '0 0 1000 14', preserveAspectRatio: 'none', 'aria-hidden': 'true' },
        s('rect', { x: (row.start_ms / span) * 1000, y: 2, width: Math.max(6, (row.duration_ms / span) * 1000), height: 10, class: `bar-${row.status}` })),
      h('span', { class: 'time', text: duration(row.duration_ms) }),
      h('span', { class: 'trace-output', text: `${row.status} · ${row.output}` }))));
}

async function renderRuns() {
  const root = $('panel-runs');
  if (!state.flow) return root.replaceChildren(h('p', { class: 'meta', text: 'Open a flow to see its runs.' }));
  try {
    const data = await call('run_list', { flow_id: state.flow.flow_id, limit: 20 });
    if (!data.runs.length) {
      root.replaceChildren(h('p', { class: 'meta', text: 'No runs yet. Dry runs and agent-recorded runs land here.' }),
        h('button', { type: 'button', class: 'btn', text: 'Dry run now', onclick: dryRun }));
      return null;
    }
    const m = data.metrics;
    root.replaceChildren(
      h('p', { class: 'meta num', text: `${m.run_count} runs · ${Math.round(m.pass_rate * 100)}% passed · average ${duration(m.avg_duration_ms)}` }),
      h('table', { class: 'run-table' },
        h('thead', {}, h('tr', {}, ['Status', 'Mode', 'Duration', 'By', 'When'].map((t) => h('th', { scope: 'col', text: t })))),
        h('tbody', {}, data.runs.map((r) => h('tr', {},
          h('td', { class: `status status-${r.status}`, text: r.status }), h('td', { text: r.mode }), h('td', { text: duration(r.duration_ms) }),
          h('td', { text: clip(r.actor, 16) }), h('td', { text: new Date(r.created_at).toLocaleString() }))))));
  } catch (error) {
    root.replaceChildren(h('p', { class: 'note', text: error.message }));
  }
  return null;
}

function showTab(name) {
  state.tab = name;
  for (const tab of ['trace', 'runs']) {
    $(`tab-${tab}`).setAttribute('aria-selected', String(tab === name));
    $(`tab-${tab}`).tabIndex = tab === name ? 0 : -1;
    $(`panel-${tab}`).hidden = tab !== name;
  }
  $('drawer-body').hidden = false;
  $('btn-drawer').setAttribute('aria-expanded', 'true');
  $('btn-drawer').textContent = 'Collapse';
  if (name === 'runs') renderRuns();
}

async function tidy() {
  if (!state.flow) return;
  const flow = state.flow;
  for (const move of tidyPositions(flow.steps, flow.validation.waves)) {
    if (state.flow?.flow_id !== flow.flow_id) break;
    if (!(await mutate('step_manage', { action: 'move', step_id: move.id, x: move.x, y: move.y }))) break;
  }
}

/** Shrink a freshly opened graph to the pane, but never past readable. */
function fitZoom() {
  const available = $('canvas-scroll').clientWidth;
  const needed = Math.max(320, ...(state.flow?.steps || []).map((p) => p.x + NODE_W + 40));
  state.zoom = available ? Math.min(1, Math.max(0.7, Math.floor((available / needed) * 20) / 20)) : 1;
  $('zoom-read').textContent = `${Math.round(state.zoom * 100)}%`;
}

function zoom(delta) {
  state.zoom = Math.min(1.5, Math.max(0.5, Math.round((state.zoom + delta) * 20) / 20));
  $('zoom-read').textContent = `${Math.round(state.zoom * 100)}%`;
  renderCanvas();
}

// ---------- wiring ----------
const on = (id, handler) => $(id).addEventListener('click', handler);
on('btn-dry-run', dryRun);
on('btn-compile', compileDialog);
on('btn-mermaid', mermaidDialog);
on('btn-palette', palette);
on('btn-new-flow', newFlowDialog);
on('btn-templates', templateDialog);
on('btn-add-step', () => addStepDialog());
on('btn-connect', () => setConnecting(!state.connecting));
on('btn-layout', tidy);
on('btn-zoom-out', () => zoom(-0.1));
on('btn-zoom-in', () => zoom(0.1));
on('btn-help', helpDialog);
on('dialog-close', closeDialog);
on('banner-close', hideBanner);
on('empty-template', templateDialog);
on('empty-add', () => addStepDialog());
on('validity-chip', () => { selectStep(''); $('inspector').scrollIntoView({ block: 'nearest' }); });
on('tab-trace', () => showTab('trace'));
on('tab-runs', () => showTab('runs'));
on('btn-drawer', () => {
  const body = $('drawer-body');
  body.hidden = !body.hidden;
  $('btn-drawer').setAttribute('aria-expanded', String(!body.hidden));
  $('btn-drawer').textContent = body.hidden ? 'Expand' : 'Collapse';
});
document.querySelector('.tabs').addEventListener('keydown', (event) => {
  if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return;
  const next = state.tab === 'trace' ? 'runs' : 'trace';
  showTab(next);
  $(`tab-${next}`).focus();
});
$('flow-picker').addEventListener('change', (event) => {
  const { value } = event.target;
  if (value === '__new' || value === '__template') {
    event.target.value = state.flow?.flow_id || '';
    (value === '__new' ? newFlowDialog : templateDialog)();
  } else {
    openFlow(value);
  }
});
$('canvas').addEventListener('click', (event) => {
  if (event.target.hasAttribute('data-background') && state.selected && !state.connecting) selectStep('');
});

document.addEventListener('keydown', (event) => {
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'k') {
    event.preventDefault();
    palette();
    return;
  }
  if ($('dialog').open || event.ctrlKey || event.metaKey || event.altKey) return;
  if (event.key === 'Escape') {
    if (state.connecting) setConnecting(false);
    else if (state.selected) selectStep('');
    return;
  }
  if (event.target.closest?.('input, textarea, select')) return;
  const key = event.key.toLowerCase();
  if (key === 'r') dryRun();
  else if (key === 'c' && state.flow) setConnecting(!state.connecting);
  else if (key === '?') helpDialog();
  else if (key === 'delete' && state.selected) confirmDelete(state.selected);
  else if (/^[1-6]$/.test(key) && state.flow) {
    event.preventDefault();
    addStepDialog(Object.keys(TYPE_LABEL)[Number(key) - 1]);
  }
});

window.addEventListener('pointerdown', () => { pointerDown = true; }, true);
window.addEventListener('pointerup', () => { pointerDown = false; flushSync(); }, true);
window.addEventListener('pointercancel', () => { pointerDown = false; flushSync(); }, true);
window.addEventListener('blur', () => { pointerDown = false; flushSync(); });
window.addEventListener('focus', () => flushSync());
document.addEventListener('visibilitychange', () => { if (!document.hidden) flushSync(); });
document.addEventListener('focusout', () => flushSync());
$('dialog').addEventListener('close', () => flushSync());
window.addEventListener('beforeunload', () => bridge?.disconnect());
if (!standalone) {
  setTimeout(() => {
    if (!bridge.isReady()) showBanner('Waiting for the Agent Rocko Canvas host to connect…');
  }, 2500);
  setInterval(poll, 12000);
}
refresh();

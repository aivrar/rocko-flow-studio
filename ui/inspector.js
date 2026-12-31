// Right-hand inspector: step editor, or flow overview when nothing is selected.
import { h, duration } from './dom.js';
import { TYPE_LABEL } from './graph.js';

export const CONFIG_FIELDS = {
  rocko_app_tool: [['app_id', 'App id', 64], ['tool_name', 'Tool name', 48], ['arguments_json', 'Arguments (JSON object)', 1000, true]],
  transform: [['expression', 'Expression', 300, true]],
  branch: [['expression', 'Question to decide', 300, true], ['default_branch', 'Default condition', 80]],
  gate: [['approver', 'Approver', 64], ['criteria', 'Pass criteria', 300, true]],
  parallel_group: [],
  notify: [['channel', 'Channel', 64], ['message', 'Message', 300, true]],
};

function field(label, control) {
  return h('label', { class: 'field' }, label, control);
}

function stepEditor(model, actions) {
  const { flow, selected, draft } = model;
  const step = flow.steps.find((p) => p.id === selected);
  const values = draft && draft.id === step.id ? draft.values : {};
  const current = (key, fallback) => (key in values ? values[key] : fallback ?? '');
  const remember = (key, value) => actions.draft(step.id, key, value);
  const input = (key, fallback, props = {}) => h(props.area ? 'textarea' : 'input', {
    'data-key': key, maxlength: props.max, type: props.type, min: props.min, max: props.limit,
    oninput: (e) => remember(key, e.target.value),
  });
  const filled = (key, fallback, props) => {
    const node = input(key, fallback, props);
    node.value = current(key, fallback);
    return node;
  };

  const typeSelect = h('select', { 'data-key': 'type', onchange: (e) => { remember('type', e.target.value); actions.rerender(); } },
    Object.keys(CONFIG_FIELDS).map((key) => h('option', { value: key, text: TYPE_LABEL[key] })));
  const type = current('type', step.type);
  typeSelect.value = type;

  const config = CONFIG_FIELDS[type].map(([key, label, max, area]) =>
    field(label, filled(key, step.config[key], { max, area })));

  const names = new Map(flow.steps.map((p) => [p.id, p.name]));
  const edgeRows = flow.edges.filter((e) => e.from_step === step.id || e.to_step === step.id).map((e) => {
    const outgoing = e.from_step === step.id;
    const other = outgoing ? e.to_step : e.from_step;
    const row = h('div', { class: 'inline' },
      h('span', { class: 'edge-name', text: `${outgoing ? '→' : '←'} ${names.get(other) || other}` }),
      h('button', { type: 'button', class: 'btn btn-small btn-quiet', text: 'Remove', 'aria-label': `Remove link with ${names.get(other)}`, onclick: () => actions.disconnect(e.from_step, e.to_step) }));
    if (!outgoing || step.type !== 'branch') return row;
    const condition = h('input', { maxlength: 80, 'aria-label': `Condition for path to ${names.get(other)}`, placeholder: 'condition, e.g. yes' });
    condition.value = e.condition;
    condition.addEventListener('change', () => actions.condition(e.from_step, e.to_step, condition.value));
    return h('div', { class: 'field' }, row, condition);
  });

  const feeds = h('select', { 'aria-label': 'Add a step that runs after this one' },
    h('option', { value: '', text: 'Then run…' }),
    flow.steps.filter((p) => p.id !== step.id && !flow.edges.some((e) => e.from_step === step.id && e.to_step === p.id))
      .map((p) => h('option', { value: p.id, text: p.name })));
  feeds.addEventListener('change', () => feeds.value && actions.connect(step.id, feeds.value));

  const issues = flow.validation.issues.filter((i) => i.step_id === step.id);

  return [
    h('section', {},
      h('div', { class: 'inline' }, h('h2', { text: 'Step' }),
        h('button', { type: 'button', class: 'btn btn-small btn-quiet', text: 'Flow overview', onclick: () => actions.select('') })),
      h('span', { class: 'meta', text: step.id }),
      issues.map((i) => h('p', { class: `row-btn issue ${i.severity}`, text: i.message })),
      field('Name', filled('name', step.name, { max: 80 })),
      field('Type', typeSelect),
      config,
      h('div', { class: 'field-pair' },
        field('Retries', filled('retry_count', step.retry_count, { type: 'number', min: 0, limit: 5 })),
        field('Timeout (s)', filled('timeout_s', step.timeout_s, { type: 'number', min: 1, limit: 86400 }))),
      h('div', { class: 'field-pair' },
        field('Estimate (s)', filled('estimate_s', step.config.estimate_s, { type: 'number', min: 0, limit: 86400 })),
        field('Reads from (ids)', filled('inputs', (step.config.inputs || []).join(', '), { max: 300 }))),
      h('div', { class: 'inline' },
        h('button', { type: 'button', class: 'btn btn-primary', text: 'Save step', onclick: () => actions.save(step.id) }),
        h('button', { type: 'button', class: 'btn btn-danger', text: 'Delete', onclick: () => actions.remove(step.id) }))),
    h('section', {}, h('h3', { text: 'Dependencies' }), edgeRows.length ? edgeRows : h('p', { class: 'meta', text: 'Not linked yet.' }), feeds),
  ];
}

function overview(model, actions) {
  const { flow, activity } = model;
  const v = flow.validation;
  const stat = (label, value) => h('div', { class: 'stat' }, h('span', { text: label }), h('strong', { text: value }));
  return [
    h('section', {},
      h('h2', { text: 'Flow overview' }),
      h('p', { class: 'meta', text: flow.description || 'No description.' }),
      h('div', { class: 'stats' }, stat('Critical path', duration(v.critical_path_ms)), stat('Waves', v.depth), stat('Widest', v.width), stat('Steps', flow.steps.length))),
    h('section', {}, h('h3', { text: `Checks · ${v.error_count} errors, ${v.warning_count} warnings` }),
      v.issues.length
        ? v.issues.map((i) => h('button', { type: 'button', class: `row-btn issue ${i.severity}`, text: i.message, onclick: () => i.step_id && actions.select(i.step_id) }))
        : h('p', { class: 'meta', text: 'No cycles, missing references or orphan steps.' })),
    h('section', {}, h('h3', { text: 'Steps' }),
      h('ul', {}, flow.steps.map((p) => h('li', {}, h('button', { type: 'button', class: 'row-btn', onclick: () => actions.select(p.id) },
        h('span', { text: p.name }), h('span', { class: 'spacer' }), h('span', { class: 'meta', text: TYPE_LABEL[p.type] })))))),
    h('section', {}, h('h3', { text: 'Co-drive activity' }),
      activity.length
        ? h('ul', { class: 'activity' }, activity.slice(0, 12).map((a) => h('li', {}, h('span', { text: a.summary }),
          h('span', { class: 'meta num', text: `${a.actor} · ${new Date(a.at).toLocaleTimeString()}` }))))
        : h('p', { class: 'meta', text: 'Edits by you and agents appear here.' })),
  ];
}

export function renderInspector(root, model, actions) {
  const focusKey = root.contains(document.activeElement) ? document.activeElement.getAttribute('data-key') : null;
  const scroll = root.scrollTop;
  root.replaceChildren();
  if (!model.flow) return;
  const hasStep = model.flow.steps.some((p) => p.id === model.selected);
  root.append(...(hasStep ? stepEditor(model, actions) : overview(model, actions)));
  root.scrollTop = scroll;
  if (focusKey) root.querySelector(`[data-key="${focusKey}"]`)?.focus({ preventScroll: true });
}

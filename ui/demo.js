// Read-only sample used only when the page is opened outside Agent Rocko Canvas.
const step = (id, type, name, x, y, retry_count = 1, timeout_s = 600, config = {}) =>
  ({ id, type, name, x, y, retry_count, timeout_s, config });
const edge = (from_step, to_step) => ({ from_step, to_step, condition: '' });

const FLOW = {
  flow_id: 'flow-release-qa', name: 'Release QA & Publish Pipeline', revision: 1,
  description: 'Build, verify in parallel, hold at a release gate, then publish and announce.',
  default_timeout_s: 600, default_retries: 1, step_total: 6, edge_total: 6, recent_runs: [],
  steps: [
    step('build', 'rocko_app_tool', 'Build release candidate', 48, 130),
    step('unit-tests', 'rocko_app_tool', 'Run test suite', 308, 64, 2),
    step('diagnostics', 'rocko_app_tool', 'Static diagnostics', 308, 196),
    step('release-gate', 'gate', 'Release approval gate', 568, 130, 0, 3600),
    step('publish', 'transform', 'Assemble publish bundle', 828, 64),
    step('announce', 'notify', 'Announce the release', 828, 196),
  ],
  edges: [
    edge('build', 'unit-tests'), edge('build', 'diagnostics'), edge('unit-tests', 'release-gate'),
    edge('diagnostics', 'release-gate'), edge('release-gate', 'publish'), edge('release-gate', 'announce'),
  ],
  validation: {
    valid: true, error_count: 0, warning_count: 0, issues: [], depth: 4, width: 2,
    waves: [['build'], ['unit-tests', 'diagnostics'], ['release-gate'], ['publish', 'announce']],
    critical_path: ['build', 'unit-tests', 'release-gate', 'publish'], critical_path_ms: 420000,
  },
};

const traceRow = (step_id, wave, start_ms, duration_ms) => {
  const found = FLOW.steps.find((p) => p.id === step_id);
  return { step_id, name: found.name, type: found.type, status: 'passed', wave, start_ms, end_ms: start_ms + duration_ms, duration_ms, attempts: 1, output: 'sample output' };
};

export function demoInvoke(tool) {
  const replies = {
    flow_list: { flows: [{ flow_id: FLOW.flow_id, name: FLOW.name, step_count: 6, edge_count: 6, revision: 1, valid: true, last_run_status: 'never' }], total: 1 },
    flow_get: FLOW,
    session_state: { revision: 1, active_flow_id: FLOW.flow_id, selected_step_id: '', actor: 'demo', activity: [] },
    dry_run_simulate: {
      status: 'passed', wall_clock_ms: 420000, serial_ms: 470000,
      waves: FLOW.validation.waves.map((step_ids, i) => ({ wave: i + 1, step_ids })),
      steps: [traceRow('build', 1, 0, 90000), traceRow('unit-tests', 2, 90000, 180000), traceRow('diagnostics', 2, 90000, 45000),
        traceRow('release-gate', 3, 270000, 120000), traceRow('publish', 4, 390000, 30000), traceRow('announce', 4, 390000, 5000)],
    },
    run_list: { runs: [], total: 0, metrics: { run_count: 0, pass_rate: 0, avg_duration_ms: 0 } },
  };
  if (!replies[tool]) {
    return Promise.reject(Object.assign(new Error('This is a read-only sample. Open the app in Agent Rocko Canvas to edit.'), { code: 'demo.read_only' }));
  }
  return Promise.resolve(structuredClone(replies[tool]));
}

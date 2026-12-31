// SVG schematic: wave lanes, curved dependency wires, draggable step nodes.
import { s, clip, duration } from './dom.js';

export const NODE_W = 212;
export const NODE_H = 80;
export const TYPE_LABEL = {
  rocko_app_tool: 'APP TOOL', transform: 'TRANSFORM', branch: 'BRANCH',
  gate: 'GATE', parallel_group: 'PARALLEL', notify: 'NOTIFY',
};

function wirePath(x1, y1, x2, y2) {
  const bend = Math.max(36, Math.abs(x2 - x1) / 2);
  return `M ${x1} ${y1} C ${x1 + bend} ${y1}, ${x2 - bend} ${y2}, ${x2} ${y2}`;
}

/** Arrange steps into one column per wave. */
export function tidyPositions(steps, waves) {
  const byId = new Map(steps.map((step) => [step.id, step]));
  const sorted = new Set(waves.flat());
  const remaining = steps.map((step) => step.id).filter((id) => !sorted.has(id));
  const placed = remaining.length ? [...waves, remaining] : waves;
  // Wrap long chains and tall waves into bands within the 4000px coordinate limit.
  const columns = placed.flatMap((wave) => [wave.slice(0, 20), wave.slice(20)]).filter((w) => w.length);
  const moves = [];
  let top = 64;
  columns.forEach((wave, column) => {
    const band = column % 16;
    const tallest = Math.max(...columns.slice(column - band, column - band + 16).map((w) => w.length));
    wave.forEach((id, row) => {
      const step = byId.get(id);
      const x = 48 + band * 260;
      const y = top + (tallest - wave.length) * 66 + row * 132;
      if (step && (step.x !== x || step.y !== y)) moves.push({ id, x, y });
    });
    if (band === 15) top += tallest * 132;
  });
  return moves;
}

// A redraw between pointerdown and pointerup would swallow the gesture, so it waits.
let pointerActive = false;
let deferred = null;

export function renderGraph(svg, model, handlers) {
  if (pointerActive) {
    deferred = () => renderGraph(svg, model, handlers);
    return;
  }
  const { flow, selected, connectFrom, statuses, zoom } = model;
  const focusedId = svg.contains(document.activeElement)
    ? document.activeElement.getAttribute('data-step') : null;
  svg.replaceChildren();
  const steps = flow?.steps || [];
  if (!steps.length) {
    svg.setAttribute('width', 0);
    svg.setAttribute('height', 0);
    return;
  }
  const byId = new Map(steps.map((step) => [step.id, step]));
  const width = Math.max(320, ...steps.map((p) => p.x + NODE_W + 40));
  const height = Math.max(360, ...steps.map((p) => p.y + NODE_H + 72));
  const size = () => {
    svg.setAttribute('viewBox', `0 0 ${width} ${height}`);
    svg.setAttribute('width', Math.round(width * zoom));
    svg.setAttribute('height', Math.round(height * zoom));
  };
  size();

  svg.append(
    s('defs', {}, s('pattern', { id: 'dots', width: 20, height: 20, patternUnits: 'userSpaceOnUse' },
      s('circle', { cx: 1, cy: 1, r: 1, class: 'grid-dot' }))),
    s('rect', { width, height, fill: 'url(#dots)', 'data-background': '1' }),
  );

  // Wave ruler: a lane behind each topological wave, positioned by its members.
  (flow.validation?.waves || []).forEach((wave, index) => {
    const members = wave.map((id) => byId.get(id)).filter(Boolean);
    if (!members.length) return;
    const left = Math.min(...members.map((p) => p.x));
    if (index % 2 === 0) svg.append(s('rect', { x: left - 18, y: 0, width: NODE_W + 36, height, class: 'lane' }));
    svg.append(s('text', { x: left, y: 26, class: 'lane-label', text: `WAVE ${index + 1} · ${members.length}` }));
  });

  const critical = flow.validation?.critical_path || [];
  const cyclic = new Set((flow.validation?.issues || []).filter((i) => i.code === 'graph.cycle').map((i) => i.step_id));
  const wires = s('g', {});
  for (const edge of flow.edges) {
    const a = byId.get(edge.from_step);
    const b = byId.get(edge.to_step);
    if (!a || !b) continue;
    let cls = 'wire';
    const at = critical.indexOf(a.id);
    if (at !== -1 && critical[at + 1] === b.id) cls += ' critical';
    if (cyclic.has(a.id) && cyclic.has(b.id)) cls += ' cycle';
    if (selected === a.id || selected === b.id) cls += ' active';
    const x1 = a.x + NODE_W;
    const y1 = a.y + NODE_H / 2;
    const x2 = b.x;
    const y2 = b.y + NODE_H / 2;
    wires.append(s('path', { d: wirePath(x1, y1, x2, y2), class: cls, 'data-from': a.id, 'data-to': b.id }));
    if (edge.condition) {
      wires.append(s('text', { x: (x1 + x2) / 2, y: (y1 + y2) / 2 - 6, class: 'wire-label', 'text-anchor': 'middle', text: clip(edge.condition, 18) }));
    }
  }
  svg.append(wires);

  const worst = Object.create(null);
  for (const issue of flow.validation?.issues || []) {
    if (issue.step_id && worst[issue.step_id] !== 'error') worst[issue.step_id] = issue.severity;
  }

  const toLocal = (event) => {
    const box = svg.getBoundingClientRect();
    return { x: (event.clientX - box.left) / zoom, y: (event.clientY - box.top) / zoom };
  };
  const stepAt = (point) => [...steps].reverse().find(
    (p) => point.x >= p.x - 14 && point.x <= p.x + NODE_W && point.y >= p.y && point.y <= p.y + NODE_H);

  const redraw = (step) => {
    for (const path of wires.querySelectorAll('path')) {
      const a = byId.get(path.getAttribute('data-from'));
      const b = byId.get(path.getAttribute('data-to'));
      if (a === step || b === step) {
        path.setAttribute('d', wirePath(a.x + NODE_W, a.y + NODE_H / 2, b.x, b.y + NODE_H / 2));
      }
    }
  };

  for (const step of steps) {
    const status = statuses?.[step.id];
    const classes = ['node', step.id === selected && 'selected', step.id === connectFrom && 'source',
      worst[step.id] && `issue-${worst[step.id]}`, status && `run-${status}`].filter(Boolean).join(' ');
    const group = s('g', {
      class: classes, tabindex: 0, role: 'button', 'data-step': step.id,
      transform: `translate(${step.x} ${step.y})`,
      'aria-label': `${TYPE_LABEL[step.type]} step ${step.name}${status ? `, dry run ${status}` : ''}${worst[step.id] ? `, has ${worst[step.id]}` : ''}`,
      'aria-pressed': step.id === selected ? 'true' : 'false',
    },
      s('rect', { x: -4, y: -4, width: NODE_W + 8, height: NODE_H + 8, rx: 14, class: 'halo' }),
      s('rect', { width: NODE_W, height: NODE_H, rx: 10, class: 'card' }),
      s('text', { x: 14, y: 20, class: 'kind', text: TYPE_LABEL[step.type] }),
      s('circle', { cx: NODE_W - 16, cy: 16, r: 4.5, class: 'lamp' }),
      s('text', { x: 14, y: 43, class: 'title', text: clip(step.name, 27) }),
      s('text', { x: 14, y: 65, class: 'foot', text: `retry ${step.retry_count} · limit ${duration(step.timeout_s * 1000)}` }),
      s('circle', { cx: 0, cy: NODE_H / 2, r: 5, class: 'port' }),
      s('circle', { cx: NODE_W, cy: NODE_H / 2, r: 5, class: 'port port-out' }),
      s('circle', { cx: NODE_W, cy: NODE_H / 2, r: 16, class: 'port-hit' }),
    );

    let drag = null;
    group.addEventListener('pointerdown', (event) => {
      if (event.button !== 0 || pointerActive) return;
      pointerActive = true;
      const point = toLocal(event);
      const fromPort = event.target.classList.contains('port-hit');
      drag = { pointerId: event.pointerId, point, x: step.x, y: step.y, moved: false, port: fromPort, ghost: null };
      group.setPointerCapture(event.pointerId);
      if (fromPort) {
        drag.ghost = s('path', { class: 'wire ghost' });
        svg.append(drag.ghost);
      }
    });
    group.addEventListener('pointermove', (event) => {
      if (!drag || drag.pointerId !== event.pointerId) return;
      const point = toLocal(event);
      const dx = point.x - drag.point.x;
      const dy = point.y - drag.point.y;
      if (!drag.moved && Math.hypot(dx, dy) < 5) return;
      drag.moved = true;
      if (drag.port) {
        drag.ghost.setAttribute('d', wirePath(step.x + NODE_W, step.y + NODE_H / 2, point.x, point.y));
        return;
      }
      step.x = Math.round(Math.min(4000, Math.max(0, drag.x + dx)));
      step.y = Math.round(Math.min(4000, Math.max(0, drag.y + dy)));
      group.setAttribute('transform', `translate(${step.x} ${step.y})`);
      redraw(step);
    });
    const finish = (event, cancelled) => {
      if (!drag || drag.pointerId !== event.pointerId) return;
      const done = drag;
      drag = null;
      pointerActive = false;
      const pending = deferred;
      deferred = null;
      done.ghost?.remove();
      if (cancelled || (handlers.current && !handlers.current())) {
        step.x = done.x;
        step.y = done.y;
        group.setAttribute('transform', `translate(${step.x} ${step.y})`);
        redraw(step);
      } else if (done.port && done.moved) {
        const target = stepAt(toLocal(event));
        if (target && target !== step) handlers.connect(step.id, target.id);
      } else if (done.moved) {
        handlers.move(step.id, step.x, step.y);
      } else {
        handlers.select(step.id);
      }
      pending?.();
    };
    group.addEventListener('lostpointercapture', (event) => finish(event, true));
    group.addEventListener('pointerup', (event) => finish(event, false));
    group.addEventListener('pointercancel', (event) => finish(event, true));
    group.addEventListener('keydown', (event) => {
      const nudge = { ArrowLeft: [-16, 0], ArrowRight: [16, 0], ArrowUp: [0, -16], ArrowDown: [0, 16] }[event.key];
      if (event.key === 'Enter' || event.key === ' ') {
        event.preventDefault();
        handlers.select(step.id);
      } else if (nudge) {
        event.preventDefault();
        step.x = Math.min(4000, Math.max(0, step.x + nudge[0]));
        step.y = Math.min(4000, Math.max(0, step.y + nudge[1]));
        group.setAttribute('transform', `translate(${step.x} ${step.y})`);
        redraw(step);
        handlers.nudge(step.id, step.x, step.y);
      }
    });
    svg.append(group);
    if (step.id === focusedId) group.focus({ preventScroll: true });
  }
}

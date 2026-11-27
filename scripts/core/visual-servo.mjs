const axes = ['exposure', 'contrast', 'temperature', 'tint', 'saturation'];
const maxPasses = 8;

function scalar(value, min, max, label) {
  if (!Number.isFinite(value) || value < min || value > max) throw new RangeError(label + ' is out of range');
  return value;
}

function interval(value, min, max, label, wrap = false) {
  if (!Array.isArray(value) || value.length !== 2) throw new TypeError(label + ' requires [min, max]');
  const low = scalar(value[0], min, max, label);
  const high = scalar(value[1], min, max, label);
  if (!wrap && low > high) throw new RangeError(label + ' requires an increasing interval');
  return [low, high];
}

function objective(targets, guards) {
  const a = scalar(targets.lab_a ?? 0, -128, 127, 'target lab_a');
  const b = scalar(targets.lab_b ?? 0, -128, 127, 'target lab_b');
  const luma = scalar(targets.luminance, 0, 1, 'target luminance');
  const [low, high] = interval(targets.contrast, 0, 1, 'target contrast');
  const maxHighlights = scalar(guards.max_highlight_clipping, 0, 1, 'max_highlight_clipping');
  const maxShadows = scalar(guards.max_shadow_clipping, 0, 1, 'max_shadow_clipping');
  // An image with no skin ROI requires an explicit null. An omitted reading never passes a guard.
  const skin = guards.skin === null ? null : {
    hue: interval(guards.skin?.hue, 0, 360, 'skin hue', true),
    saturation: interval(guards.skin?.saturation, 0, 1, 'skin saturation'),
  };
  return (input) => {
    const metrics = {
      lab_a: scalar(input?.lab_a, -128, 127, 'measured lab_a'),
      lab_b: scalar(input?.lab_b, -128, 127, 'measured lab_b'),
      luminance: scalar(input?.luminance, 0, 1, 'measured luminance'),
      contrast: scalar(input?.contrast, 0, 1, 'measured contrast'),
      highlight_clipping: scalar(input?.highlight_clipping, 0, 1, 'measured highlight_clipping'),
      shadow_clipping: scalar(input?.shadow_clipping, 0, 1, 'measured shadow_clipping'),
    };
    const violations = [];
    if (metrics.highlight_clipping > maxHighlights) violations.push('HIGHLIGHT_CLIPPING');
    if (metrics.shadow_clipping > maxShadows) violations.push('SHADOW_CLIPPING');
    if (skin) {
      const hue = scalar(input.skin_hue, 0, 360, 'measured skin hue') % 360;
      const saturation = scalar(input.skin_saturation, 0, 1, 'measured skin saturation');
      const [start, end] = skin.hue;
      const hueInside = start <= end ? (hue >= start && hue <= end) || (hue === 0 && end === 360)
        : hue >= start || hue <= end;
      if (!hueInside) violations.push('SKIN_HUE');
      if (saturation < skin.saturation[0] || saturation > skin.saturation[1]) violations.push('SKIN_SATURATION');
      Object.assign(metrics, { skin_hue: hue, skin_saturation: saturation });
    }
    const components = {
      neutral_a: ((metrics.lab_a - a) / 10) ** 2,
      neutral_b: ((metrics.lab_b - b) / 10) ** 2,
      luminance: ((metrics.luminance - luma) / 0.25) ** 2,
      contrast: (Math.max(low - metrics.contrast, metrics.contrast - high, 0) / 0.25) ** 2,
    };
    return { metrics, violations, components, loss: Object.values(components).reduce((sum, term) => sum + term, 0) };
  };
}

/**
 * Try one bounded coordinate per iteration. Measure luminance, contrast, clipping and
 * saturation as fractions; skin hue uses degrees. bounds and initial contain the same
 * subset of grade parameters in the adapter's units.
 *
 * measure(parameters) must read an isolated preview unless apply(parameters) is supplied.
 * With apply, every rejected trial is restored before another measurement or return.
 */
export async function runVisualServo({
  initial, bounds, targets, guards, measure, apply, maxIterations = maxPasses,
  initialStepFraction = 0.25, stepDecay = 0.5, tolerance = 1e-4,
} = {}) {
  if (typeof measure !== 'function' || (apply !== undefined && typeof apply !== 'function')) {
    throw new TypeError('Supply measure and an optional apply callback');
  }
  if (!Number.isInteger(maxIterations) || maxIterations < 1 || maxIterations > maxPasses) {
    throw new RangeError('maxIterations must be between 1 and ' + maxPasses);
  }
  scalar(initialStepFraction, Number.EPSILON, 1, 'initialStepFraction');
  scalar(stepDecay, Number.EPSILON, 1 - Number.EPSILON, 'stepDecay');
  scalar(tolerance, 0, Number.MAX_VALUE, 'tolerance');
  if (!bounds || !initial || !targets || !guards) throw new TypeError('Supply bounds, initial, targets and guards');
  const active = axes.filter(axis => Object.hasOwn(bounds, axis));
  if (!active.length || active.length !== Object.keys(bounds).length ||
      active.length !== Object.keys(initial).length || !active.every(axis => Object.hasOwn(initial, axis))) {
    throw new TypeError('bounds and initial must identify the same supported grade parameters');
  }
  const coordinates = active.map(axis => {
    const [min, max] = interval(bounds[axis], -Number.MAX_VALUE, Number.MAX_VALUE, axis);
    if (min === max || !Number.isFinite(max - min)) throw new RangeError('Invalid coordinate width for ' + axis);
    return { axis, min, max, step: (max - min) * initialStepFraction };
  });
  const initialPoint = Object.fromEntries(coordinates.map(({ axis, min, max }) =>
    [axis, scalar(initial[axis], min, max, 'initial ' + axis)]));
  const score = objective(targets, guards);
  const trajectory = [];
  async function evaluate(point, iteration) {
    if (apply) await apply({ ...point }, { iteration, phase: iteration ? 'trial' : 'initial' });
    return { parameters: point, ...score(await measure({ ...point }, { iteration })) };
  }

  let best = await evaluate(initialPoint, 0);
  trajectory.push({ iteration: 0, decision: best.violations.length ? 'unsafe_initial' : 'baseline', ...best });
  let iterations = 0;
  const finish = (termination, detail) => ({
    ok: best.violations.length === 0 && termination !== 'evaluation_failed',
    parameters: best.parameters, metrics: best.metrics, loss: best.loss, iterations, trajectory,
    diagnostics: { termination, ...(detail ? { detail } : {}), loss_components: best.components,
      hard_guard_violations: best.violations,
      accepted_trials: trajectory.filter(point => point.decision === 'accepted').length,
      rejected_trials: trajectory.filter(point => point.decision === 'rejected').length,
      remaining_steps: Object.fromEntries(coordinates.map(({ axis, step }) => [axis, step])) },
  });
  if (best.violations.length) return finish('initial_guard_violation');
  if (best.loss <= tolerance) return finish('target_met');

  async function restore(iteration) {
    if (!apply) return;
    try {
      await apply({ ...best.parameters }, { iteration, phase: 'rollback' });
    } catch (cause) {
      throw Object.assign(new Error('Could not restore the best verified point', { cause }),
        { code: 'VISUAL_SERVO_ROLLBACK_FAILED', best, trajectory });
    }
  }

  for (let iteration = 1; iteration <= maxIterations; iteration++) {
    iterations = iteration;
    const coordinate = coordinates[(iteration - 1) % coordinates.length];
    const { axis, min, max, step } = coordinate;
    coordinate.step *= stepDecay;
    const current = best.parameters[axis];
    const tried = new Set([current]);
    for (const direction of [1, -1]) {
      const next = Math.max(min, Math.min(max, current + direction * step));
      if (tried.has(next)) continue;
      tried.add(next);
      const parameters = { ...best.parameters, [axis]: next };
      let trial;
      try {
        trial = await evaluate(parameters, iteration);
      } catch (error) {
        trajectory.push({ iteration, axis, direction, step, parameters, decision: 'error', error: String(error.message ?? error) });
        await restore(iteration);
        return finish('evaluation_failed', String(error.message ?? error));
      }
      const improvement = best.loss - trial.loss;
      const reason = trial.violations.length ? 'hard_guard' : improvement <= Number.EPSILON ? 'no_improvement' : null;
      trajectory.push({ iteration, axis, direction, step, ...trial, improvement,
        decision: reason ? 'rejected' : 'accepted', ...(reason ? { reason } : {}) });
      if (reason) {
        await restore(iteration);
        continue;
      }
      best = trial;
      if (best.loss <= tolerance) return finish('target_met');
      break;
    }
    if (coordinates.every(item => item.step <= (item.max - item.min) * 1e-6)) return finish('step_floor');
  }
  return finish('iteration_limit');
}

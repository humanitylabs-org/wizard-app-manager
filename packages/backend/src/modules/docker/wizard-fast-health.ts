import * as yaml from 'yaml';

/**
 * Services other services wait for start them as soon as they are healthy (wizard-app-manager#1215).
 *
 * `depends_on: {x: {condition: service_healthy}}` makes Compose wait until Docker marks `x` healthy, and Docker runs
 * the first health check only one `interval` after `x` starts (Messenger's Synapse: 15 s). So every update and restart
 * kept the app's main container waiting up to a full interval after its dependency was already ready. Docker 25+
 * (API 1.44) can check more often while a container is still starting (`start_interval`, used only during
 * `start_period` and only until the first healthy check), so such a check gets `start_interval: 1s`, and a
 * `start_period` of 60 s when it had none (failed checks in that window don't count, as Docker documents).
 *
 * Only checks another service waits for, that are enabled and set no `start_interval` of their own, change. An app (or
 * an owner's user-config override, merged after this file) that sets `start_interval` keeps its choice.
 */
export const FAST_START_INTERVAL = '1s';
export const FAST_START_PERIOD = '60s';
export const START_INTERVAL_MIN_API = [1, 44] as const;

export function apiSupportsStartInterval(apiVersion: string | undefined): boolean {
  const match = /^(\d+)\.(\d+)/.exec(apiVersion ?? '');
  if (!match) return false;
  const [major, minor] = [Number(match[1]), Number(match[2])];
  return major > START_INTERVAL_MIN_API[0] || (major === START_INTERVAL_MIN_API[0] && minor >= START_INTERVAL_MIN_API[1]);
}

/** Names of the services some other service waits on with `condition: service_healthy`. */
export function awaitedHealthy(services: Record<string, unknown>): Set<string> {
  const awaited = new Set<string>();
  for (const service of Object.values(services)) {
    const dependsOn = (service as { depends_on?: unknown } | null)?.depends_on;
    if (!dependsOn || typeof dependsOn !== 'object' || Array.isArray(dependsOn)) continue;
    for (const [name, rule] of Object.entries(dependsOn as Record<string, unknown>)) {
      if ((rule as { condition?: unknown } | null)?.condition === 'service_healthy') awaited.add(name);
    }
  }
  return awaited;
}

/** The generated compose with fast start checks on each awaited health check; unchanged text otherwise. */
export function addFastStartChecks(generated: string): string {
  const doc = yaml.parseDocument(generated);
  const services = doc.get('services');
  if (!yaml.isMap(services)) return generated;
  const awaited = awaitedHealthy((services.toJSON() ?? {}) as Record<string, unknown>);
  let changed = false;
  for (const item of services.items) {
    const name = yaml.isScalar(item.key) ? String(item.key.value) : String(item.key);
    if (!awaited.has(name) || !yaml.isMap(item.value)) continue;
    const check = item.value.get('healthcheck');
    if (!yaml.isMap(check)) continue;
    const plain = check.toJSON() as { disable?: unknown; test?: unknown; start_interval?: unknown; start_period?: unknown };
    if (plain.disable === true || plain.test === undefined || plain.start_interval !== undefined) continue;
    const test = plain.test;
    if ((Array.isArray(test) && test[0] === 'NONE') || test === 'NONE') continue;
    check.set('start_interval', FAST_START_INTERVAL);
    if (plain.start_period === undefined) check.set('start_period', FAST_START_PERIOD);
    changed = true;
  }
  return changed ? doc.toString() : generated;
}

import { describe, expect, it } from 'vitest';
import * as yaml from 'yaml';
import { addFastStartChecks, apiSupportsStartInterval, awaitedHealthy } from '../wizard-fast-health';

// wizard-app-manager#1215: Messenger's main container waited for Synapse's first health check, one 15 s interval after
// Synapse started, on every update and restart.
const compose = (services: Record<string, unknown>) => yaml.stringify({ services, 'x-runtipi': { schema_version: 2 } });
const check = { test: ['CMD', 'python', '-c', 'probe'], interval: '15s', timeout: '5s', retries: 10 };

describe('fast start checks for awaited health checks (#1215)', () => {
  it('checks every second while starting a service another one waits for healthy', () => {
    const out = yaml.parse(
      addFastStartChecks(
        compose({
          messenger: { image: 'm', depends_on: { matrix: { condition: 'service_healthy' }, init: { condition: 'service_completed_successfully' } } },
          matrix: { image: 's', healthcheck: { ...check, start_period: '20m' } },
          init: { image: 'i', healthcheck: check },
        }),
      ),
    );
    expect(out.services.matrix.healthcheck).toEqual({ ...check, start_period: '20m', start_interval: '1s' });
    expect(out.services.init.healthcheck).toEqual(check);
  });

  it('gives a start period to an awaited check without one, so the fast checks apply', () => {
    const out = yaml.parse(
      addFastStartChecks(
        compose({ web: { image: 'w', depends_on: { db: { condition: 'service_healthy' } } }, db: { image: 'p', healthcheck: check } }),
      ),
    );
    expect(out.services.db.healthcheck).toMatchObject({ start_interval: '1s', start_period: '60s', interval: '15s' });
  });

  it("keeps an app's own start_interval, disabled checks, NONE tests and composes nothing waits on", () => {
    const own = compose({
      web: {
        image: 'w',
        depends_on: { a: { condition: 'service_healthy' }, b: { condition: 'service_healthy' }, c: { condition: 'service_healthy' } },
      },
      a: { image: 'a', healthcheck: { ...check, start_interval: '5s' } },
      b: { image: 'b', healthcheck: { disable: true } },
      c: { image: 'c', healthcheck: { test: ['NONE'] } },
    });
    expect(addFastStartChecks(own)).toBe(own);
    const listForm = compose({ web: { image: 'w', depends_on: ['db'] }, db: { image: 'p', healthcheck: check } });
    expect(addFastStartChecks(listForm)).toBe(listForm);
    expect(awaitedHealthy({ web: { depends_on: ['db'] }, other: null })).toEqual(new Set());
  });

  it('is used only where Docker understands start_interval (API 1.44, Docker 25)', () => {
    expect(apiSupportsStartInterval('1.57')).toBe(true);
    expect(apiSupportsStartInterval('1.44')).toBe(true);
    expect(apiSupportsStartInterval('1.43')).toBe(false);
    expect(apiSupportsStartInterval('2.0')).toBe(true);
    expect(apiSupportsStartInterval(undefined)).toBe(false);
    expect(apiSupportsStartInterval('nonsense')).toBe(false);
  });
});

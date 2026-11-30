import { beforeEach, describe, expect, it, vi } from 'vitest';
import { mock } from 'vitest-mock-extended';
import type { ConfigurationService } from '@/core/config/configuration.service';
import type { LoggerService } from '@/core/logger/logger.service';
import { QueueFactory, queueConnectWaitMs } from './queue.factory';

// WAM#1165: at boot the queue (RabbitMQ) can take minutes. The App Manager waits for it instead of exiting after
// 30 s, and it doesn't open extra connections (spending its reconnect attempts) while the first one retries.
const conn = vi.hoisted(() => {
  const handlers: Record<string, ((...a: unknown[]) => void)[]> = {};
  return {
    handlers,
    ready: false,
    on: vi.fn((event: string, cb: (...a: unknown[]) => void) => {
      handlers[event] = [...(handlers[event] || []), cb];
    }),
    emit(event: string, ...a: unknown[]) {
      for (const cb of handlers[event] || []) cb(...a);
    },
  };
});

const Connection = vi.hoisted(() =>
  vi.fn(function Connection() {
    return conn;
  }),
);

vi.mock('rabbitmq-client', () => ({ Connection }));
vi.mock('node:timers/promises', () => ({ setTimeout: vi.fn(async () => undefined) }));

describe('QueueFactory at boot', () => {
  const config = mock<ConfigurationService>();
  const logger = mock<LoggerService>();

  beforeEach(() => {
    vi.clearAllMocks();
    for (const k of Object.keys(conn.handlers)) delete conn.handlers[k];
    conn.ready = false;
    config.get.calledWith('queue').mockReturnValue({ host: 'runtipi-queue', password: 'tipi', username: 'tipi' });
  });

  it('waits 10 minutes for the queue by default, RUNTIPI_QUEUE_CONNECT_WAIT_S changes it', () => {
    expect(queueConnectWaitMs({})).toBe(600_000);
    expect(queueConnectWaitMs({ RUNTIPI_QUEUE_CONNECT_WAIT_S: '90' })).toBe(90_000);
    expect(queueConnectWaitMs({ RUNTIPI_QUEUE_CONNECT_WAIT_S: 'nope' })).toBe(600_000);
  });

  it('keeps waiting past 30 s while the queue boots, on one connection, then connects', async () => {
    const { setTimeout: nap } = await import('node:timers/promises');
    let waited = 0;
    vi.mocked(nap).mockImplementation((async (ms: number) => {
      waited += ms;
      if (waited % 10_000 === 0) conn.emit('error', new Error('getaddrinfo EAI_AGAIN runtipi-queue'));
      if (waited >= 180_000) {
        conn.ready = true;
        conn.emit('connection');
      }
    }) as never);
    const now = vi.spyOn(Date, 'now');
    now.mockImplementation(() => 1_000_000 + waited);

    const factory = new QueueFactory(logger, config);
    await factory.initializeConnection();

    expect(waited).toBeGreaterThanOrEqual(180_000);
    expect(Connection).toHaveBeenCalledTimes(1);
    expect(factory.isReady()).toBe(true);
    expect(logger.error).not.toHaveBeenCalled();
    now.mockRestore();
  });

  it('still gives up after the wait (Docker then restarts it)', async () => {
    const { setTimeout: nap } = await import('node:timers/promises');
    let waited = 0;
    vi.mocked(nap).mockImplementation((async (ms: number) => {
      waited += ms;
    }) as never);
    const now = vi.spyOn(Date, 'now');
    now.mockImplementation(() => 1_000_000 + waited);

    const factory = new QueueFactory(logger, config);
    await expect(factory.initializeConnection()).rejects.toThrow('Failed to connect to RabbitMQ within timeout period');
    expect(waited).toBeGreaterThanOrEqual(600_000);
    now.mockRestore();
  });
});

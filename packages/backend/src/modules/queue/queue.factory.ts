import { setTimeout } from 'node:timers/promises';
import { ConfigurationService } from '@/core/config/configuration.service';
import { LoggerService } from '@/core/logger/logger.service';
import { Injectable } from '@nestjs/common';
import * as Sentry from '@sentry/nestjs';
import { type } from 'arktype';
import { Connection } from 'rabbitmq-client';
import { EventPublisher } from './event.publisher';
import { type ArkTypeSchema, Queue } from './queue.entity';

/**
 * How long the App Manager waits for the queue at start before it gives up (WAM#1165). Upstream waited 30 s, so on a
 * slow boot (a 4 GB VM under load) RabbitMQ was not up yet, the App Manager exited and a failed Docker restart left it
 * stopped for hours. RUNTIPI_QUEUE_CONNECT_WAIT_S overrides the 10 minutes.
 */
export const queueConnectWaitMs = (env: NodeJS.ProcessEnv = process.env) => {
  const s = Number(env.RUNTIPI_QUEUE_CONNECT_WAIT_S);
  return Number.isFinite(s) && s > 0 ? s * 1000 : 10 * 60 * 1000;
};

@Injectable()
export class QueueFactory {
  private rabbit: Connection;
  private connectionAttempts = 0;
  private everConnected = false;
  private isInitialized = false;
  private initializationPromise: Promise<void> | null = null;

  public constructor(
    private readonly logger: LoggerService,
    private readonly config: ConfigurationService,
  ) {
    // A failure surfaces where the queues are created (createQueue awaits the same attempt), which stops the start.
    this.initializeConnection().catch(() => undefined);
  }

  public async initializeConnection() {
    // Prevent multiple simultaneous initialization attempts
    if (this.initializationPromise) {
      return this.initializationPromise;
    }

    this.initializationPromise = this.doInitialize();
    return this.initializationPromise;
  }

  private async doInitialize() {
    const { host, password, username } = this.config.get('queue');

    this.rabbit = new Connection({
      hostname: host,
      username,
      password,
      connectionTimeout: 30000,
      heartbeat: 60,
    });

    this.rabbit.on('connection', () => {
      this.connectionAttempts = 0;
      this.everConnected = true;
      this.isInitialized = true;
      this.logger.info('Connected to the queue');
    });

    this.rabbit.on('error', async (error) => {
      this.isInitialized = false;
      // WAM#1165: before the first connection the queue is usually still starting (boot). This connection keeps
      // retrying by itself (rabbitmq-client backs off up to 30 s); opening more connections would only spend the
      // 5 reconnect attempts while the queue boots.
      if (!this.everConnected) {
        this.logger.warn(`Waiting for the queue to start (${error.message})`);
        return;
      }
      this.logger.error('Queue connection error', error);
      this.reconnect(error).catch((e) => this.logger.error('Queue reconnect failed', e));
    });

    // Wait for the connection to be ready
    await this.waitForConnection();
  }

  private async waitForConnection(maxWaitTime = queueConnectWaitMs()) {
    const startTime = Date.now();

    while (!this.rabbit.ready && Date.now() - startTime < maxWaitTime) {
      await setTimeout(1000);
    }

    if (!this.rabbit.ready) {
      throw new Error('Failed to connect to RabbitMQ within timeout period');
    }
  }

  public getConnection() {
    return this.rabbit;
  }

  public isReady() {
    return this.isInitialized && this.rabbit?.ready;
  }

  // Re-establish connection to Queue with exponential backoff
  public async reconnect(error: Error) {
    if (this.connectionAttempts > 5) {
      this.logger.error('Queue connection lost, exceeded maximum reconnection attempts');
      Sentry.captureException(error, { tags: { source: 'rabbitmq' } });

      return error;
    }

    this.connectionAttempts++;
    this.logger.warn(`Queue connection lost, attempting to reconnect... (attempt ${this.connectionAttempts}/5)`);

    const timeout = 2 ** this.connectionAttempts * 1000;
    await setTimeout(timeout);

    // Reset the initialization promise to allow re-initialization
    this.initializationPromise = null;
    this.isInitialized = false;

    await this.initializeConnection();
  }

  public async createQueue<T extends ArkTypeSchema>(params: {
    queueName: string;
    workers?: number;
    eventSchema: T;
    timeout?: number;
    /** Commands (by `command` field) that get `longTimeout` instead of `timeout` (WAM#711). */
    longCommands?: readonly string[];
    longTimeout?: number;
  }) {
    // Ensure connection is ready before creating queue
    if (!this.isReady()) {
      this.logger.warn('Queue connection not ready, waiting for initialization...');
      await this.initializeConnection();
    }

    const publisher = new EventPublisher(this.rabbit, this.logger, params.queueName);
    const resultSchema = type({ success: 'boolean', message: 'string' });
    publisher.initialize();

    const { queueName, workers = 3, eventSchema, timeout, longCommands = [], longTimeout } = params;

    // maxAttempts 1: rabbitmq-client re-publishes the SAME command on any error, RPC_TIMEOUT included, so a slow
    // update used to run up to 3 times back to back while the caller had already recorded it as failed (WAM#711).
    const rpcClient = this.rabbit.createRPCClient({
      timeout,
      confirm: true,
      maxAttempts: 1,
      queues: [{ autoDelete: false, durable: true, queue: queueName }],
    });
    const longRpcClient =
      longCommands.length && longTimeout && longTimeout !== timeout
        ? this.rabbit.createRPCClient({
            timeout: longTimeout,
            confirm: true,
            maxAttempts: 1,
            queues: [{ autoDelete: false, durable: true, queue: queueName }],
          })
        : rpcClient;

    return new Queue(this.rabbit, rpcClient, publisher, queueName, workers, eventSchema, resultSchema, this.logger, {
      client: longRpcClient,
      commands: longCommands,
    });
  }
}

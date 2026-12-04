import crypto from 'node:crypto';
import os from 'node:os';
import { Worker } from 'node:worker_threads';

// Wizard (#1215, third round): the digests of a big file's pages are computed on worker threads, so a box's other CPUs
// share the work while an app is stopped for its pre-update backup (on the main thread alone, digesting a changed
// database took seconds per GB). Each digest is the first `digestBytes` of a page's SHA-256, as before. Any worker
// failure falls back to computing on the main thread, so a backup never depends on workers.

const WORKER_SOURCE = `
const { parentPort } = require('node:worker_threads');
const crypto = require('node:crypto');
parentPort.on('message', ({ id, buffer, length, block, digestBytes }) => {
  try {
    const data = Buffer.from(buffer, 0, length);
    const out = new Uint8Array(Math.ceil(length / block) * digestBytes);
    for (let at = 0, i = 0; at < length; at += block, i += 1) {
      const page = data.subarray(at, Math.min(at + block, length));
      const digest = crypto.hash ? crypto.hash('sha256', page, 'buffer') : crypto.createHash('sha256').update(page).digest();
      out.set(digest.subarray(0, digestBytes), i * digestBytes);
    }
    parentPort.postMessage({ id, digests: out }, [out.buffer]);
  } catch (error) {
    parentPort.postMessage({ id, error: String(error) });
  }
});
`;

const oneShot = (crypto as { hash?: (algorithm: string, data: Buffer, encoding: 'buffer') => Buffer }).hash;

/** The first `digestBytes` of the SHA-256 of each `block`-sized page of `data`, one after the other, on this thread. */
export const pageDigests = (data: Buffer, block: number, digestBytes: number): Buffer => {
  const out = Buffer.allocUnsafe(Math.ceil(data.length / block) * digestBytes);
  for (let at = 0, i = 0; at < data.length; at += block, i += 1) {
    const page = data.subarray(at, Math.min(at + block, data.length));
    const digest = oneShot ? oneShot('sha256', page, 'buffer') : crypto.createHash('sha256').update(page).digest();
    digest.copy(out, i * digestBytes, 0, digestBytes);
  }
  return out;
};

type Pending = { resolve: (digests: Buffer) => void; reject: (error: Error) => void };

class DigestPool {
  private workers: Worker[] = [];
  private pending = new Map<number, Pending>();
  private next = 0;
  private turn = 0;
  private broken = false;

  private start(): Worker[] {
    if (this.workers.length || this.broken) return this.workers;
    const count = Math.max(1, Math.min(4, (os.availableParallelism?.() ?? os.cpus().length) || 1));
    try {
      for (let i = 0; i < count; i += 1) {
        const worker = new Worker(WORKER_SOURCE, { eval: true });
        worker.unref();
        worker.on('message', ({ id, digests, error }: { id: number; digests?: Uint8Array; error?: string }) => {
          const waiting = this.pending.get(id);
          if (!waiting) return;
          this.pending.delete(id);
          // Idle workers never keep the process alive.
          if (this.pending.size === 0) for (const each of this.workers) each.unref();
          if (digests) waiting.resolve(Buffer.from(digests.buffer, digests.byteOffset, digests.byteLength));
          else waiting.reject(new Error(error ?? 'digest worker failed'));
        });
        worker.on('error', () => this.stop());
        worker.on('exit', () => this.stop());
        this.workers.push(worker);
      }
    } catch {
      this.stop();
    }
    return this.workers;
  }

  // A worker that fails or exits ends the pool; what it still had to do is redone on the main thread.
  private stop() {
    this.broken = true;
    const workers = this.workers;
    this.workers = [];
    for (const worker of workers) void worker.terminate().catch(() => undefined);
    const pending = [...this.pending.values()];
    this.pending.clear();
    for (const waiting of pending) waiting.reject(new Error('digest workers stopped'));
  }

  /** Digests of `length` bytes of `buffer` (backed by a SharedArrayBuffer, so the worker reads it in place). */
  public async digests(buffer: Buffer, length: number, block: number, digestBytes: number): Promise<Buffer> {
    const local = () => pageDigests(buffer.subarray(0, length), block, digestBytes);
    if (!(buffer.buffer instanceof SharedArrayBuffer)) return local();
    const workers = this.start();
    const worker = workers[this.turn++ % Math.max(workers.length, 1)];
    if (!worker) return local();
    const id = this.next++;
    try {
      return await new Promise<Buffer>((resolve, reject) => {
        this.pending.set(id, { resolve, reject });
        worker.ref();
        worker.postMessage({ id, buffer: buffer.buffer, length, block, digestBytes });
      });
    } catch {
      return local();
    }
  }
}

export const digestPool = new DigestPool();

/** A chunk buffer worker threads can read without a copy. */
export const sharedChunk = (bytes: number): Buffer => Buffer.from(new SharedArrayBuffer(bytes));

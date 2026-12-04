import crypto from 'node:crypto';
import { describe, expect, it } from 'vitest';
import { digestPool, pageDigests, sharedChunk } from '../backup-archive';

describe('page digests (wizard-app-manager#1215)', () => {
  it('worker threads give the same page digests as the main thread', async () => {
    const chunk = sharedChunk(1024 * 1024);
    crypto.randomFillSync(chunk);
    const length = 1024 * 1024 - 1000; // a short last page too
    const local = pageDigests(chunk.subarray(0, length), 8192, 16);
    const fromWorkers = await Promise.all([1, 2, 3].map(() => digestPool.digests(chunk, length, 8192, 16)));

    expect(local.length).toBe(Math.ceil(length / 8192) * 16);
    expect(local.subarray(0, 16)).toEqual(crypto.createHash('sha256').update(chunk.subarray(0, 8192)).digest().subarray(0, 16));
    for (const digests of fromWorkers) expect(digests.equals(local)).toBe(true);
  });

  it('a buffer workers cannot share is digested on the main thread', async () => {
    const plain = crypto.randomBytes(20_000);
    expect((await digestPool.digests(plain, plain.length, 8192, 16)).equals(pageDigests(plain, 8192, 16))).toBe(true);
  });
});

import crypto from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { Worker } from 'node:worker_threads';
import { pLimit } from '@/common/helpers/file-helpers';
import type { ArchiveEntry } from '@/core/archive/archive.service';
import type { FilesystemService } from '@/core/filesystem/filesystem.service';
import type { LoggerService } from '@/core/logger/logger.service';

export const migrationMetadataFilename = 'runtipi-migrations.json';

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

// Wizard (#1074): a copy of an app's data made while the app still ran. `files` maps each copied file's source path
// to where its copy is and the exact stats the source had while it was copied. `counts` (#1215) says what the last
// copy that used it did, for the update's log.
// A copy without `stats` (#1215) was of a file that kept changing: it is only a base the stopped copy brings up to date.
// `blocks` (#1215) holds a digest of each SYNC_BLOCK_BYTES block of a big file's copy, so bringing it up to date reads
// only the source, never the copy.
// `inodes` (#1215) finds a big file's copy again after the app renamed it (Postgres renames used WAL segments for reuse).
// `root` (#1215, third round) is the folder the warm copy was made in: the stopped copy takes it over whole.
// `folders` (#1215, third round) holds each folder the first warm pass copied whole, with its exact stats and entries
// then. A folder whose stats are still the same (no entry added, removed or renamed since) is not listed again.
export type WarmCopy = {
  files: Map<string, WarmFile>;
  counts?: CopyCounts;
  inodes?: Map<string, string>;
  root?: string;
  folders?: Map<string, WarmFolder>;
};
type WarmFolder = { stats: ExactStats; entries: { name: string; folder: boolean }[] };
type WarmFile = { copy: string; stats?: ExactStats; blocks?: Buffer; inode?: string };
const inodeKey = (stats: { dev: bigint; ino: bigint }) => `${stats.dev}:${stats.ino}`;
export type CopyCounts = { kept: number; synced: number; copied: number; bytesWritten: number; slowest: SlowFile[] };
type SlowFile = { file: string; ms: number; size: number };
const noCounts = (): CopyCounts => ({ kept: 0, synced: 0, copied: 0, bytesWritten: 0, slowest: [] });
// The update's log names the few files that took longest to copy (#1215: where an app's stopped time goes).
const noteSlow = (counts: CopyCounts | undefined, file: string, started: number, size: bigint) => {
  if (!counts) return;
  const ms = Date.now() - started;
  if (ms < 200) return;
  counts.slowest.push({ file, ms, size: Number(size) });
  counts.slowest.sort((a, b) => b.ms - a.ms);
  counts.slowest.length = Math.min(counts.slowest.length, 5);
};
type ExactStats = { dev: bigint; ino: bigint; size: bigint; mtimeNs: bigint; ctimeNs: bigint };
// A file changed within this long before the warm copy started may change again within the same timestamp tick
// without its times moving (a live database): such a file is always copied again while the app is stopped.
const WARM_SETTLED_NS = 2_000_000_000n;
// Wizard (#1215): the warm copy is repeated (at most WARM_PASSES times) while a pass takes longer than this.
const WARM_PASSES = 3;
const WARM_REPEAT_AFTER_MS = 5_000;
// Wizard (#1215): how many files of a folder are copied at once (the copy used to take one file at a time, ~1 ms each).
const COPY_FILES_AT_ONCE = 16;
// Wizard (#1215, second round): a file of at least SYNC_MIN_BYTES that changed since its earlier copy (a live database:
// Postgres tables, SQLite files) is brought up to date in place, block by block, instead of copied again in full: a
// shutdown checkpoint touches pages all over a table file, so a full copy re-read and re-wrote gigabytes while the app
// was stopped. Blocks are a database page (8 KiB); each is known by the first DIGEST_BYTES of its SHA-256.
const SYNC_MIN_BYTES = 1024 * 1024;
const SYNC_READ_BYTES = 1024 * 1024;
const SYNC_BLOCK_BYTES = 8 * 1024;
const DIGEST_BYTES = 16;
// Wizard (#1215): the synchronous walk lets other work run after this many entries.
const YIELD_EVERY = 256;
// Wizard (#1215, third round): big files brought up to date at once while the stopped copy walks on, and how many may
// wait (each holds its source file open) before the walk waits for them.
const BIG_FILES_AT_ONCE = 4;
const BIG_FILES_WAITING = 64;
const readAt = (fd: number, buffer: Buffer, offset: number, length: number, position: number) =>
  new Promise<number>((resolve, reject) =>
    fs.read(fd, buffer, offset, length, position, (error, bytesRead) => (error ? reject(error) : resolve(bytesRead))),
  );
// Wizard (#1215, third round): fill `buffer` from `position` (a short read mid-file would shift every later block).
const fillAt = async (fd: number, buffer: Buffer, position: number) => {
  let filled = 0;
  while (filled < buffer.length) {
    const read = await readAt(fd, buffer, filled, buffer.length - filled, position + filled);
    if (read === 0) break;
    filled += read;
  }
  return filled;
};
// Wizard (#1215, third round): a short run of changed pages (a database page here and there) is written right away:
// thousands of scattered 8 KiB writes, each waiting on the thread pool, took a second per file while the app was
// stopped. Long runs (a new file's whole chunks) still go through the thread pool, so the API is never held up.
const SHORT_WRITE_BYTES = 64 * 1024;
const writeRun = async (target: fs.promises.FileHandle, chunk: Buffer, from: number, length: number, position: number) =>
  length <= SHORT_WRITE_BYTES
    ? fs.writeSync(target.fd, chunk, from, length, position)
    : (await target.write(chunk, from, length, position)).bytesWritten;
// A read started ahead fails where it is waited for, never as an unhandled rejection in between.
const ahead = <T>(promise: Promise<T>): Promise<T> => {
  promise.catch(() => undefined);
  return promise;
};
type Limit = ReturnType<typeof pLimit>;
const exactStats = (stats: fs.BigIntStats): ExactStats => ({
  dev: stats.dev,
  ino: stats.ino,
  size: stats.size,
  mtimeNs: stats.mtimeNs,
  ctimeNs: stats.ctimeNs,
});
const sameStats = (a: ExactStats, b: ExactStats) =>
  a.dev === b.dev && a.ino === b.ino && a.size === b.size && a.mtimeNs === b.mtimeNs && a.ctimeNs === b.ctimeNs;
type WarmMode = { record: WarmCopy; settledBefore: bigint; first?: boolean } | { reuse: WarmCopy };
// Wizard (wizard-messenger#563): a folder inside the copied data that holds a regular file with this name is a cache the
// app can rebuild (downloaded media copies, generated thumbnails). It is left out of the backup, so an update does not
// walk it while the app is stopped. The copied folder itself is never left out, and no app has the file until it opts in.
export const NO_BACKUP_MARKER = '.wizard-no-backup';

export class BackupArchive {
  constructor(
    private readonly filesystem: FilesystemService,
    private readonly logger: LoggerService,
  ) {}

  public validateRestoreArchiveEntries(entries: ArchiveEntry[]) {
    const entryPaths = new Map<string, string>();

    for (const entry of entries) {
      if (entry.type !== '-' && entry.type !== 'd' && entry.type !== 'l') {
        throw new Error('Backup contains unsupported file types');
      }

      const entryPath = this.normalizeArchiveEntryPath(entry.path);

      if (entryPaths.has(entryPath)) {
        throw new Error('Backup contains duplicate file paths');
      }
      entryPaths.set(entryPath, entry.type);

      if (entryPath === '.') {
        if (entry.type !== 'd') {
          throw new Error('Backup contains unsupported file types');
        }
        continue;
      }

      const rootName = entryPath.split('/')[0];

      const isMetadata = entryPath === migrationMetadataFilename && entry.type === '-';
      // Wizard: app-source holds the installed pin's source/build context (BackupManager), never links.
      const isSourceEntry = rootName === 'app-source';
      const isAppEntry = rootName === 'app-data' || rootName === 'app' || rootName === 'user-config' || isSourceEntry;
      if ((!isMetadata && !isAppEntry) || (isSourceEntry && entry.type === 'l')) {
        throw new Error('Backup contains unsupported file types');
      }
      if (isAppEntry && entryPath === rootName && entry.type !== 'd') {
        throw new Error('Backup contains unsupported file types');
      }
    }

    for (const entryPath of entryPaths.keys()) {
      let parent = path.posix.dirname(entryPath);

      while (parent !== '.') {
        const parentType = entryPaths.get(parent);
        if (parentType && parentType !== 'd') {
          throw new Error('Backup contains unsupported file types');
        }
        parent = path.posix.dirname(parent);
      }
    }
  }

  private normalizeArchiveEntryPath(entryPath: string) {
    if (path.posix.isAbsolute(entryPath)) {
      throw new Error('Backup contains unsupported file types');
    }

    const normalizedPath = path.posix.normalize(entryPath.replace(/^(\.\/)+/, '')).replace(/\/+$/, '') || '.';

    if (normalizedPath === '..' || normalizedPath.startsWith('../')) {
      throw new Error('Backup contains unsupported file types');
    }

    return normalizedPath;
  }

  public async validateRestoreDirectory(
    directory: string,
    options: { allowSymlinks: boolean; optional?: boolean; rejectHardLinks?: boolean },
    runFsOperation = pLimit(16),
  ) {
    const directoryStats = await runFsOperation(() => fs.promises.lstat(directory)).catch((error: NodeJS.ErrnoException) => {
      if (options.optional && error.code === 'ENOENT') {
        return null;
      }

      throw error;
    });

    if (!directoryStats) {
      return;
    }

    if (!directoryStats.isDirectory()) {
      throw new Error('Backup contains unsupported file types');
    }

    const entries = await runFsOperation(() => fs.promises.readdir(directory, { withFileTypes: true }));
    let nextEntryIndex = 0;

    const workers = Array.from({ length: Math.min(16, entries.length) }, async () => {
      while (nextEntryIndex < entries.length) {
        const entry = entries[nextEntryIndex];
        nextEntryIndex += 1;

        if (!entry) {
          continue;
        }

        const entryPath = path.join(directory, entry.name);

        if (entry.isSymbolicLink()) {
          if (!options.allowSymlinks) {
            throw new Error('Backup contains unsupported file types');
          }

          continue;
        }

        if (entry.isDirectory()) {
          await this.validateRestoreDirectory(entryPath, options, runFsOperation);
          continue;
        }

        if (entry.isFile()) {
          if (options.rejectHardLinks) {
            const stats = await runFsOperation(() => fs.promises.lstat(entryPath));

            if (stats.nlink > 1) {
              throw new Error('Backup contains unsupported file types');
            }
          }

          continue;
        }

        throw new Error('Backup contains unsupported file types');
      }
    });

    await Promise.all(workers);
  }

  // Wizard (#1074): copy `source` into `destination` while the app still runs. Only plain files with one name that
  // did not change while (or shortly before) they were copied are recorded; anything else is left for the stopped
  // copy. Best effort: any failure leaves no warm copy, and the stopped copy then takes everything as before.
  public async prestageBackupDirectory(source: string, destination: string, filter?: fs.CopyOptions['filter']): Promise<WarmCopy | undefined> {
    if (process.platform !== 'linux') return undefined;
    const warm: WarmCopy = { files: new Map(), root: destination };
    try {
      // Wizard (#1215): a pass that took long left time for a live app to change files; the next pass (still running)
      // copies only those, so the stopped copy is left with what changed in the last few seconds.
      for (let pass = 1; pass <= WARM_PASSES; pass++) {
        const started = Date.now();
        const settledBefore = BigInt(started) * 1_000_000n - WARM_SETTLED_NS;
        warm.counts = noCounts();
        await this.copySourceToQuarantine(source, destination, filter, source, false, undefined, { record: warm, settledBefore, first: pass === 1 });
        const took = Date.now() - started;
        this.logger.info(`Backup copy ahead, pass ${pass}: ${took / 1000} s, ${this.describeCounts(warm.counts)}`);
        if (took < WARM_REPEAT_AFTER_MS) break;
      }
      return warm;
    } catch (error) {
      this.logger.warn('The app data could not be copied ahead while the app runs; it is copied while stopped:', error);
      await fs.promises.rm(destination, { recursive: true, force: true }).catch(() => undefined);
      return undefined;
    }
  }

  public async stageBackupDirectory(
    source: string,
    destination: string,
    name: string,
    filter?: fs.CopyOptions['filter'],
    // Wizard (#1074): `warm` files whose source is unchanged are moved into place instead of copied; `move` moves the
    // checked quarantine into place instead of copying it a second time.
    // `checkLater` (#1215, third round): the caller checks the copy itself once the app runs again (BackupManager
    // checks every backup folder before it archives), so the app is not kept stopped for this check.
    options?: { warm?: WarmCopy; move?: boolean; checkLater?: boolean },
  ) {
    const quarantine = path.join(path.dirname(destination), '.backup-quarantine', path.basename(destination));
    const started = Date.now();
    let linksDone = started;
    let copyDone = started;
    let inPlace = false;
    try {
      // Wizard (#1215, third round): the warm copy becomes the copy, whole, and is brought up to date where it is.
      // Moving each of Messenger's ~22,000 files into a new folder one by one, and checking hard links up front, kept
      // it stopped for seconds of work that does not depend on what changed.
      inPlace = options?.warm && options.move ? this.takeOverWarmCopy(options.warm, quarantine) : false;
      if (inPlace && options?.warm) {
        options.warm.counts = noCounts();
        linksDone = Date.now();
        await this.refreshWarmCopy(source, quarantine, filter, options.warm);
      } else {
        // Wizard: hard links whose every name lives inside this folder (a uv/pip cache, a lock file) are the app's own
        // data and are copied as plain files. A file also linked from outside the folder is still refused.
        const internalLinks = await this.internalHardLinks(source, filter, quarantine);
        const warm = options?.warm ? { reuse: options.warm } : undefined;
        if (options?.warm) options.warm.counts = noCounts();
        linksDone = Date.now();
        await this.copySourceToQuarantine(source, quarantine, filter, source, false, internalLinks, warm);
      }
      copyDone = Date.now();
    } catch (error) {
      this.logger.error(`Error copying ${name} to backup quarantine:`, error);
      throw new Error(`Failed to copy ${name} for backup`, { cause: error });
    }

    const quarantineStats = await fs.promises.lstat(quarantine);
    if (!quarantineStats.isDirectory()) {
      throw new Error('Backup contains unsupported file types');
    }

    // A copy brought up to date in place holds only what refreshWarmCopy made itself (plain files with one name, folders
    // and links); its check is left to the caller like `checkLater`'s (BackupManager checks before it archives).
    if (!options?.checkLater && !inPlace) await this.validateRestoreDirectory(quarantine, { allowSymlinks: true, rejectHardLinks: true });
    if (options?.warm?.counts) {
      // Wizard (#1215): where the stopped time of an update's backup goes, in the update's log.
      const s = (from: number, to: number) => `${(to - from) / 1000} s`;
      this.logger.info(
        `Backup copy of ${name} while stopped: links ${s(started, linksDone)}, copy ${s(linksDone, copyDone)}, check ${s(copyDone, Date.now())}; ${this.describeCounts(options.warm.counts)}`,
      );
    }

    const moved = options?.move
      ? await fs.promises.rename(quarantine, destination).then(
          () => true,
          () => false,
        )
      : false;
    const copiedToArchive = moved || (await this.filesystem.copyDirectory(quarantine, destination, { dereference: false, verbatimSymlinks: true }));
    if (!copiedToArchive) {
      throw new Error(`Failed to copy ${name} for backup`);
    }

    if (!(await this.filesystem.removeDirectory(path.dirname(quarantine)))) {
      throw new Error('Failed to remove backup quarantine');
    }
  }

  // Wizard: every hard-linked file under `root` whose names all sit under `root`, keyed by device and inode, with its
  // link count. Symlinks are never followed, so a link can only count names really inside the folder.
  // wizard-app-manager#1039: app data can change during the walk (private agents), so on Linux each folder is opened
  // with O_NOFOLLOW and read through its own handle, like the copy: a folder swapped for a symlink is never entered.
  // The copy filter is asked before anything is read, so a cancel stops the walk at the next entry.
  private async internalHardLinks(root: string, filter?: fs.CopyOptions['filter'], destination = root): Promise<Map<string, number>> {
    const found = new Map<string, { nlink: number; seen: number }>();
    const count = (stats: fs.Stats | null) => {
      if (!stats?.isFile() || stats.nlink < 2) return;
      const key = `${stats.dev}:${stats.ino}`;
      const known = found.get(key);
      if (known) known.seen += 1;
      else found.set(key, { nlink: stats.nlink, seen: 1 });
    };
    const linux = process.platform === 'linux';
    const openFlags = fs.constants.O_RDONLY | fs.constants.O_NOFOLLOW | fs.constants.O_NONBLOCK | (fs.constants.O_DIRECTORY ?? 0);

    // `directory` is where to read; `filterSource`/`filterDestination` are the paths the copy filter sees. The filter is
    // asked first so a cancel (it throws) stops the walk before anything is read. A folder it excludes (the app's own
    // `backups`) is still walked, never copied: a live file hard-linked with a copy in there has all its names inside.
    const walk = async (directory: string, filterSource: string, filterDestination: string): Promise<void> => {
      if (filter) await filter(filterSource, filterDestination);
      await this.yieldNow();

      // Anything unreadable here is left for the copy itself to report; this walk only finds links it can prove inside.
      // Wizard (#1215): synchronous metadata calls, as in the copy (copySourceToQuarantine).
      const attempt = <T>(call: () => T): T | null => {
        try {
          return call();
        } catch {
          return null;
        }
      };
      let fd: number | null = null;
      let readFrom = directory;
      if (linux) {
        fd = attempt(() => fs.openSync(directory, openFlags));
        if (fd === null) return;
        readFrom = `/proc/self/fd/${fd}`;
      }
      try {
        const stats = fd !== null ? attempt(() => fs.fstatSync(fd as number)) : attempt(() => fs.lstatSync(directory));
        if (!stats?.isDirectory()) return;
        // A folder left out of the backup is not counted either: a file also linked from in there counts as linked from outside.
        if (filterSource !== root && this.leftOut(readFrom)) return;

        const entries = attempt(() => fs.readdirSync(readFrom, { withFileTypes: true })) ?? [];
        const files: string[] = [];
        for (const entry of entries) {
          const childSource = path.join(filterSource, entry.name);
          const childDestination = path.join(filterDestination, entry.name);
          if (entry.isDirectory()) {
            // One folder at a time keeps a single open handle per depth.
            await walk(path.join(readFrom, entry.name), childSource, childDestination);
            continue;
          }
          if (!entry.isFile()) continue;
          if (filter) await filter(childSource, childDestination);
          files.push(path.join(readFrom, entry.name));
        }
        for (const file of files) {
          count(attempt(() => fs.lstatSync(file)));
          await this.yieldNow();
        }
      } finally {
        if (fd !== null) attempt(() => fs.closeSync(fd as number));
      }
    };
    await walk(root, root, destination);

    const internal = new Map<string, number>();
    for (const [key, { nlink, seen }] of found) {
      if (seen === nlink) internal.set(key, nlink);
    }
    return internal;
  }

  // A file with more than one name is copied only when the walk found all of its names inside the folder and its link
  // count has not changed since.
  private internalHardLink(stats: { dev: number; ino: number; nlink: number }, internalLinks?: Map<string, number>): boolean {
    return internalLinks?.get(`${stats.dev}:${stats.ino}`) === stats.nlink;
  }

  private async copySourceToQuarantine(
    source: string,
    destination: string,
    filter?: fs.CopyOptions['filter'],
    filterSource = source,
    child = false,
    internalLinks?: Map<string, number>,
    warm?: WarmMode,
    // Wizard (#1215): files of one folder are copied several at a time through `limit` (shared by the whole walk);
    // folders are walked one after another, so a folder never holds a slot while it waits for its own files.
    limit?: Limit,
    leaf = false,
  ): Promise<void> {
    if (process.platform !== 'linux') {
      await this.copySourceToQuarantineOutsideLinux(source, destination, filter, filterSource, internalLinks);
      return;
    }

    if (filter && !(await filter(filterSource, destination))) {
      return;
    }
    await this.yieldNow();

    // Wizard (#1215, second round): metadata calls (open, stat, rename, mkdir, readdir, chmod, close) are made
    // synchronously. Each async call cost ~1 ms on a 2-CPU box (thread pool hop plus a promise), so walking Messenger's
    // ~40,000 files and folders kept it stopped for half a minute even when no file had changed; a synchronous call
    // costs microseconds. Copies of file contents stay asynchronous, and the walk yields regularly (yieldNow).
    const openFlags = fs.constants.O_RDONLY | fs.constants.O_NOFOLLOW | fs.constants.O_NONBLOCK;
    let sourceFd: number;

    try {
      sourceFd = fs.openSync(source, openFlags);
    } catch (error) {
      const code = (error as NodeJS.ErrnoException).code;
      // Wizard: a live Unix socket (e.g. an agent gateway socket) can't be opened or restored; it is runtime state, not data.
      if (code === 'ENXIO' && this.socketOrGone(source)) {
        return;
      }
      // Wizard (wizard-app-manager#971): an entry deleted after its folder was listed (a running agent's SQLite journal,
      // a temp file) is no longer data. Skipping it keeps one live writer from failing the whole backup, and with it
      // the app's update. The top folder itself missing still fails.
      if (code === 'ENOENT' && child) {
        return;
      }
      if (code !== 'ELOOP') {
        throw error;
      }
      // A symlink is made again by the stopped copy; a warm pass making it would collide with its own earlier pass (#1215).
      if (warm && 'record' in warm) return;

      let target: string;
      try {
        target = fs.readlinkSync(source);
      } catch (linkError) {
        if ((linkError as NodeJS.ErrnoException).code === 'ENOENT' && child) {
          return;
        }
        throw linkError;
      }
      if (!child) fs.mkdirSync(path.dirname(destination), { recursive: true });
      fs.symlinkSync(target, destination);
      return;
    }

    try {
      // Wizard (#1215): one exact stat serves the type, link count and warm-copy checks of every file.
      const stats = fs.fstatSync(sourceFd, { bigint: true });
      const sourceHandlePath = `/proc/self/fd/${sourceFd}`;

      if (stats.isFile()) {
        if (warm && 'record' in warm) {
          // The warm copy (app still running) only takes files with one name; the stopped copy checks links as always.
          if (stats.nlink > 1n) return;
          const before = exactStats(stats);
          const known = warm.record.files.get(filterSource);
          const counts = warm.record.counts ?? noCounts();
          // A later pass keeps a file whose copy is still exact and copies only what changed since (#1215).
          if (known?.stats && sameStats(known.stats, before)) {
            counts.kept += 1;
            return;
          }
          warm.record.files.delete(filterSource);
          let blocks: Buffer | undefined;
          const fileStarted = Date.now();
          try {
            // A big file copied by an earlier pass is brought up to date in place (#1215), also under a new name.
            if (stats.size >= SYNC_MIN_BYTES) {
              const mode = Number(stats.mode & 0o7777n);
              const base = known?.blocks ? known : this.takeRenamed(warm.record, stats, destination, child);
              const synced = await this.syncFileFromHandle(sourceFd, destination, mode, child || base !== undefined, base?.blocks);
              blocks = synced.blocks;
              counts.bytesWritten += synced.written;
              if (base?.blocks) counts.synced += 1;
              else counts.copied += 1;
            } else {
              await this.copyFileFromHandle(sourceHandlePath, destination, child);
              counts.copied += 1;
              counts.bytesWritten += Number(stats.size);
            }
          } catch (error) {
            // A full disk ends the warm copy: prestageBackupDirectory then removes it all, leaving the space to the
            // stopped copy (Codex P2).
            const code = (error as NodeJS.ErrnoException).code;
            if (code === 'ENOSPC' || code === 'EDQUOT') throw error;
            // Best effort per file (#1215): whatever this pass could not copy (a file turned into a folder since the
            // last pass, a vanished file) is left for the stopped copy, which takes everything not recorded. A partial
            // copy is removed so it holds no space.
            try {
              fs.unlinkSync(destination);
            } catch {}
            return;
          }
          noteSlow(counts, filterSource, fileStarted, stats.size);
          const after = exactStats(fs.fstatSync(sourceFd, { bigint: true }));
          if (sameStats(before, after) && after.ctimeNs < warm.settledBefore && after.mtimeNs < warm.settledBefore) {
            warm.record.files.set(filterSource, { copy: destination, stats: after, blocks, inode: blocks && inodeKey(after) });
          } else if (blocks) {
            // Still changing (a live database): not an exact copy, but the base the next pass or the stopped copy updates.
            warm.record.files.set(filterSource, { copy: destination, blocks, inode: inodeKey(after) });
          }
          if (blocks) (warm.record.inodes ??= new Map()).set(inodeKey(after), filterSource);
          return;
        }

        if (stats.nlink > 1n && !this.internalHardLink(fs.fstatSync(sourceFd), internalLinks)) {
          throw new Error('Backup contains unsupported file types');
        }

        const fileStarted = Date.now();
        const counts = warm && 'reuse' in warm ? warm.reuse.counts : undefined;
        if (warm && 'reuse' in warm && (await this.reuseWarmFile(warm.reuse, filterSource, stats, destination, child, sourceFd))) {
          noteSlow(counts, filterSource, fileStarted, stats.size);
          return;
        }

        await this.copyFileFromHandle(sourceHandlePath, destination, child);
        if (counts) {
          counts.copied += 1;
          counts.bytesWritten += Number(stats.size);
          noteSlow(counts, filterSource, fileStarted, stats.size);
        }
        return;
      }
      if (!stats.isDirectory()) {
        if (warm && 'record' in warm) return;
        throw new Error('Backup contains unsupported file types');
      }
      if (child && this.leftOut(sourceHandlePath)) return;

      if (warm && 'record' in warm) {
        // A folder that was a file in the last pass can't be made here; the stopped copy takes it (#1215).
        try {
          fs.mkdirSync(destination, { recursive: true });
        } catch {
          return;
        }
      } else {
        fs.mkdirSync(destination, { recursive: true });
      }
      const files: fs.Dirent[] = [];
      const folders: fs.Dirent[] = [];
      for (const entry of fs.readdirSync(sourceHandlePath, { withFileTypes: true })) {
        // Wizard: sockets are runtime state; skip them by their directory entry type so one unlinked mid-walk can't fail the backup.
        if (entry.isSocket()) {
          continue;
        }
        (entry.isDirectory() ? folders : files).push(entry);
      }
      // A walk's first folder (or a "file" that turned out to be a folder) gets its own limit, so no slot ever waits on itself.
      const run = limit && !leaf ? limit : pLimit(COPY_FILES_AT_ONCE);
      const copyEntry = (entry: fs.Dirent, isLeaf: boolean) =>
        this.copySourceToQuarantine(
          path.join(sourceHandlePath, entry.name),
          path.join(destination, entry.name),
          filter,
          path.join(filterSource, entry.name),
          true,
          internalLinks,
          warm,
          run,
          isLeaf,
        );
      const copied = await Promise.allSettled(files.map((entry) => run(() => copyEntry(entry, true))));
      const failed = copied.find((result): result is PromiseRejectedResult => result.status === 'rejected');
      if (failed) throw failed.reason;
      for (const entry of folders) {
        await copyEntry(entry, false);
      }
      // Wizard: keep a folder's own mode (e.g. an app's 0700 private folder), as `cp -r` did before 4.11.
      fs.chmodSync(destination, Number(stats.mode & 0o7777n));
      if (warm && 'record' in warm) this.noteWarmFolder(warm, filterSource, sourceFd, stats, [...files, ...folders]);
    } finally {
      try {
        fs.closeSync(sourceFd);
      } catch (error) {
        this.logger.warn(`Failed to close backup file ${source}`, error);
      }
    }
  }

  // Wizard (#1215): the walk's synchronous calls give other work (the API, a cancel) a turn every YIELD_EVERY entries.
  private walked = 0;
  private async yieldNow(): Promise<void> {
    this.walked += 1;
    if (this.walked % YIELD_EVERY === 0) await new Promise<void>((resolve) => setImmediate(resolve));
  }

  // Wizard (#1074): move the warm copy of this file into place when the source has exactly the stats it had while it was
  // copied (same inode, size, modification and change time). #1215: a big file that changed since (a database the app
  // wrote, or checkpointed while it stopped) has its warm copy moved into place and brought up to date block by block.
  // Anything else, or a failed move, means copy it again.
  private async reuseWarmFile(
    warm: WarmCopy,
    filterSource: string,
    stats: fs.BigIntStats,
    destination: string,
    parentExists: boolean,
    sourceFd: number,
  ): Promise<boolean> {
    let hit = warm.files.get(filterSource);
    if (hit) {
      warm.files.delete(filterSource);
    } else if (stats.size >= SYNC_MIN_BYTES) {
      // A big file the app renamed since the warm copy (#1215): its old copy is the base.
      hit = this.takeRenamed(warm, stats, destination, parentExists);
      if (!hit) return false;
      parentExists = true;
    } else {
      return false;
    }
    const same = hit.stats !== undefined && sameStats(hit.stats, exactStats(stats));
    if (!same && !hit.blocks) return false;
    try {
      if (!parentExists) fs.mkdirSync(path.dirname(destination), { recursive: true });
      if (hit.copy !== destination) fs.renameSync(hit.copy, destination);
    } catch {
      return false;
    }
    if (same) {
      if (warm.counts) warm.counts.kept += 1;
      return true;
    }
    try {
      const { written } = await this.syncFileFromHandle(sourceFd, destination, Number(stats.mode & 0o7777n), true, hit.blocks);
      if (warm.counts) {
        warm.counts.synced += 1;
        warm.counts.bytesWritten += written;
      }
      return true;
    } catch {
      return false;
    }
  }

  // Wizard (#1215): the warm copy of a big file that now has another name (same device and inode), moved to `destination`
  // and taken out of the warm copy, or undefined. Its digests still describe the moved copy.
  private takeRenamed(warm: WarmCopy, stats: fs.BigIntStats, destination: string, parentExists: boolean): WarmFile | undefined {
    const key = inodeKey(stats);
    const oldSource = warm.inodes?.get(key);
    const old = oldSource === undefined ? undefined : warm.files.get(oldSource);
    if (oldSource === undefined || !old?.blocks || old.inode !== key) return undefined;
    warm.files.delete(oldSource);
    warm.inodes?.delete(key);
    try {
      if (!parentExists) fs.mkdirSync(path.dirname(destination), { recursive: true });
      fs.renameSync(old.copy, destination);
    } catch {
      return undefined;
    }
    return { ...old, copy: destination, stats: undefined };
  }

  // Wizard (#1215): copy the open source into `destination`, block by block, and return a digest of every block it now
  // holds. With `known` (the digests of the copy already at `destination`) only blocks whose digest changed are written,
  // and the copy is cut to the source's length. Reads the source to its end, so the result is an exact copy of what the
  // source held while it was read. Without `known` the destination is written from scratch.
  private async syncFileFromHandle(
    sourceFd: number,
    destination: string,
    mode: number,
    parentExists: boolean,
    known?: Buffer,
  ): Promise<{ blocks: Buffer; written: number }> {
    if (!known && !parentExists) await fs.promises.mkdir(path.dirname(destination), { recursive: true });
    const flags = known
      ? fs.constants.O_RDWR | fs.constants.O_NOFOLLOW
      : fs.constants.O_WRONLY | fs.constants.O_CREAT | fs.constants.O_TRUNC | fs.constants.O_NOFOLLOW;
    const target = await fs.promises.open(destination, flags, 0o600);
    // A read ahead is always waited for before the source can be closed.
    let next: Promise<number> = Promise.resolve(0);
    try {
      // Wizard (#1215, third round): the next chunk is read while this one is digested, and each run of changed blocks
      // is written at once (one read, digest and write after the other took seconds per GB while the app was stopped).
      const chunks = [sharedChunk(SYNC_READ_BYTES), sharedChunk(SYNC_READ_BYTES)];
      const digests: Buffer[] = [];
      let offset = 0;
      let written = 0;
      let turn = 0;
      next = ahead(fillAt(sourceFd, chunks[0] as Buffer, 0));
      for (;;) {
        // Each chunk is filled whole (a short read mid-file would shift every later block off its digest).
        const bytesRead = await next;
        if (bytesRead === 0) break;
        const chunk = chunks[turn] as Buffer;
        turn = 1 - turn;
        next = bytesRead === SYNC_READ_BYTES ? ahead(fillAt(sourceFd, chunks[turn] as Buffer, offset + bytesRead)) : Promise.resolve(0);
        let run = -1;
        const flush = async (until: number) => {
          let done = run;
          while (done < until) {
            done += await writeRun(target, chunk, done, until - done, offset + done);
          }
          written += until - run;
          run = -1;
        };
        // The pages' digests come from worker threads while the next chunk is read.
        const chunkDigests = await digestPool.digests(chunk, bytesRead, SYNC_BLOCK_BYTES, DIGEST_BYTES);
        digests.push(Buffer.from(chunkDigests));
        for (let block = 0; block < bytesRead; block += SYNC_BLOCK_BYTES) {
          const index = block / SYNC_BLOCK_BYTES;
          const digest = chunkDigests.subarray(index * DIGEST_BYTES, (index + 1) * DIGEST_BYTES);
          const at = ((offset + block) / SYNC_BLOCK_BYTES) * DIGEST_BYTES;
          const same = known !== undefined && at + DIGEST_BYTES <= known.length && digest.equals(known.subarray(at, at + DIGEST_BYTES));
          if (!same && run < 0) run = block;
          else if (same && run >= 0) await flush(block);
        }
        if (run >= 0) await flush(bytesRead);
        offset += bytesRead;
      }
      if (known) await target.truncate(offset);
      await target.chmod(mode);
      return { blocks: Buffer.concat(digests), written };
    } finally {
      await next.catch(() => 0);
      await target.close().catch(() => undefined);
    }
  }

  // Wizard (#1215, third round): the first warm pass notes a folder it copied whole while no entry of it was added,
  // removed or renamed (the same exact stats before and after, settled like a file), with its entries; a later pass
  // forgets a folder that changed since. The stopped copy then trusts that such a folder's copy holds exactly these
  // entries, so it neither lists the folder nor its copy again.
  private noteWarmFolder(
    warm: { record: WarmCopy; settledBefore: bigint; first?: boolean },
    filterSource: string,
    sourceFd: number,
    before: fs.BigIntStats,
    entries: fs.Dirent[],
  ) {
    const known = warm.record.folders?.get(filterSource);
    const after = exactStats(fs.fstatSync(sourceFd, { bigint: true }));
    const settled = after.ctimeNs < warm.settledBefore && after.mtimeNs < warm.settledBefore;
    if (warm.first && !known && settled && sameStats(exactStats(before), after)) {
      (warm.record.folders ??= new Map()).set(filterSource, {
        stats: after,
        entries: entries.map((entry) => ({ name: entry.name, folder: entry.isDirectory() })),
      });
    } else if (known && !sameStats(known.stats, after)) {
      warm.record.folders?.delete(filterSource);
    }
  }

  // Wizard (#1215, third round): make the warm copy the quarantine with one rename, so the stopped copy only touches
  // what changed. False (nothing moved) when there is no warm copy or it can't be moved; the copy is then made as before.
  private takeOverWarmCopy(warm: WarmCopy, quarantine: string): boolean {
    const root = warm.root;
    if (process.platform !== 'linux' || !root) return false;
    try {
      fs.mkdirSync(path.dirname(quarantine), { recursive: true });
      fs.renameSync(root, quarantine);
    } catch {
      return false;
    }
    warm.root = quarantine;
    for (const file of warm.files.values()) {
      if (file.copy.startsWith(`${root}${path.sep}`)) file.copy = quarantine + file.copy.slice(root.length);
    }
    return true;
  }

  // Wizard (#1215, third round): bring the taken-over warm copy at `quarantine` up to date with the stopped app's data
  // at `root`, where it is. The result is the same exact copy the full copy makes (same files, folders, links and
  // modes; nothing else): an unchanged file (same inode, size, modification and change time as when the warm copy
  // took it) is left as it is, a changed big file is brought up to date block by block, a changed or new file is
  // copied, and anything in the copy the data no longer holds is removed. Like the full copy, folders are opened
  // without following links and only through their own handle, and a file linked from outside the data is refused.
  // Big files are brought up to date alongside the walk, so a long one never holds up the rest.
  private async refreshWarmCopy(root: string, quarantine: string, filter: fs.CopyOptions['filter'] | undefined, warm: WarmCopy): Promise<void> {
    const counts = warm.counts ?? noCounts();
    const bigFiles = pLimit(BIG_FILES_AT_ONCE);
    const jobs: Promise<void>[] = [];
    const waiting = new Set<Promise<boolean>>();
    let internalLinks: Map<string, number> | undefined;
    const folderFlags = fs.constants.O_RDONLY | fs.constants.O_NOFOLLOW | fs.constants.O_NONBLOCK | (fs.constants.O_DIRECTORY ?? 0);
    const fileFlags = fs.constants.O_RDONLY | fs.constants.O_NOFOLLOW | fs.constants.O_NONBLOCK;
    const code = (error: unknown) => (error as NodeJS.ErrnoException).code;
    const remove = (target: string) => fs.rmSync(target, { recursive: true, force: true });
    // Open a regular file of the data without following a link, and make sure it is still the file the walk saw.
    const openFile = (where: string, seen: fs.BigIntStats) => {
      const fd = fs.openSync(where, fileFlags);
      const now = fs.fstatSync(fd, { bigint: true });
      if (!now.isFile() || now.ino !== seen.ino || now.dev !== seen.dev) {
        fs.closeSync(fd);
        throw new Error('Backup contains unsupported file types');
      }
      return fd;
    };

    // Returns false when the folder is not part of the copy (left out, or gone since it was listed).
    const walk = async (folder: string, filterSource: string, destination: string, top: boolean): Promise<boolean> => {
      let fd: number;
      try {
        fd = fs.openSync(folder, folderFlags);
      } catch (error) {
        if (!top && code(error) === 'ENOENT') return false;
        if (code(error) === 'ELOOP' || code(error) === 'ENOTDIR') throw new Error('Backup contains unsupported file types');
        throw error;
      }
      try {
        const stats = fs.fstatSync(fd, { bigint: true });
        if (!stats.isDirectory()) throw new Error('Backup contains unsupported file types');
        const handle = `/proc/self/fd/${fd}`;
        // A folder the first warm pass copied whole, unchanged since: its copy holds exactly its entries then, so
        // neither it nor its copy is listed again (#1215: Messenger keeps each of its ~16,000 media files in a folder).
        const known = warm.folders?.get(filterSource);
        const unchanged = known !== undefined && sameStats(known.stats, exactStats(stats));
        let copied: Map<string, fs.Dirent> | undefined;
        let listed: { name: string; folder: boolean }[];
        if (unchanged) {
          listed = known.entries;
        } else {
          if (!top && this.leftOut(handle)) return false;
          // The copy's folder: made when missing, and writable while it is brought up to date (its own mode comes last).
          let made: fs.Stats | null = null;
          try {
            made = fs.lstatSync(destination);
          } catch {}
          if (made && !made.isDirectory()) {
            remove(destination);
            made = null;
          }
          if (!made) fs.mkdirSync(destination, { recursive: true });
          else if ((made.mode & 0o700) !== 0o700) fs.chmodSync(destination, 0o700);
          copied = new Map(made ? fs.readdirSync(destination, { withFileTypes: true }).map((entry) => [entry.name, entry] as const) : []);
          listed = [];
          for (const entry of fs.readdirSync(handle, { withFileTypes: true })) {
            // Sockets are runtime state, never copied (as in the full copy).
            if (!entry.isSocket()) listed.push({ name: entry.name, folder: entry.isDirectory() });
          }
        }

        const keep = new Set<string>();
        const folders: string[] = [];
        for (const entry of listed) {
          const childSource = path.join(filterSource, entry.name);
          const childDestination = path.join(destination, entry.name);
          if (filter && !(await filter(childSource, childDestination))) continue;
          await this.yieldNow();
          if (entry.folder) {
            folders.push(entry.name);
            continue;
          }
          const where = path.join(handle, entry.name);
          let seen: fs.BigIntStats;
          try {
            seen = fs.lstatSync(where, { bigint: true });
          } catch (error) {
            if (code(error) === 'ENOENT') continue;
            throw error;
          }
          if (seen.isSocket()) continue;
          const old = copied?.get(entry.name);
          if (seen.isSymbolicLink()) {
            // An unchanged folder's copy never holds a link (the warm copy makes none) under this name.
            if (old) remove(childDestination);
            const target = fs.readlinkSync(where);
            try {
              fs.symlinkSync(target, childDestination);
            } catch (error) {
              if (code(error) !== 'EEXIST') throw error;
              remove(childDestination);
              fs.symlinkSync(target, childDestination);
            }
            keep.add(entry.name);
            continue;
          }
          if (seen.isDirectory()) {
            folders.push(entry.name);
            continue;
          }
          if (!seen.isFile()) throw new Error('Backup contains unsupported file types');
          keep.add(entry.name);

          const record = warm.files.get(childSource);
          if (record) warm.files.delete(childSource);
          // A recorded copy is where the warm copy left it (it moves a copy only together with its record).
          const recordHere = record !== undefined && record.copy === childDestination && (copied === undefined || old?.isFile() === true);
          if (seen.nlink > 1n) {
            internalLinks ??= await this.internalHardLinks(root, filter, quarantine);
            if (internalLinks.get(`${Number(seen.dev)}:${Number(seen.ino)}`) !== Number(seen.nlink)) {
              throw new Error('Backup contains unsupported file types');
            }
          } else if (recordHere && record.stats && sameStats(record.stats, exactStats(seen))) {
            counts.kept += 1;
            continue;
          }

          const started = Date.now();
          if (seen.nlink === 1n && seen.size >= SYNC_MIN_BYTES) {
            // A big file: its copy here, or its copy under the name the app gave it before (Postgres WAL), is the base.
            const base = recordHere && record.blocks ? record : this.takeRenamed(warm, seen, childDestination, true);
            if (!base && old) remove(childDestination);
            while (waiting.size >= BIG_FILES_WAITING) await Promise.race(waiting);
            const sourceFd = openFile(where, seen);
            const job = bigFiles(async () => {
              try {
                if (base) {
                  const mode = Number(seen.mode & 0o7777n);
                  counts.bytesWritten += (await this.syncFileFromHandle(sourceFd, childDestination, mode, true, base.blocks)).written;
                  counts.synced += 1;
                } else {
                  await this.copyFileFromHandle(`/proc/self/fd/${sourceFd}`, childDestination, true);
                  counts.copied += 1;
                  counts.bytesWritten += Number(seen.size);
                }
                noteSlow(counts, childSource, started, seen.size);
              } finally {
                fs.closeSync(sourceFd);
              }
            });
            jobs.push(job);
            const settled: Promise<boolean> = job.then(
              (): boolean => waiting.delete(settled),
              (): boolean => waiting.delete(settled),
            );
            waiting.add(settled);
            continue;
          }

          if (old && !old.isFile()) remove(childDestination);
          const sourceFd = openFile(where, seen);
          try {
            await this.copyFileFromHandle(`/proc/self/fd/${sourceFd}`, childDestination, true);
          } finally {
            fs.closeSync(sourceFd);
          }
          counts.copied += 1;
          counts.bytesWritten += Number(seen.size);
          noteSlow(counts, childSource, started, seen.size);
        }

        for (const name of folders) {
          const childDestination = path.join(destination, name);
          const old = copied?.get(name);
          if (old && !old.isDirectory()) remove(childDestination);
          if (await walk(path.join(handle, name), path.join(filterSource, name), childDestination, false)) keep.add(name);
          // A sub-folder now left out (it can't be in an unchanged folder's copy otherwise).
          else if (!copied) remove(childDestination);
        }
        if (copied) {
          // Whatever the copy holds that the data no longer does (a deleted file, a copy of a file that changed under a
          // new name, a folder now left out) is not part of the backup.
          for (const name of copied.keys()) {
            if (!keep.has(name)) remove(path.join(destination, name));
          }
          // Keep a folder's own mode (e.g. an app's 0700 private folder), as the full copy does. An unchanged folder's
          // copy already has it.
          fs.chmodSync(destination, Number(stats.mode & 0o7777n));
        }
        return true;
      } finally {
        try {
          fs.closeSync(fd);
        } catch {}
      }
    };

    // Every big file that started is waited for (each holds its source open) before the copy fails or ends.
    const walked = await walk(root, root, quarantine, true).then(
      () => undefined,
      (error: unknown) => ({ error }),
    );
    const done = await Promise.allSettled(jobs);
    if (walked) throw walked.error;
    const failed = done.find((result): result is PromiseRejectedResult => result.status === 'rejected');
    if (failed) throw failed.reason;
  }

  private describeCounts(counts: CopyCounts): string {
    const mb = (counts.bytesWritten / (1024 * 1024)).toFixed(1);
    const slowest = counts.slowest.map(
      ({ file, ms, size }) => `${path.basename(path.dirname(file))}/${path.basename(file)} ${ms / 1000} s (${(size / 1048576).toFixed(1)} MB)`,
    );
    return `${counts.kept} files unchanged, ${counts.synced} updated in place, ${counts.copied} copied, ${mb} MB written${slowest.length ? `; slowest: ${slowest.join(', ')}` : ''}`;
  }

  // Wizard (wizard-messenger#563): `directory` (a /proc/self/fd path on Linux, so the folder is the one already opened)
  // holds the NO_BACKUP_MARKER as a regular file. A symlink or folder of that name does not count.
  private leftOut(directory: string): boolean {
    try {
      return fs.lstatSync(path.join(directory, NO_BACKUP_MARKER)).isFile();
    } catch {
      return false;
    }
  }

  // ENXIO on open means a socket; if it was unlinked right after (rotating agent sockets), there is nothing to copy either.
  private socketOrGone(source: string): boolean {
    try {
      return fs.lstatSync(source).isSocket();
    } catch (error) {
      return (error as NodeJS.ErrnoException).code === 'ENOENT';
    }
  }

  public async copyRestoreArchive(source: string, destination: string): Promise<void> {
    if (process.platform !== 'linux') {
      const stats = await fs.promises.lstat(source);
      if (!stats.isFile()) {
        throw new Error('The backup file does not exist');
      }

      await fs.promises.copyFile(source, destination);
      return;
    }

    const openFlags = fs.constants.O_RDONLY | fs.constants.O_NOFOLLOW | fs.constants.O_NONBLOCK;
    let sourceHandle: fs.promises.FileHandle;

    try {
      sourceHandle = await fs.promises.open(source, openFlags);
    } catch (error) {
      const code = (error as NodeJS.ErrnoException).code;
      if (code === 'ENOENT' || code === 'ELOOP') {
        throw new Error('The backup file does not exist');
      }
      throw error;
    }

    try {
      if (!(await sourceHandle.stat()).isFile()) {
        throw new Error('The backup file does not exist');
      }

      await this.copyFileFromHandle(`/proc/self/fd/${sourceHandle.fd}`, destination);
    } finally {
      await sourceHandle.close().catch((error) => this.logger.warn(`Failed to close backup file ${source}`, error));
    }
  }

  private async copyFileFromHandle(sourceHandlePath: string, destination: string, parentExists = false): Promise<void> {
    if (!parentExists) await fs.promises.mkdir(path.dirname(destination), { recursive: true });
    await fs.promises.copyFile(sourceHandlePath, destination);
  }

  private async copySourceToQuarantineOutsideLinux(
    source: string,
    destination: string,
    filter?: fs.CopyOptions['filter'],
    filterSource = source,
    internalLinks?: Map<string, number>,
    child = false,
  ): Promise<void> {
    if (filter && !(await filter(filterSource, destination))) {
      return;
    }

    const stats = await fs.promises.lstat(source);
    if (stats.isSocket()) {
      return;
    }
    if (stats.isSymbolicLink()) {
      await fs.promises.mkdir(path.dirname(destination), { recursive: true });
      await fs.promises.symlink(await fs.promises.readlink(source), destination);
      return;
    }

    if (stats.isFile()) {
      if (stats.nlink > 1 && !this.internalHardLink(stats, internalLinks)) {
        throw new Error('Backup contains unsupported file types');
      }

      await fs.promises.mkdir(path.dirname(destination), { recursive: true });
      await fs.promises.copyFile(source, destination);
      return;
    }

    if (!stats.isDirectory()) {
      throw new Error('Backup contains unsupported file types');
    }
    if (child && (await this.leftOut(source))) return;

    await fs.promises.mkdir(destination, { recursive: true });
    const entries = await fs.promises.readdir(source, { withFileTypes: true });
    for (const dirent of entries) {
      if (dirent.isSocket()) {
        continue;
      }
      const entry = dirent.name;
      const entrySource = path.join(source, entry);
      const entryDestination = path.join(destination, entry);
      const entryFilterSource = path.join(filterSource, entry);
      await this.copySourceToQuarantineOutsideLinux(entrySource, entryDestination, filter, entryFilterSource, internalLinks, true);
    }
    await fs.promises.chmod(destination, stats.mode & 0o7777);
  }
}

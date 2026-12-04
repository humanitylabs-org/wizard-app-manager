import crypto from 'node:crypto';
import fs from 'node:fs';
import net from 'node:net';
import path from 'node:path';
import { FilesystemService } from '@/core/filesystem/filesystem.service';
import type { LoggerService } from '@/core/logger/logger.service';
import { describe, expect, it, vi } from 'vitest';
import { mock } from 'vitest-mock-extended';
import { BackupArchive, NO_BACKUP_MARKER } from '../backup-archive';

vi.unmock('fs');
vi.unmock('node:fs');

const createLogger = () => mock<LoggerService>();

const writeFile = async (filePath: string, content: string) => {
  await fs.promises.mkdir(path.dirname(filePath), { recursive: true });
  await fs.promises.writeFile(filePath, content);
};

describe('BackupArchive Linux filesystem security', () => {
  it.runIf(process.platform === 'linux')('copies a regular file from its no-follow handle when the source is swapped', async () => {
    const rootDir = await fs.promises.mkdtemp('/tmp/runtipi-backup-source-');
    const source = path.join(rootDir, 'source.txt');
    const destination = path.join(rootDir, 'quarantine', 'source.txt');
    const movedSource = path.join(rootDir, 'source-before-swap.txt');
    const externalFile = path.join(rootDir, 'external.txt');
    const logger = createLogger();
    const manager = new BackupArchive(new FilesystemService(logger), logger);
    const copySourceToQuarantine = (
      manager as unknown as { copySourceToQuarantine: (source: string, destination: string) => Promise<void> }
    ).copySourceToQuarantine.bind(manager);
    const originalCopyFile = fs.promises.copyFile;
    const copyFileSpy = vi.spyOn(fs.promises, 'copyFile');
    let swapped = false;

    try {
      await fs.promises.writeFile(source, 'safe');
      await fs.promises.writeFile(externalFile, 'external');
      copyFileSpy.mockImplementation(async (copySource, copyDestination, mode) => {
        if (!swapped) {
          swapped = true;
          await fs.promises.rename(source, movedSource);
          await fs.promises.symlink(externalFile, source);
        }
        await originalCopyFile(copySource, copyDestination, mode);
      });

      await copySourceToQuarantine(source, destination);

      await expect(fs.promises.readFile(destination, 'utf8')).resolves.toBe('safe');
    } finally {
      copyFileSpy.mockRestore();
      await fs.promises.rm(rootDir, { recursive: true, force: true });
    }
  });

  it.runIf(process.platform === 'linux')('traverses a directory from its no-follow handle when the source is swapped', async () => {
    const rootDir = await fs.promises.mkdtemp('/tmp/runtipi-backup-source-');
    const source = path.join(rootDir, 'source');
    const destination = path.join(rootDir, 'quarantine', 'source');
    const movedSource = path.join(rootDir, 'source-before-swap');
    const externalDirectory = path.join(rootDir, 'external');
    const logger = createLogger();
    const manager = new BackupArchive(new FilesystemService(logger), logger);
    const copySourceToQuarantine = (
      manager as unknown as { copySourceToQuarantine: (source: string, destination: string) => Promise<void> }
    ).copySourceToQuarantine.bind(manager);
    const originalMkdir = fs.promises.mkdir;
    const mkdirSpy = vi.spyOn(fs.promises, 'mkdir');
    let swapped = false;

    try {
      await writeFile(path.join(source, 'safe.txt'), 'safe');
      await writeFile(path.join(externalDirectory, 'external.txt'), 'external');
      mkdirSpy.mockImplementation(async (directory, options) => {
        if (!swapped && directory === destination) {
          swapped = true;
          await fs.promises.rename(source, movedSource);
          await fs.promises.symlink(externalDirectory, source);
        }
        return originalMkdir(directory, options);
      });

      await copySourceToQuarantine(source, destination);

      await expect(fs.promises.readFile(path.join(destination, 'safe.txt'), 'utf8')).resolves.toBe('safe');
      await expect(fs.promises.access(path.join(destination, 'external.txt'))).rejects.toMatchObject({ code: 'ENOENT' });
    } finally {
      mkdirSpy.mockRestore();
      await fs.promises.rm(rootDir, { recursive: true, force: true });
    }
  });

  it.runIf(process.platform === 'linux')('rejects a quarantine root that becomes a symlink before rewriting it', async () => {
    const rootDir = await fs.promises.mkdtemp('/tmp/runtipi-backup-source-');
    const source = path.join(rootDir, 'source');
    const destination = path.join(rootDir, 'backup', 'app-data');
    const movedSource = path.join(rootDir, 'source-before-swap');
    const externalDirectory = path.join(rootDir, 'external');
    const externalFile = path.join(externalDirectory, 'external.txt');
    const logger = createLogger();
    const manager = new BackupArchive(new FilesystemService(logger), logger);
    const stageBackupDirectory = (
      manager as unknown as { stageBackupDirectory: (source: string, destination: string, name: string) => Promise<void> }
    ).stageBackupDirectory.bind(manager);
    // #1215: the walk opens with synchronous calls.
    const originalOpen = fs.openSync;
    const openSpy = vi.spyOn(fs, 'openSync');
    let swapped = false;

    try {
      await writeFile(path.join(source, 'safe.txt'), 'safe');
      await writeFile(externalFile, 'external');
      openSpy.mockImplementation((file, flags, mode) => {
        if (!swapped && file === source) {
          swapped = true;
          fs.renameSync(source, movedSource);
          fs.symlinkSync(externalDirectory, source);
        }
        return originalOpen(file, flags, mode);
      });

      await expect(stageBackupDirectory(source, destination, 'app data')).rejects.toThrow('Backup contains unsupported file types');
      await expect(fs.promises.readFile(externalFile, 'utf8')).resolves.toBe('external');
      await expect(fs.promises.readdir(externalDirectory)).resolves.toEqual(['external.txt']);
    } finally {
      openSpy.mockRestore();
      await fs.promises.rm(rootDir, { recursive: true, force: true });
    }
  });

  it.runIf(process.platform === 'linux')('leaves live unix sockets out of an app data backup', async () => {
    const rootDir = await fs.promises.mkdtemp('/tmp/runtipi-backup-source-');
    const source = path.join(rootDir, 'source');
    const gateway = path.join(source, 'data', 'wizard-os', 'agents', 'main-agent', 'gateway');
    const destination = path.join(rootDir, 'backup', 'app-data');
    const logger = createLogger();
    const manager = new BackupArchive(new FilesystemService(logger), logger);
    const servers: net.Server[] = [];

    try {
      await writeFile(path.join(gateway, 'agent.json'), '{}');
      for (const name of ['ingress.sock', 'gateway.sock']) {
        const server = net.createServer();
        await new Promise<void>((resolve, reject) => {
          server.once('error', reject);
          server.listen(path.join(gateway, name), resolve);
        });
        servers.push(server);
      }
      expect((await fs.promises.lstat(path.join(gateway, 'ingress.sock'))).isSocket()).toBe(true);

      await manager.stageBackupDirectory(source, destination, 'app data');

      const copied = path.join(destination, 'data', 'wizard-os', 'agents', 'main-agent', 'gateway');
      await expect(fs.promises.readFile(path.join(copied, 'agent.json'), 'utf8')).resolves.toBe('{}');
      await expect(fs.promises.readdir(copied)).resolves.toEqual(['agent.json']);
    } finally {
      await Promise.all(servers.map((server) => new Promise((resolve) => server.close(resolve))));
      await fs.promises.rm(rootDir, { recursive: true, force: true });
    }
  });

  it.runIf(process.platform === 'linux')('skips a socket that is unlinked right after open refuses it', async () => {
    const rootDir = await fs.promises.mkdtemp('/tmp/runtipi-backup-source-');
    const source = path.join(rootDir, 'loop-tick.1.sock');
    const logger = createLogger();
    const manager = new BackupArchive(new FilesystemService(logger), logger);
    const copySourceToQuarantine = (
      manager as unknown as { copySourceToQuarantine: (source: string, destination: string) => Promise<void> }
    ).copySourceToQuarantine.bind(manager);
    const openSpy = vi.spyOn(fs, 'openSync').mockImplementation(() => {
      throw Object.assign(new Error('ENXIO: no such device or address'), { code: 'ENXIO' });
    });

    try {
      await copySourceToQuarantine(source, path.join(rootDir, 'quarantine', 'loop-tick.1.sock'));
      await expect(fs.promises.access(path.join(rootDir, 'quarantine'))).rejects.toMatchObject({ code: 'ENOENT' });
    } finally {
      openSpy.mockRestore();
      await fs.promises.rm(rootDir, { recursive: true, force: true });
    }
  });

  // wizard-app-manager#971: a running private agent keeps writing its home inside the Agent Service's app data while the
  // Service is stopped for its update backup; a SQLite journal deleted between the folder listing and its open failed
  // the whole backup ("Failed to copy app data for backup"), so the update rolled back.
  it.runIf(process.platform === 'linux')('skips files and folders deleted while the backup walks the app data', async () => {
    const rootDir = await fs.promises.mkdtemp('/tmp/runtipi-backup-source-');
    const source = path.join(rootDir, 'source');
    const home = path.join(source, 'data', 'wizard-os', 'agents', 'private-agent', 'home');
    const destination = path.join(rootDir, 'backup', 'app-data');
    const logger = createLogger();
    const manager = new BackupArchive(new FilesystemService(logger), logger);
    const originalOpen = fs.openSync;
    const gone = new Set(['state.db-journal', 'tmp-run', 'stale-link']);
    const openSpy = vi.spyOn(fs, 'openSync').mockImplementation((file, flags, mode) => {
      const name = path.basename(String(file));
      if (gone.has(name)) {
        // the agent removes it right after the walk listed it
        let real = path.dirname(String(file));
        try {
          real = fs.readlinkSync(real);
        } catch {}
        fs.rmSync(path.join(real, name), { recursive: true, force: true });
      }
      return originalOpen(file, flags, mode);
    });

    try {
      await writeFile(path.join(home, 'state.db'), 'db');
      await writeFile(path.join(home, 'state.db-journal'), 'journal');
      await writeFile(path.join(home, 'tmp-run', 'part'), 'temp');
      await fs.promises.symlink('state.db', path.join(home, 'stale-link'));

      await manager.stageBackupDirectory(source, destination, 'app data');

      const copied = path.join(destination, 'data', 'wizard-os', 'agents', 'private-agent', 'home');
      await expect(fs.promises.readFile(path.join(copied, 'state.db'), 'utf8')).resolves.toBe('db');
      await expect(fs.promises.readdir(copied)).resolves.toEqual(['state.db']);
    } finally {
      openSpy.mockRestore();
      await fs.promises.rm(rootDir, { recursive: true, force: true });
    }
  });

  // An agent's uv cache hard-links each package file between its archive and wheel folders (and the installed copy), so
  // the Agent Service's app data holds hundreds of hard links that all live inside it. Refusing every hard link failed
  // each Agent Service update backup ("Failed to copy app data for backup"), and with it the WizardOS update.
  it.runIf(process.platform === 'linux')('copies hard links whose names all sit inside the app data as plain files', async () => {
    const rootDir = await fs.promises.mkdtemp('/tmp/runtipi-backup-source-');
    const source = path.join(rootDir, 'source');
    const cache = path.join(source, 'home', '.cache', 'uv');
    const destination = path.join(rootDir, 'backup', 'app-data');
    const logger = createLogger();
    const manager = new BackupArchive(new FilesystemService(logger), logger);

    try {
      await writeFile(path.join(cache, 'archive-v0', 'pkg', 'mod.py'), 'code');
      await fs.promises.mkdir(path.join(cache, 'wheels-v6', 'pkg'), { recursive: true });
      await fs.promises.link(path.join(cache, 'archive-v0', 'pkg', 'mod.py'), path.join(cache, 'wheels-v6', 'pkg', 'mod.py'));
      await fs.promises.mkdir(path.join(source, 'home', 'lazy-packages', 'pkg'), { recursive: true });
      await fs.promises.link(path.join(cache, 'archive-v0', 'pkg', 'mod.py'), path.join(source, 'home', 'lazy-packages', 'pkg', 'mod.py'));

      await manager.stageBackupDirectory(source, destination, 'app data');

      for (const copy of ['.cache/uv/archive-v0/pkg/mod.py', '.cache/uv/wheels-v6/pkg/mod.py', 'lazy-packages/pkg/mod.py']) {
        const copied = path.join(destination, 'home', copy);
        await expect(fs.promises.readFile(copied, 'utf8')).resolves.toBe('code');
        expect((await fs.promises.lstat(copied)).nlink).toBe(1);
      }
    } finally {
      await fs.promises.rm(rootDir, { recursive: true, force: true });
    }
  });

  it.runIf(process.platform === 'linux')('still refuses a file that is also linked from outside the app data', async () => {
    const rootDir = await fs.promises.mkdtemp('/tmp/runtipi-backup-source-');
    const source = path.join(rootDir, 'source');
    const destination = path.join(rootDir, 'backup', 'app-data');
    const logger = createLogger();
    const manager = new BackupArchive(new FilesystemService(logger), logger);

    try {
      await writeFile(path.join(rootDir, 'host-secret'), 'secret');
      await fs.promises.mkdir(path.join(source, 'a'), { recursive: true });
      await fs.promises.link(path.join(rootDir, 'host-secret'), path.join(source, 'a', 'one'));
      await fs.promises.link(path.join(rootDir, 'host-secret'), path.join(source, 'two'));

      await expect(manager.stageBackupDirectory(source, destination, 'app data')).rejects.toThrow('Failed to copy app data for backup');
      await expect(fs.promises.access(destination)).rejects.toMatchObject({ code: 'ENOENT' });
    } finally {
      await fs.promises.rm(rootDir, { recursive: true, force: true });
    }
  });

  // wizard-app-manager#1039 (Codex P1 on #1037): a private agent's data can change while it is backed up. A folder the
  // scan listed as a directory and that is then swapped for a symlink to the outside must not let the scan count the
  // outside name of a hard link as if it sat inside, or that file is accepted into the backup.
  it.runIf(process.platform === 'linux')('does not follow a folder swapped for a symlink while counting hard links', async () => {
    const rootDir = await fs.promises.mkdtemp('/tmp/runtipi-backup-source-');
    const source = path.join(rootDir, 'source');
    const outside = path.join(rootDir, 'outside');
    const swappedDir = path.join(source, 'd');
    const destination = path.join(rootDir, 'backup', 'app-data');
    const logger = createLogger();
    const manager = new BackupArchive(new FilesystemService(logger), logger);
    const originalReaddir = fs.readdirSync;
    let swapped = false;
    const swap = () => {
      if (swapped) return;
      swapped = true;
      fs.rmSync(swappedDir, { recursive: true });
      fs.symlinkSync(outside, swappedDir);
    };
    // Swap right after the source folder itself is listed (by path or through its handle), before the scan reaches `d`.
    const readdirSpy = vi.spyOn(fs, 'readdirSync').mockImplementation(((...args: Parameters<typeof originalReaddir>) => {
      const result = originalReaddir(...args);
      if (!swapped && fs.realpathSync(String(args[0])) === source) swap();
      return result;
    }) as typeof originalReaddir);

    try {
      await writeFile(path.join(outside, 'secret'), 'host secret');
      await fs.promises.mkdir(swappedDir, { recursive: true });
      await fs.promises.link(path.join(outside, 'secret'), path.join(source, 'secret'));

      await expect(manager.stageBackupDirectory(source, destination, 'app data')).rejects.toThrow('Failed to copy app data for backup');
      expect(swapped).toBe(true);
      await expect(fs.promises.access(path.join(destination, 'secret'))).rejects.toMatchObject({ code: 'ENOENT' });
    } finally {
      readdirSpy.mockRestore();
      await fs.promises.rm(rootDir, { recursive: true, force: true });
    }
  });

  // wizard-app-manager#1039 (Codex P2 on #1037): a cancelled update or backup is seen only through the copy filter. The
  // hard-link scan must ask it before reading anything and at every entry, also inside the excluded `backups` folder.
  it.runIf(process.platform === 'linux')('stops the hard-link scan as soon as the job is cancelled', async () => {
    const rootDir = await fs.promises.mkdtemp('/tmp/runtipi-backup-source-');
    const source = path.join(rootDir, 'source');
    const backups = path.join(source, 'backups');
    const destination = path.join(rootDir, 'backup', 'app-data');
    const logger = createLogger();
    const manager = new BackupArchive(new FilesystemService(logger), logger);
    const lstatSpy = vi.spyOn(fs.promises, 'lstat');
    const archives = () => lstatSpy.mock.calls.filter(([p]) => String(p).endsWith('archive.tar.gz')).length;

    try {
      await writeFile(path.join(source, 'data', 'a'), 'a');
      for (let i = 0; i < 20; i += 1) await writeFile(path.join(backups, `old-${i}`, 'archive.tar.gz'), 'old');

      // Cancelled before the copy: the filter throws on its first call, so nothing is read.
      const cancelled = new AbortController();
      cancelled.abort();
      await expect(
        manager.stageBackupDirectory(source, destination, 'app data', () => {
          cancelled.signal.throwIfAborted();
          return true;
        }),
      ).rejects.toThrow('Failed to copy app data for backup');
      expect(lstatSpy).not.toHaveBeenCalled();

      // Cancelled while the scan is inside the excluded backups folder: it stops there instead of reading the rest.
      const later = new AbortController();
      let asked = 0;
      await expect(
        manager.stageBackupDirectory(source, destination, 'app data', (filterSource) => {
          if (filterSource.startsWith(`${backups}/`) && ++asked === 3) later.abort();
          later.signal.throwIfAborted();
          return filterSource !== backups;
        }),
      ).rejects.toThrow('Failed to copy app data for backup');
      expect(archives()).toBeLessThan(3);
    } finally {
      lstatSpy.mockRestore();
      await fs.promises.rm(rootDir, { recursive: true, force: true });
    }
  });

  // Codex P1 on the #1039 fix: the excluded backups folder is not copied, but a live file hard-linked with a copy kept
  // there still has every name inside the app data and must not be refused as an outside link.
  it.runIf(process.platform === 'linux')('keeps a file hard-linked with a copy in the excluded backups folder', async () => {
    const rootDir = await fs.promises.mkdtemp('/tmp/runtipi-backup-source-');
    const source = path.join(rootDir, 'source');
    const backups = path.join(source, 'backups');
    const destination = path.join(rootDir, 'backup', 'app-data');
    const logger = createLogger();
    const manager = new BackupArchive(new FilesystemService(logger), logger);

    try {
      await writeFile(path.join(source, 'data', 'db'), 'live');
      await fs.promises.mkdir(path.join(backups, 'snap'), { recursive: true });
      await fs.promises.link(path.join(source, 'data', 'db'), path.join(backups, 'snap', 'db'));

      await manager.stageBackupDirectory(source, destination, 'app data', (filterSource) => filterSource !== backups);

      await expect(fs.promises.readFile(path.join(destination, 'data', 'db'), 'utf8')).resolves.toBe('live');
      await expect(fs.promises.access(path.join(destination, 'backups'))).rejects.toMatchObject({ code: 'ENOENT' });
    } finally {
      await fs.promises.rm(rootDir, { recursive: true, force: true });
    }
  });

  // wizard-messenger#563: an app marks a cache it can rebuild with a .wizard-no-backup file; the backup leaves it out.
  it.runIf(process.platform === 'linux')('leaves folders the app marked as rebuildable out of the warm and the stopped copy', async () => {
    const rootDir = await fs.promises.mkdtemp('/tmp/runtipi-backup-marked-');
    const source = path.join(rootDir, 'app-data');
    const warmDir = path.join(rootDir, 'warm');
    const destination = path.join(rootDir, 'content', 'app-data');
    const logger = createLogger();
    const manager = new BackupArchive(new FilesystemService(logger), logger);
    try {
      await writeFile(path.join(source, NO_BACKUP_MARKER), 'a marker on the copied folder itself is ignored');
      await writeFile(path.join(source, 'data', 'db'), 'live');
      await writeFile(path.join(source, 'data', 'media-cache', NO_BACKUP_MARKER), 'rebuildable');
      await writeFile(path.join(source, 'data', 'media-cache', 'photo'), 'cached');
      await writeFile(path.join(source, 'data', 'media-cache', 'deep', 'thumb'), 'cached');
      await writeFile(path.join(source, 'data', 'symlinked', 'kept'), 'kept');
      await fs.promises.symlink(path.join(source, 'data', 'media-cache', NO_BACKUP_MARKER), path.join(source, 'data', 'symlinked', NO_BACKUP_MARKER));
      await writeFile(path.join(source, 'data', 'folder-named', NO_BACKUP_MARKER, 'x'), 'kept');
      await writeFile(path.join(source, 'data', 'folder-named', 'kept'), 'kept');

      const now = vi.spyOn(Date, 'now').mockReturnValue(Date.now() + 10_000);
      const warm = await manager.prestageBackupDirectory(source, warmDir);
      now.mockRestore();
      expect(warm && [...warm.files.keys()].some((file) => file.includes('media-cache'))).toBe(false);
      await expect(fs.promises.access(path.join(warmDir, 'data', 'media-cache'))).rejects.toMatchObject({ code: 'ENOENT' });

      await manager.stageBackupDirectory(source, destination, 'app data', undefined, { warm, move: true });

      const read = (name: string) => fs.promises.readFile(path.join(destination, name), 'utf8');
      await expect(read('data/db')).resolves.toBe('live');
      await expect(read(NO_BACKUP_MARKER)).resolves.toContain('ignored');
      await expect(fs.promises.access(path.join(destination, 'data', 'media-cache'))).rejects.toMatchObject({ code: 'ENOENT' });
      await expect(read('data/symlinked/kept')).resolves.toBe('kept');
      await expect(read('data/folder-named/kept')).resolves.toBe('kept');
      await expect(read(`data/folder-named/${NO_BACKUP_MARKER}/x`)).resolves.toBe('kept');
    } finally {
      vi.restoreAllMocks();
      await fs.promises.rm(rootDir, { recursive: true, force: true });
    }
  });

  it.runIf(process.platform === 'linux')('refuses a kept file that is also linked from a folder left out of the backup', async () => {
    const rootDir = await fs.promises.mkdtemp('/tmp/runtipi-backup-marked-');
    const source = path.join(rootDir, 'source');
    const logger = createLogger();
    const manager = new BackupArchive(new FilesystemService(logger), logger);
    try {
      await writeFile(path.join(source, 'data', 'db'), 'live');
      await writeFile(path.join(source, 'cache', NO_BACKUP_MARKER), '');
      await fs.promises.link(path.join(source, 'data', 'db'), path.join(source, 'cache', 'db'));

      await expect(manager.stageBackupDirectory(source, path.join(rootDir, 'backup', 'app-data'), 'app data')).rejects.toThrow(
        'Failed to copy app data for backup',
      );
    } finally {
      await fs.promises.rm(rootDir, { recursive: true, force: true });
    }
  });

  it.runIf(process.platform === 'linux')('still fails when the app data folder itself is missing', async () => {
    const rootDir = await fs.promises.mkdtemp('/tmp/runtipi-backup-source-');
    const logger = createLogger();
    const manager = new BackupArchive(new FilesystemService(logger), logger);

    try {
      await expect(manager.stageBackupDirectory(path.join(rootDir, 'missing'), path.join(rootDir, 'backup', 'app-data'), 'app data')).rejects.toThrow(
        'Failed to copy app data for backup',
      );
    } finally {
      await fs.promises.rm(rootDir, { recursive: true, force: true });
    }
  });

  // wizard-app-manager#1074: the app data is copied once while the app runs; the stopped copy moves unchanged files.
  it.runIf(process.platform === 'linux')('moves unchanged warm copies into place and copies changed files again', async () => {
    const rootDir = await fs.promises.mkdtemp('/tmp/runtipi-backup-warm-');
    const source = path.join(rootDir, 'app-data');
    const warmDir = path.join(rootDir, 'warm');
    const destination = path.join(rootDir, 'content', 'app-data');
    const logger = createLogger();
    const manager = new BackupArchive(new FilesystemService(logger), logger);
    const realNow = Date.now();
    try {
      await writeFile(path.join(source, 'media', 'photo.bin'), 'photo-1');
      await writeFile(path.join(source, 'db.sqlite'), 'page-A');
      await writeFile(path.join(source, 'linked.txt'), 'linked');
      await fs.promises.link(path.join(source, 'linked.txt'), path.join(source, 'media', 'linked-too.txt'));
      // the files were written well before the warm copy (their times are older than the settle margin)
      const now = vi.spyOn(Date, 'now').mockReturnValue(realNow + 10_000);
      const warm = await manager.prestageBackupDirectory(source, warmDir);
      now.mockRestore();

      expect(warm && [...warm.files.keys()].sort()).toEqual([path.join(source, 'db.sqlite'), path.join(source, 'media', 'photo.bin')]);
      const warmPhoto = (await fs.promises.stat(path.join(warmDir, 'media', 'photo.bin'))).ino;
      // while the app still ran: the database page changed in place (same size) and a new file came
      await new Promise((resolve) => setTimeout(resolve, 30));
      await fs.promises.writeFile(path.join(source, 'db.sqlite'), 'page-B');
      await writeFile(path.join(source, 'media', 'new.bin'), 'new');

      await manager.stageBackupDirectory(source, destination, 'app data', undefined, { warm, move: true });

      const read = (name: string) => fs.promises.readFile(path.join(destination, name), 'utf8');
      await expect(read('media/photo.bin')).resolves.toBe('photo-1');
      await expect(read('db.sqlite')).resolves.toBe('page-B');
      await expect(read('media/new.bin')).resolves.toBe('new');
      await expect(read('linked.txt')).resolves.toBe('linked');
      await expect(read('media/linked-too.txt')).resolves.toBe('linked');
      // #1215 (third round): the warm copy became the copy whole; the unchanged photo is the very copy it made
      expect((await fs.promises.stat(path.join(destination, 'media', 'photo.bin'))).ino).toBe(warmPhoto);
      await expect(fs.promises.access(warmDir)).rejects.toThrow();
      expect(warm?.counts).toMatchObject({ kept: 1, copied: 4 });
      await expect(fs.promises.access(path.join(rootDir, 'content', '.backup-quarantine'))).rejects.toThrow();
    } finally {
      vi.restoreAllMocks();
      await fs.promises.rm(rootDir, { recursive: true, force: true });
    }
  });

  // wizard-app-manager#1215 (third round): the stopped copy takes the warm copy over whole and brings it up to date
  // where it is; the result is exactly the data, whatever changed between the two.
  it.runIf(process.platform === 'linux')('brings the taken-over warm copy up to date to exactly the stopped data', async () => {
    const rootDir = await fs.promises.mkdtemp('/tmp/runtipi-backup-warm-');
    const source = path.join(rootDir, 'app-data');
    const warmDir = path.join(rootDir, 'warm');
    const destination = path.join(rootDir, 'content', 'app-data');
    const logger = createLogger();
    const manager = new BackupArchive(new FilesystemService(logger), logger);
    const realNow = Date.now();
    const big = crypto.randomBytes(2 * 1024 * 1024);
    try {
      await writeFile(path.join(source, 'media', 'a', 'kept.bin'), 'kept');
      await writeFile(path.join(source, 'media', 'b', 'gone.bin'), 'gone');
      await writeFile(path.join(source, 'media', 'b', 'stays.bin'), 'stays');
      await writeFile(path.join(source, 'turns-folder'), 'file');
      await writeFile(path.join(source, 'turns-file', 'inside.txt'), 'inside');
      await writeFile(path.join(source, 'cache', 'thumb.bin'), 'thumb');
      await fs.promises.mkdir(path.join(source, 'wal'));
      await fs.promises.writeFile(path.join(source, 'db.big'), big);
      await fs.promises.writeFile(path.join(source, 'wal', 'seg-1'), big);
      await fs.promises.chmod(path.join(source, 'media', 'a'), 0o750);
      const now = vi.spyOn(Date, 'now').mockReturnValue(realNow + 10_000);
      const warm = await manager.prestageBackupDirectory(source, warmDir);
      now.mockRestore();
      expect(warm?.folders?.has(path.join(source, 'media', 'a'))).toBe(true);

      // while the app stopped: a file deleted, types swapped, a folder now left out, a database page changed,
      // a WAL segment renamed and changed, a link made
      await fs.promises.rm(path.join(source, 'media', 'b', 'gone.bin'));
      await fs.promises.rm(path.join(source, 'turns-folder'));
      await writeFile(path.join(source, 'turns-folder', 'new.txt'), 'new');
      await fs.promises.rm(path.join(source, 'turns-file'), { recursive: true });
      await fs.promises.writeFile(path.join(source, 'turns-file'), 'now a file');
      await fs.promises.writeFile(path.join(source, 'cache', NO_BACKUP_MARKER), '');
      const changed = Buffer.from(big);
      changed.fill(7, 8192, 16384);
      await fs.promises.writeFile(path.join(source, 'db.big'), changed);
      await fs.promises.rename(path.join(source, 'wal', 'seg-1'), path.join(source, 'wal', 'seg-2'));
      const segment = await fs.promises.open(path.join(source, 'wal', 'seg-2'), 'r+');
      await segment.write(Buffer.alloc(8192, 9), 0, 8192, 4 * 8192);
      await segment.close();
      await fs.promises.symlink('media/a/kept.bin', path.join(source, 'link'));
      const listed = vi.spyOn(fs, 'readdirSync');

      await manager.stageBackupDirectory(source, destination, 'app data', undefined, { warm, move: true, checkLater: true });

      const tree = async (root: string, skip?: string): Promise<string[]> => {
        const out: string[] = [];
        const walk = async (dir: string, rel: string) => {
          for (const name of (await fs.promises.readdir(dir)).sort()) {
            const full = path.join(dir, name);
            const entry = path.posix.join(rel, name);
            if (entry === skip) continue;
            const stats = await fs.promises.lstat(full);
            if (stats.isSymbolicLink()) out.push(`${entry} -> ${await fs.promises.readlink(full)}`);
            else if (stats.isDirectory()) {
              out.push(`${entry}/ ${(stats.mode & 0o777).toString(8)}`);
              await walk(full, entry);
            } else
              out.push(
                `${entry} ${crypto
                  .createHash('sha256')
                  .update(await fs.promises.readFile(full))
                  .digest('hex')}`,
              );
          }
        };
        await walk(root, '');
        return out;
      };
      expect(await tree(destination)).toEqual(await tree(source, 'cache'));
      await expect(fs.promises.access(warmDir)).rejects.toThrow();
      expect(warm?.counts).toMatchObject({ kept: 2, synced: 2 });
      // the WAL segment's copy was found again under its new name; only the changed pages were written
      expect(warm?.counts?.bytesWritten).toBeLessThan(big.length);
      // the unchanged folder was not listed again, neither in the data nor in the copy
      const quarantineA = path.join(rootDir, 'content', '.backup-quarantine', 'app-data', 'media', 'a');
      expect(listed.mock.calls.some(([where]) => String(where) === quarantineA)).toBe(false);
    } finally {
      vi.restoreAllMocks();
      await fs.promises.rm(rootDir, { recursive: true, force: true });
    }
  });

  it.runIf(process.platform === 'linux')('never records a file changed just before the warm copy (a live database)', async () => {
    const rootDir = await fs.promises.mkdtemp('/tmp/runtipi-backup-warm-');
    const source = path.join(rootDir, 'app-data');
    const logger = createLogger();
    const manager = new BackupArchive(new FilesystemService(logger), logger);
    try {
      await writeFile(path.join(source, 'db.sqlite'), 'live');

      const warm = await manager.prestageBackupDirectory(source, path.join(rootDir, 'warm'));

      expect(warm?.files.size).toBe(0);
      await expect(fs.promises.readFile(path.join(rootDir, 'warm', 'db.sqlite'), 'utf8')).resolves.toBe('live');
    } finally {
      await fs.promises.rm(rootDir, { recursive: true, force: true });
    }
  });

  it.runIf(process.platform === 'linux')('a warm copy that fails leaves nothing behind and the stopped copy takes everything', async () => {
    const rootDir = await fs.promises.mkdtemp('/tmp/runtipi-backup-warm-');
    const logger = createLogger();
    const manager = new BackupArchive(new FilesystemService(logger), logger);
    try {
      const warm = await manager.prestageBackupDirectory(path.join(rootDir, 'missing'), path.join(rootDir, 'warm'));

      expect(warm).toBeUndefined();
      await expect(fs.promises.access(path.join(rootDir, 'warm'))).rejects.toThrow();
    } finally {
      await fs.promises.rm(rootDir, { recursive: true, force: true });
    }
  });

  // wizard-app-manager#1215: a slow warm pass (minutes for 4 GB) leaves time for a live database to change files; a
  // second pass, still while the app runs, takes only those, so the stopped copy is left with what changed last.
  it.runIf(process.platform === 'linux')('repeats a slow warm copy and copies only the files that changed', async () => {
    const rootDir = await fs.promises.mkdtemp('/tmp/runtipi-backup-warm-');
    const source = path.join(rootDir, 'app-data');
    const logger = createLogger();
    const manager = new BackupArchive(new FilesystemService(logger), logger);
    const realNow = Date.now();
    const originalCopyFile = fs.promises.copyFile;
    const copied: string[] = [];
    try {
      await writeFile(path.join(source, 'media', 'photo.bin'), 'photo');
      await writeFile(path.join(source, 'db.sqlite'), 'page-A');
      vi.spyOn(fs.promises, 'copyFile').mockImplementation(async (from, to, mode) => {
        await originalCopyFile(from, to, mode);
        copied.push(path.basename(String(to)));
        // the database writes while the first pass copies it
        if (String(to).endsWith('db.sqlite') && copied.length <= 2) await fs.promises.writeFile(path.join(source, 'db.sqlite'), 'page-B');
      });
      // pass 1 takes 10 s (repeat), pass 2 takes 1 s (done)
      const clock = [realNow + 10_000, realNow + 20_000, realNow + 30_000, realNow + 31_000];
      vi.spyOn(Date, 'now').mockImplementation(() => clock.shift() ?? realNow + 31_000);

      const warm = await manager.prestageBackupDirectory(source, path.join(rootDir, 'warm'));

      expect(copied.sort()).toEqual(['db.sqlite', 'db.sqlite', 'photo.bin']);
      expect(warm && [...warm.files.keys()].sort()).toEqual([path.join(source, 'db.sqlite'), path.join(source, 'media', 'photo.bin')]);
      await expect(fs.promises.readFile(path.join(rootDir, 'warm', 'db.sqlite'), 'utf8')).resolves.toBe('page-B');
    } finally {
      vi.restoreAllMocks();
      await fs.promises.rm(rootDir, { recursive: true, force: true });
    }
  });

  // wizard-app-manager#1215: the copy took one file at a time (~1 ms each), so a stopped app waited minutes on many files.
  it.runIf(process.platform === 'linux')('copies the files of a folder several at a time, never unbounded', async () => {
    const rootDir = await fs.promises.mkdtemp('/tmp/runtipi-backup-many-');
    const source = path.join(rootDir, 'app-data');
    const destination = path.join(rootDir, 'content', 'app-data');
    const logger = createLogger();
    const manager = new BackupArchive(new FilesystemService(logger), logger);
    const originalCopyFile = fs.promises.copyFile;
    let active = 0;
    let most = 0;
    try {
      for (let i = 0; i < 60; i++) await writeFile(path.join(source, `media/${i % 3}/f${i}.bin`), `file ${i}`);
      await writeFile(path.join(source, 'top.txt'), 'top');
      vi.spyOn(fs.promises, 'copyFile').mockImplementation(async (from, to, mode) => {
        active++;
        most = Math.max(most, active);
        await new Promise((resolve) => setTimeout(resolve, 5));
        await originalCopyFile(from, to, mode);
        active--;
      });

      await manager.stageBackupDirectory(source, destination, 'app data');

      expect(most).toBeGreaterThan(1);
      expect(most).toBeLessThanOrEqual(16);
      for (let i = 0; i < 60; i++) {
        await expect(fs.promises.readFile(path.join(destination, `media/${i % 3}/f${i}.bin`), 'utf8')).resolves.toBe(`file ${i}`);
      }
      await expect(fs.promises.readFile(path.join(destination, 'top.txt'), 'utf8')).resolves.toBe('top');
    } finally {
      vi.restoreAllMocks();
      await fs.promises.rm(rootDir, { recursive: true, force: true });
    }
  });
  // wizard-app-manager#1215 (second round): a live database's big files changed while the app stopped (Postgres writes
  // pages all over its tables at shutdown), and the stopped copy copied each of them again in full: ~90 s for Messenger.
  it.runIf(process.platform === 'linux')('brings a big changed file up to date in place, writing only the changed pages', async () => {
    const rootDir = await fs.promises.mkdtemp('/tmp/runtipi-backup-sync-');
    const source = path.join(rootDir, 'app-data');
    const destination = path.join(rootDir, 'content', 'app-data');
    const db = path.join(source, 'pg', 'table');
    const logger = createLogger();
    const manager = new BackupArchive(new FilesystemService(logger), logger);
    const realNow = Date.now();
    try {
      await writeFile(path.join(source, 'small.txt'), 'small');
      await fs.promises.mkdir(path.dirname(db), { recursive: true });
      await fs.promises.writeFile(db, crypto.randomBytes(3 * 1024 * 1024));
      const now = vi.spyOn(Date, 'now').mockReturnValue(realNow + 10_000);
      const warm = await manager.prestageBackupDirectory(source, path.join(rootDir, 'warm'));
      now.mockRestore();
      expect(warm?.files.get(db)?.blocks?.length).toBe(((3 * 1024 * 1024) / 8192) * 16);

      // the app changes two pages and grows the file, then stops
      const handle = await fs.promises.open(db, 'r+');
      await handle.write(Buffer.from('page one changed'), 0, 16, 100);
      await handle.write(Buffer.from('page two changed'), 0, 16, 2 * 1024 * 1024 + 5);
      await handle.write(crypto.randomBytes(3000), 0, 3000, 3 * 1024 * 1024);
      await handle.close();
      const copyFile = vi.spyOn(fs.promises, 'copyFile');

      await manager.stageBackupDirectory(source, destination, 'app data', undefined, { warm, move: true });

      expect((await fs.promises.readFile(path.join(destination, 'pg', 'table'))).equals(await fs.promises.readFile(db))).toBe(true);
      await expect(fs.promises.readFile(path.join(destination, 'small.txt'), 'utf8')).resolves.toBe('small');
      expect(copyFile.mock.calls.map(([from]) => String(from))).toEqual([]);
      expect(warm?.counts).toMatchObject({ kept: 1, synced: 1, copied: 0 });
      expect(warm?.counts?.bytesWritten).toBeLessThanOrEqual(3 * 8192);
    } finally {
      vi.restoreAllMocks();
      await fs.promises.rm(rootDir, { recursive: true, force: true });
    }
  });

  it.runIf(process.platform === 'linux')('keeps a big file that never stopped changing as a base and syncs it, also when it shrank', async () => {
    const rootDir = await fs.promises.mkdtemp('/tmp/runtipi-backup-sync-');
    const source = path.join(rootDir, 'app-data');
    const destination = path.join(rootDir, 'content', 'app-data');
    const db = path.join(source, 'live.sqlite');
    const logger = createLogger();
    const manager = new BackupArchive(new FilesystemService(logger), logger);
    try {
      await writeFile(path.join(source, 'keep.txt'), 'keep');
      await fs.promises.writeFile(db, crypto.randomBytes(2 * 1024 * 1024 + 123));

      // written just now: never an exact copy, but kept as a base with its page digests
      const warm = await manager.prestageBackupDirectory(source, path.join(rootDir, 'warm'));
      expect(warm?.files.get(db)?.stats).toBeUndefined();
      expect(warm?.files.get(db)?.blocks).toBeDefined();

      await fs.promises.truncate(db, 1024 * 1024 + 7);
      const handle = await fs.promises.open(db, 'r+');
      await handle.write(Buffer.from('changed'), 0, 7, 8192 * 3);
      await handle.close();

      await manager.stageBackupDirectory(source, destination, 'app data', undefined, { warm, move: true });

      expect((await fs.promises.readFile(path.join(destination, 'live.sqlite'))).equals(await fs.promises.readFile(db))).toBe(true);
      await expect(fs.promises.readFile(path.join(destination, 'keep.txt'), 'utf8')).resolves.toBe('keep');
      expect(warm?.counts?.synced).toBe(1);
    } finally {
      vi.restoreAllMocks();
      await fs.promises.rm(rootDir, { recursive: true, force: true });
    }
  });

  // wizard-app-manager#1215 (second round): a second warm pass failed on any symlink (its first pass had made it), which
  // threw the whole warm copy away and left everything for the stopped copy.
  it.runIf(process.platform === 'linux')('repeats a slow warm copy over symlinks and keeps it', async () => {
    const rootDir = await fs.promises.mkdtemp('/tmp/runtipi-backup-warm-');
    const source = path.join(rootDir, 'app-data');
    const destination = path.join(rootDir, 'content', 'app-data');
    const logger = createLogger();
    const manager = new BackupArchive(new FilesystemService(logger), logger);
    const realNow = Date.now();
    try {
      await writeFile(path.join(source, 'bridge', 'config.yaml'), 'config');
      await fs.promises.symlink('config.yaml', path.join(source, 'bridge', 'current.yaml'));
      // pass 1 takes 10 s (repeat), pass 2 takes 1 s (done)
      const clock = [realNow + 10_000, realNow + 20_000, realNow + 30_000, realNow + 31_000];
      vi.spyOn(Date, 'now').mockImplementation(() => clock.shift() ?? realNow + 31_000);

      const warm = await manager.prestageBackupDirectory(source, path.join(rootDir, 'warm'));
      vi.restoreAllMocks();

      expect(warm).toBeDefined();
      expect([...(warm?.files.keys() ?? [])]).toEqual([path.join(source, 'bridge', 'config.yaml')]);
      await manager.stageBackupDirectory(source, destination, 'app data', undefined, { warm, move: true });
      await expect(fs.promises.readlink(path.join(destination, 'bridge', 'current.yaml'))).resolves.toBe('config.yaml');
      await expect(fs.promises.readFile(path.join(destination, 'bridge', 'config.yaml'), 'utf8')).resolves.toBe('config');
    } finally {
      vi.restoreAllMocks();
      await fs.promises.rm(rootDir, { recursive: true, force: true });
    }
  });
  // wizard-app-manager#1215: Postgres renames used WAL segments for reuse; each renamed 16 MB segment was copied again in full.
  it.runIf(process.platform === 'linux')('finds the copy of a big file the app renamed and updates only its changed pages', async () => {
    const rootDir = await fs.promises.mkdtemp('/tmp/runtipi-backup-sync-');
    const source = path.join(rootDir, 'app-data');
    const destination = path.join(rootDir, 'content', 'app-data');
    const oldName = path.join(source, 'pg_wal', '0001');
    const newName = path.join(source, 'pg_wal', '0009');
    const logger = createLogger();
    const manager = new BackupArchive(new FilesystemService(logger), logger);
    const realNow = Date.now();
    try {
      await fs.promises.mkdir(path.dirname(oldName), { recursive: true });
      await fs.promises.writeFile(oldName, crypto.randomBytes(2 * 1024 * 1024));
      const now = vi.spyOn(Date, 'now').mockReturnValue(realNow + 10_000);
      const warm = await manager.prestageBackupDirectory(source, path.join(rootDir, 'warm'));
      now.mockRestore();

      await fs.promises.rename(oldName, newName);
      const handle = await fs.promises.open(newName, 'r+');
      await handle.write(Buffer.from('new record'), 0, 10, 4096);
      await handle.close();

      await manager.stageBackupDirectory(source, destination, 'app data', undefined, { warm, move: true });

      expect((await fs.promises.readFile(path.join(destination, 'pg_wal', '0009'))).equals(await fs.promises.readFile(newName))).toBe(true);
      await expect(fs.promises.readdir(path.join(destination, 'pg_wal'))).resolves.toEqual(['0009']);
      expect(warm?.counts).toMatchObject({ synced: 1, copied: 0 });
      expect(warm?.counts?.bytesWritten).toBe(8192);
    } finally {
      vi.restoreAllMocks();
      await fs.promises.rm(rootDir, { recursive: true, force: true });
    }
  });
  // Codex P2 on #1215: a warm copy that fills the disk is removed whole, so the stopped copy gets the space back.
  it.runIf(process.platform === 'linux')('drops the whole warm copy when the disk fills up', async () => {
    const rootDir = await fs.promises.mkdtemp('/tmp/runtipi-backup-sync-');
    const source = path.join(rootDir, 'app-data');
    const logger = createLogger();
    const manager = new BackupArchive(new FilesystemService(logger), logger);
    try {
      await writeFile(path.join(source, 'small.txt'), 'small');
      await fs.promises.writeFile(path.join(source, 'big.db'), crypto.randomBytes(2 * 1024 * 1024));
      vi.spyOn(manager as unknown as { syncFileFromHandle: () => Promise<never> }, 'syncFileFromHandle').mockRejectedValue(
        Object.assign(new Error('ENOSPC: no space left on device'), { code: 'ENOSPC' }),
      );

      await expect(manager.prestageBackupDirectory(source, path.join(rootDir, 'warm'))).resolves.toBeUndefined();
      await expect(fs.promises.access(path.join(rootDir, 'warm'))).rejects.toThrow();
    } finally {
      vi.restoreAllMocks();
      await fs.promises.rm(rootDir, { recursive: true, force: true });
    }
  });
});

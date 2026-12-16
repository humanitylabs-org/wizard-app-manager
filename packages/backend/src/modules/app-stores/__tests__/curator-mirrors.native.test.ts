import { execFileSync } from 'node:child_process';
import fs from 'node:fs';
import http from 'node:http';
import type { AddressInfo } from 'node:net';
import path from 'node:path';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { SOURCE_DOWNLOAD_FAILED, fetchPinnedCommit } from '../curator-mirrors';

vi.unmock('fs');
vi.unmock('node:fs');
vi.unmock('fs/promises');
vi.unmock('node:fs/promises');

// wizard-tinfoil#53: a box that could not reach GitHub for a moment failed Tinfoil's update with only
// "curator bundle unavailable" (the WizardOS mirror holds default apps only), no second try, and `wam` held the
// version back for a week. Real git here; GitHub is a local repo (or a closed port) via git's url.insteadOf.
describe('fetchPinnedCommit when GitHub does not answer', () => {
  const url = 'https://github.com/org/app';
  let tmp: string;
  let origin: string;
  let commit: string;
  let mirror: http.Server;
  let mirrorUrl: string;
  const saved = { ...process.env };

  const pointGitHubAt = (target: string) => {
    process.env.GIT_CONFIG_COUNT = '1';
    process.env.GIT_CONFIG_KEY_0 = `url.${target}.insteadOf`;
    process.env.GIT_CONFIG_VALUE_0 = 'https://github.com/org/app';
  };

  beforeEach(async () => {
    tmp = await fs.promises.mkdtemp('/tmp/wam-curator-fetch-');
    origin = path.join(tmp, 'origin');
    const work = path.join(tmp, 'work');
    const git = (cwd: string, ...args: string[]) =>
      execFileSync('git', ['-c', 'user.name=t', '-c', 'user.email=t@example.com', ...args], { cwd })
        .toString()
        .trim();
    fs.mkdirSync(work);
    git(work, 'init', '-q');
    fs.writeFileSync(path.join(work, 'wizard.md'), '---\nid: app\n---\n');
    git(work, 'add', '.');
    git(work, 'commit', '-qm', 'one');
    commit = git(work, 'rev-parse', 'HEAD');
    fs.mkdirSync(origin);
    git(origin, 'init', '-q', '--bare');
    git(work, 'push', '-q', origin, 'HEAD:refs/heads/main');
    git(origin, 'config', 'uploadpack.allowAnySHA1InWant', 'true');
    mirror = http.createServer((_q, r) => r.writeHead(404).end());
    await new Promise<void>((r) => mirror.listen(0, '127.0.0.1', r));
    mirrorUrl = `http://127.0.0.1:${(mirror.address() as AddressInfo).port}`;
  });

  afterEach(async () => {
    process.env = { ...saved };
    await new Promise((r) => mirror.close(r));
    await fs.promises.rm(tmp, { recursive: true, force: true });
  });

  it('fetches from GitHub when it answers', async () => {
    pointGitHubAt(origin);
    await expect(fetchPinnedCommit(url, commit, path.join(tmp, 'dest'), mirrorUrl, 10)).resolves.toBe(url);
    expect(fs.readFileSync(path.join(tmp, 'dest', 'wizard.md'), 'utf8')).toContain('id: app');
  });

  it('tries GitHub once more before giving up', async () => {
    const later = path.join(tmp, 'later.git');
    pointGitHubAt(later); // not there on the first try
    setTimeout(() => fs.cpSync(origin, later, { recursive: true }), 50);
    await expect(fetchPinnedCommit(url, commit, path.join(tmp, 'dest'), mirrorUrl, 1000)).resolves.toBe(url);
    expect(fs.existsSync(path.join(tmp, 'dest', 'wizard.md'))).toBe(true);
  });

  it("names GitHub's own reason, not only the mirror's, when both fail", async () => {
    pointGitHubAt('https://127.0.0.1:9/');
    const err = await fetchPinnedCommit(url, commit, path.join(tmp, 'dest'), mirrorUrl, 10).catch((e: Error) => e);
    expect(err).toBeInstanceOf(Error);
    const msg = (err as Error).message;
    expect(msg.startsWith(SOURCE_DOWNLOAD_FAILED)).toBe(true);
    expect(msg).toContain(`org/app ${commit.slice(0, 12)}`);
    expect(msg).toMatch(/127\.0\.0\.1/); // git's reason (it could not connect)
    expect(msg).toContain('curator bundle unavailable'); // the mirror's reason stays at the end
    expect(msg).not.toContain('\n');
  });
});

import fs from 'node:fs';
import fsp from 'node:fs/promises';
import path from 'node:path';
import { APP_GENERATED_COMPOSE_FILENAME, APP_REL_COMPOSE_FILENAME } from '@/common/constants';
import { extractAppUrn } from '@/common/helpers/app-helpers';
import { ConfigurationService } from '@/core/config/configuration.service';
import { FilesystemService } from '@/core/filesystem/filesystem.service';
import { LoggerService } from '@/core/logger/logger.service';
import { Injectable } from '@nestjs/common';
import { appInfoSchema, convertLegacyToYaml, dynamicComposeSchemaYaml } from '@runtipi/common/schemas';
import type { AppUrn } from '@runtipi/common/types';
import { type } from 'arktype';

/**
 * Folders inside an app's data folder that hold owner-only secrets, relative to it. setAppDataDirPermissions never
 * opens them to everyone. `data/wizard-os/grants`: the Agent Service gateway's grant keys
 * (`grants/agent-service.json`, wizard-os spec/PERMISSIONS.md layer 2), which the gateway ignores unless the file is
 * 0600; opening it on every start or update took every gateway-verified app's tools away from the agents.
 */
export const PRIVATE_APP_DATA_DIRS = ['data/wizard-os/grants'];

/**
 * Each agent's gateway folder `data/wizard-os/agents/<id>/gateway` (gateway.sock, ingress.sock). The Agent Service
 * and the agent runtime refuse it unless the folder is exactly 0700 and its sockets 0600, so opening it on an update
 * made new chats fail (503) and the agents' Messenger tools vanish (wizard-messenger#352).
 */
const AGENTS_DIR = 'data/wizard-os/agents';
const AGENT_GATEWAY = /^data\/wizard-os\/agents\/[^/]+\/gateway$/;

export const isPrivateAppDataDir = (relativePath: string) => PRIVATE_APP_DATA_DIRS.includes(relativePath) || AGENT_GATEWAY.test(relativePath);

/**
 * One app's folder that is the owner's sign-in from top to bottom, by app id (claude-connection#48). Never opened, and
 * closed at every depth on each install, start, restart and update, also when the app declares `private_data` (that
 * flag only stops the opening; it never closed what an older version had opened). On stock Runtipi wam does the same:
 * keep the list in step with wam/private_folders.py.
 */
export const PRIVATE_APP_FOLDERS: Record<string, string> = { 'wizard-claude': 'data/claude' };

/**
 * Folder exactly 0700, its regular files exactly 0600 (what the gateway requires), with `deep` at every depth; owners
 * unchanged (but what is root's goes to `owner` when given), links and
 * anything else left alone. Never opens anything to group or others. Sockets are left as their service made them
 * (0600): the walk can't open them, so it never widened them, and a chmod by path could follow a link swapped in.
 */
async function tightenPrivateDir(appDataDir: string, relativePath: string, options: { deep?: boolean; owner?: { uid: number; gid: number } } = {}) {
  const NOFOLLOW = fsp.constants.O_RDONLY | fsp.constants.O_NOFOLLOW | fsp.constants.O_NONBLOCK;
  // On Linux every step goes through the open folder, so one swapped for a link (also above the private one) is never followed.
  const through = (fh: fsp.FileHandle, p: string) => (process.platform === 'linux' ? `/proc/self/fd/${fh.fd}` : p);
  const tighten = async (p: string, mode: number, kind: 'file' | 'dir', inside?: (folder: string) => Promise<void>) => {
    const fh = await fsp.open(p, NOFOLLOW | (kind === 'dir' ? fsp.constants.O_DIRECTORY : 0)).catch(() => null);
    if (!fh) return;
    try {
      const st = await fh.stat();
      if (!(kind === 'dir' ? st.isDirectory() : st.isFile())) return;
      // Docker makes a missing bind folder as root's, and a restored backup's folders are root's too: closed like
      // that, the app itself could not use them any more.
      if (options.owner && st.uid === 0) await fh.chown(options.owner.uid, options.owner.gid);
      if ((st.mode & 0o777) !== mode) await fh.chmod(mode);
      await inside?.(through(fh, p));
    } finally {
      await fh.close();
    }
  };
  const closeInside = async (folder: string): Promise<void> => {
    const entries = await fsp.readdir(folder, { withFileTypes: true }).catch((e) => {
      if (e.code !== 'ENOENT') throw e; // a running app can remove its folder meanwhile
      return [];
    });
    for (const e of entries) {
      if (e.isFile()) await tighten(path.join(folder, e.name), 0o600, 'file');
      else if (options.deep && e.isDirectory()) await tighten(path.join(folder, e.name), 0o700, 'dir', closeInside);
    }
  };
  const enter = async (folder: string, [name = '', ...below]: string[]): Promise<void> => {
    const p = path.join(folder, name);
    if (below.length === 0) return tighten(p, 0o700, 'dir', closeInside);
    const fh = await fsp.open(p, NOFOLLOW | fsp.constants.O_DIRECTORY).catch(() => null);
    if (!fh) return;
    try {
      await enter(through(fh, p), below);
    } finally {
      await fh.close();
    }
  };
  await enter(appDataDir, relativePath.split('/'));
}

/** The private folders that exist in this app's data folder: the fixed ones plus every agent's gateway folder. */
async function privateDirsOf(appDataDir: string): Promise<string[]> {
  const out = [...PRIVATE_APP_DATA_DIRS];
  const agents = path.join(appDataDir, AGENTS_DIR);
  const st = await fsp.lstat(agents).catch(() => null);
  if (!st?.isDirectory()) return out;
  for (const e of await fsp.readdir(agents, { withFileTypes: true }).catch(() => [])) {
    if (e.isDirectory()) out.push(path.posix.join(AGENTS_DIR, e.name, 'gateway'));
  }
  return out;
}

export type AppMigration = { id: string; path: string };

@Injectable()
export class AppFilesManager {
  constructor(
    private readonly configuration: ConfigurationService,
    private readonly filesystem: FilesystemService,
    private readonly logger: LoggerService,
  ) {}

  private getInstalledAppsFolder() {
    const { directories } = this.configuration.getConfig();

    return path.join(directories.dataDir, 'apps');
  }

  public getAppPaths(appUrn: AppUrn) {
    const { directories } = this.configuration.getConfig();

    const { appStoreId, appName } = extractAppUrn(appUrn);

    return {
      appDataDir: path.join(directories.appDataDir, appStoreId, appName),
      appInstalledDir: path.join(this.getInstalledAppsFolder(), appStoreId, appName),
    };
  }

  public getAppDataHostPath(appUrn: AppUrn) {
    const { appStoreId, appName } = extractAppUrn(appUrn);
    const { appDataPath } = this.configuration.getConfig().userSettings;

    return path.join(appDataPath, 'app-data', appStoreId, appName);
  }

  public async getAppMigrations(appUrn: AppUrn): Promise<AppMigration[]> {
    const { appInstalledDir } = this.getAppPaths(appUrn);
    const directory = this.filesystem.getSafeFilePath(path.join(appInstalledDir, 'migrations'));
    const stats = await fs.promises.lstat(directory).catch((error: NodeJS.ErrnoException) => {
      if (error.code === 'ENOENT') return null;
      throw error;
    });

    if (!stats) return [];
    if (!stats.isDirectory()) throw new Error(`App migrations must be a directory: ${directory}`);

    const entries = await fs.promises.readdir(directory, { withFileTypes: true });
    const migrations: AppMigration[] = [];

    for (const entry of entries) {
      if (entry.name.endsWith('.yaml')) throw new Error(`Use the .yml extension for app migrations: ${entry.name}`);
      if (!entry.name.endsWith('.yml')) continue;

      const id = entry.name.slice(0, -4);
      if (!entry.isFile() || !/^[a-z0-9][a-z0-9._-]{0,63}$/.test(id)) {
        throw new Error(`Invalid app migration file: ${entry.name}`);
      }

      migrations.push({ id, path: path.join(directory, entry.name) });
    }

    return migrations.sort((left, right) => (left.id < right.id ? -1 : 1));
  }

  /**
   * Get the app info from the installed apps apps
   * @param id - The app id
   */
  public async getInstalledAppInfo(appUrn: AppUrn) {
    try {
      const { appInstalledDir } = this.getAppPaths(appUrn);
      const configPath = path.join(appInstalledDir, 'config.json');

      if (await this.filesystem.isFile(configPath)) {
        const configFile = await this.filesystem.readTextFile(configPath);

        const config = JSON.parse(configFile ?? '{}');
        const parsedConfig = appInfoSchema({ ...config, urn: appUrn });

        if (parsedConfig instanceof type.errors) {
          this.logger.error(`App ${appUrn} config error:`);
          this.logger.error(parsedConfig.summary);
          return null;
        }

        if (parsedConfig.available) {
          const descriptionPath = path.join(appInstalledDir, 'metadata', 'description.md');
          const description = (await this.filesystem.isFile(descriptionPath)) ? ((await this.filesystem.readTextFile(descriptionPath)) ?? '') : '';

          return { ...parsedConfig, description };
        }
      }
    } catch (_) {
      return null;
    }

    return null;
  }

  /**
   * Get the docker-compose.json file content from the installed app
   * @param appUrn - The app id
   * @returns The content of docker-compose.yml as a string, or null if not found
   */
  public async getGeneratedDockerComposeYaml(appUrn: AppUrn) {
    const { appInstalledDir } = this.getAppPaths(appUrn);
    const dockerComposePath = path.join(appInstalledDir, APP_GENERATED_COMPOSE_FILENAME);

    try {
      if (await this.filesystem.isFile(dockerComposePath)) {
        const content = await this.filesystem.readTextFile(dockerComposePath);
        return { path: dockerComposePath, content };
      }

      // Check for legacy generated file (docker-compose.yml without x-runtipi)
      const legacyPath = path.join(appInstalledDir, APP_REL_COMPOSE_FILENAME);
      if (await this.filesystem.isFile(legacyPath)) {
        const legacyContent = await this.filesystem.readYamlFile(legacyPath);
        // If it DOES NOT have x-runtipi, it is the old generated file
        if (legacyContent && typeof legacyContent === 'object' && !('x-runtipi' in legacyContent)) {
          const content = await this.filesystem.readTextFile(legacyPath);
          return { path: legacyPath, content };
        }
      }
    } catch (error) {
      this.logger.error(`Error getting ${APP_GENERATED_COMPOSE_FILENAME} for installed app ${appUrn}:`, error);
    }

    return { path: dockerComposePath, content: null };
  }

  /**
   * Get the source docker-compose.yml file content from the installed app
   * @param appUrn - The app id
   * @returns The content as a DynamicComposeSchemaYaml object and path
   */
  public async getSourceDockerComposeYaml(appUrn: AppUrn) {
    const { appInstalledDir } = this.getAppPaths(appUrn);

    // 1. Try new source name: docker-compose.yml
    const appYamlPath = path.join(appInstalledDir, APP_REL_COMPOSE_FILENAME);

    let content = null;

    try {
      if (await this.filesystem.isFile(appYamlPath)) {
        content = await this.filesystem.readYamlFile(appYamlPath);
      }
    } catch (error) {
      this.logger.error(`Error getting ${APP_REL_COMPOSE_FILENAME} for installed app ${appUrn}:`, error);
    }

    // Check if it has metadata (valid source file)
    if (content && typeof content === 'object' && 'x-runtipi' in content) {
      const compose = dynamicComposeSchemaYaml(content);

      if (compose instanceof type.errors) {
        throw new Error(`Invalid ${APP_REL_COMPOSE_FILENAME} format for app ${appUrn}.`);
      }

      return { path: appYamlPath, content: compose };
    }

    // 2. Fallback to legacy source: docker-compose.json
    const dockerComposeLegacyPath = path.join(appInstalledDir, 'docker-compose.json');

    try {
      if (await this.filesystem.isFile(dockerComposeLegacyPath)) {
        const jsonContent = await this.filesystem.readJsonFile(dockerComposeLegacyPath);

        const compose = dynamicComposeSchemaYaml(convertLegacyToYaml(jsonContent));

        if (compose instanceof type.errors) {
          this.logger.error(compose.summary);
          throw new Error(`Invalid docker-compose.json format for app ${appUrn}.`);
        }

        return { path: dockerComposeLegacyPath, content: compose };
      }
    } catch (error) {
      this.logger.error(`Error getting docker-compose.json for installed app ${appUrn}:`, error);
    }

    return { path: appYamlPath, content: null };
  }

  /**
   * Write the docker-compose.yml file to the installed app folder
   * @param appUrn - The app id
   * @param composeFile - The content of the docker-compose.yml file
   */
  public async writeDockerComposeYml(appUrn: AppUrn, composeFile: string) {
    const { appInstalledDir } = this.getAppPaths(appUrn);
    const dockerComposePath = path.join(appInstalledDir, APP_GENERATED_COMPOSE_FILENAME);

    if (!(await this.filesystem.writeTextFile(dockerComposePath, composeFile))) {
      throw new Error(`Failed to write generated docker compose file for app ${appUrn}`);
    }
  }

  public async deleteAppFolder(appUrn: AppUrn) {
    const { appInstalledDir } = this.getAppPaths(appUrn);
    return this.filesystem.removeDirectory(appInstalledDir);
  }

  public async deleteAppDataDir(appUrn: AppUrn) {
    const { appDataDir } = this.getAppPaths(appUrn);
    await this.filesystem.removeDirectory(appDataDir);
  }

  public async createAppDataDir(appUrn: AppUrn) {
    const { appDataDir } = this.getAppPaths(appUrn);
    await this.filesystem.createDirectory(appDataDir);
  }

  /**
   * Set the permissions for the app data directory
   * @param appUrn - The app id
   */
  public async hasPrivateData(appUrn: AppUrn): Promise<boolean> {
    const { content } = await this.getConfigJson(appUrn);
    // Never interpret an unreadable/invalid privacy declaration as permission to widen.
    if (!content || typeof content !== 'object' || Array.isArray(content)) {
      throw new Error(`Cannot determine data permission policy for app ${appUrn}`);
    }
    if ('private_data' in content && typeof content.private_data !== 'boolean') {
      throw new Error(`Invalid private_data policy for app ${appUrn}`);
    }
    return 'private_data' in content && content.private_data === true;
  }

  /**
   * Set the permissions for the app data directory: everything a+rwx (Runtipi's `chmod -Rf a+rwx`), except the
   * owner-only secret folders (PRIVATE_APP_DATA_DIRS and each agent's gateway folder), which are skipped and brought back to 0700 / 0600.
   * Links are never followed, as `chmod -R` does not follow them either. Apps with `private_data` are left alone, but
   * for the app's own PRIVATE_APP_FOLDERS entry, which is always closed.
   * @param appUrn - The app id
   */
  public async setAppDataDirPermissions(appUrn: AppUrn) {
    if (await this.hasPrivateData(appUrn)) return this.closePrivateFolder(appUrn);
    const { appDataDir } = this.getAppPaths(appUrn);
    const skip = PRIVATE_APP_FOLDERS[extractAppUrn(appUrn).appName];

    try {
      if (process.platform === 'linux') {
        await this.setAppDataDirPermissionsOnLinux(appDataDir, '', skip);
      } else {
        await this.setAppDataDirPermissionsOutsideLinux(appDataDir, '', skip);
      }
    } catch (error) {
      this.logger.error(`Error setting permissions for app ${appUrn}`, error);
    }
    for (const rel of await privateDirsOf(appDataDir)) {
      await tightenPrivateDir(appDataDir, rel).catch(() => {
        this.logger.error(`Error restoring private permissions for app ${appUrn}`);
      });
    }
    await this.closePrivateFolder(appUrn);
  }

  /** The app's PRIVATE_APP_FOLDERS entry: folders 0700 and files 0600 at every depth, whatever had opened them. */
  public async closePrivateFolder(appUrn: AppUrn) {
    const folder = PRIVATE_APP_FOLDERS[extractAppUrn(appUrn).appName];
    if (!folder) return;
    const { content } = await this.getConfigJson(appUrn);
    const { uid, gid } = (content ?? {}) as { uid?: unknown; gid?: unknown };
    const owner = typeof uid === 'number' && typeof gid === 'number' ? { uid, gid } : undefined;
    await tightenPrivateDir(this.getAppPaths(appUrn).appDataDir, folder, { deep: true, owner }).catch((error) => {
      this.logger.error(`Error closing the private folder of app ${appUrn}`, error);
    });
  }

  private async setAppDataDirPermissionsOnLinux(entryPath: string, relativePath = '', skip?: string): Promise<void> {
    // Wizard: owner-only secret folders are never opened (PRIVATE_APP_DATA_DIRS).
    if (isPrivateAppDataDir(relativePath) || (skip && relativePath === skip)) return;
    const openFlags = fs.constants.O_RDONLY | fs.constants.O_NOFOLLOW | fs.constants.O_NONBLOCK;
    let entryHandle: fs.promises.FileHandle;

    try {
      entryHandle = await fs.promises.open(entryPath, openFlags);
    } catch (error) {
      const errorCode = (error as NodeJS.ErrnoException).code;
      if (errorCode === 'ELOOP' || errorCode === 'ENXIO' || errorCode === 'ENOENT') {
        return;
      }
      throw error;
    }

    try {
      const entryStats = await entryHandle.stat();
      if (!entryStats.isFile() && !entryStats.isDirectory()) {
        return;
      }

      const writableMode = entryStats.mode | 0o777;
      await entryHandle.chmod(writableMode);

      if (!entryStats.isDirectory()) {
        return;
      }

      const entryHandlePath = `/proc/self/fd/${entryHandle.fd}`;
      const directory = await fs.promises.opendir(entryHandlePath);
      for await (const entry of directory) {
        const childPath = path.join(entryHandlePath, entry.name);
        await this.setAppDataDirPermissionsOnLinux(childPath, path.join(relativePath, entry.name), skip);
      }
    } finally {
      await entryHandle.close();
    }
  }

  private async setAppDataDirPermissionsOutsideLinux(entryPath: string, relativePath = '', skip?: string): Promise<void> {
    if (isPrivateAppDataDir(relativePath) || (skip && relativePath === skip)) return;
    let entryStats: fs.Stats;

    try {
      entryStats = await fs.promises.lstat(entryPath);
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code === 'ENOENT') {
        return;
      }
      throw error;
    }

    if (entryStats.isSymbolicLink() || (!entryStats.isFile() && !entryStats.isDirectory())) {
      return;
    }

    const writableMode = entryStats.mode | 0o777;
    await fs.promises.chmod(entryPath, writableMode);

    if (!entryStats.isDirectory()) {
      return;
    }

    const entries = await fs.promises.readdir(entryPath);
    for (const entry of entries) {
      const childPath = path.join(entryPath, entry);
      await this.setAppDataDirPermissionsOutsideLinux(childPath, path.join(relativePath, entry), skip);
    }
  }

  public async getAppEnv(appUrn: AppUrn) {
    const { appDataDir } = this.getAppPaths(appUrn);

    const envPath = path.join(appDataDir, 'app.env');

    let env: string | null = null;
    if (await this.filesystem.isFile(envPath)) {
      env = await this.filesystem.readTextFile(envPath);
      if (env === null) {
        throw new Error(`Failed to read app environment for ${appUrn}`);
      }
    }

    return { path: envPath, content: env };
  }

  public async writeAppEnv(appUrn: AppUrn, env: string) {
    const { appDataDir } = this.getAppPaths(appUrn);

    const envPath = path.join(appDataDir, 'app.env');

    return this.filesystem.writeTextFile(envPath, env);
  }

  /**
   * Get the user env file content
   * @param appUrn - The app id
   */
  public async getUserEnv(appUrn: AppUrn) {
    const { directories } = this.configuration.getConfig();

    const { appStoreId, appName } = extractAppUrn(appUrn);

    const userEnvFile = path.join(directories.dataDir, 'user-config', appStoreId, appName, 'app.env');
    let content = null;

    if (await this.filesystem.isFile(userEnvFile)) {
      content = await this.filesystem.readTextFile(userEnvFile);
    }

    return { path: userEnvFile, content };
  }

  /**
   * Get the user compose file content
   * @param appUrn - The app id
   */
  public async getUserComposeFile(appUrn: AppUrn) {
    const { directories } = this.configuration.getConfig();

    const { appStoreId, appName } = extractAppUrn(appUrn);

    const userComposeFile = path.join(directories.dataDir, 'user-config', appStoreId, appName, 'docker-compose.yml');
    let content = null;

    if (await this.filesystem.isFile(userComposeFile)) {
      content = await this.filesystem.readTextFile(userComposeFile);
    }

    return { path: userComposeFile, content };
  }

  /**
   * Get the config.json file content from the installed app
   * @param appUrn - The app id
   * @returns The content of config.json as a string, or null if not found
   */
  public async getConfigJson(appUrn: AppUrn) {
    const { appInstalledDir } = this.getAppPaths(appUrn);
    const configPath = path.join(appInstalledDir, 'config.json');

    let content = null;
    try {
      if (await this.filesystem.isFile(configPath)) {
        content = await this.filesystem.readJsonFile(configPath);
      }
    } catch (error) {
      this.logger.error(`Error getting config.json for installed app ${appUrn}:`, error);
    }

    return { path: configPath, content };
  }
}

# Four users (opt-in, off by default)

Splits a WizardOS box into four Linux accounts: `wizard-apps` (Docker, Runtipi, wam, app data; no blanket sudo),
`wizard-app-access` (the box's own Hermes, uid of the `hermes-agent` engine), `wizard-no-app-access` (no app access: no Docker,
no sudo, egress limited by nft) and `wizard-machine-access` (sudo only for `/usr/local/sbin/wizard-machine-access-ctl`).

| Account | What it is | Access |
|---|---|---|
| `wizard-apps` | infrastructure, not an agent | Docker, Runtipi, wam, all app data |
| `wizard-no-app-access` | No App Access | its own home and the internet; only the app ports in `/etc/wizard-users/policy` |
| `wizard-app-access` | App Access | its own home and the apps' tool ports; no app data folders, Docker or sudo |
| `wizard-machine-access` | Approved Repairs | the fixed verbs of `wizard-machine-access-ctl`; never a shell, Docker or app data |

The account decides access; the model does not. Any of them may use any model, and changing the model never changes
what the account can reach. `wizard-machine-access` is not an administrator account.

Nothing here runs unless someone asks for it:

- New box: `curl -fsSL aiwizards.com/os.sh | sudo WIZARD_FOUR_USERS=1 bash`. Without `WIZARD_FOUR_USERS=1` the
  installer does exactly what it did before (user `wizard`, `NOPASSWD:ALL`).
- Existing fresh-mode box (rootful Docker, Hermes in the `hermes-agent` app), as root:
  `bash scripts/four-users/migrate.sh`, check with `bash scripts/four-users/verify.sh` (exit code = failures),
  undo with `bash scripts/four-users/rollback.sh`. Alongside boxes and rootless Docker are refused.
  An owner not called `wizard` is named with `OLD_USER=<name>`. A migration that fails or is interrupted puts the box
  back itself; after a power cut, run it again or run `rollback.sh`.
- The owner account becomes `wizard-apps`. If it was in the `sudo` group it stays there unless `APPS_SUDO=drop` is given
  (refused when nobody else could administer the machine); `verify.sh` fails until it is out.

wam acts on the layout only when root has written `/etc/wizard-users/layout` (`wam/agent_user.py four_users_box()`);
on every other box its code paths are the ones it had before.

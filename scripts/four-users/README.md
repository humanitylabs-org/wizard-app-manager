# Four users (opt-in, off by default)

Splits a WizardOS box into four Linux accounts: `wizard-apps` (Docker, Runtipi, wam, app data; no blanket sudo),
`wizard-private` (the box's own Hermes, uid of the `hermes-agent` engine), `wizard-cloud` (cloud agent: no Docker,
no sudo, egress limited by nft) and `wizard-fixer` (sudo only for `/usr/local/sbin/wizard-fixer-ctl`).

Nothing here runs unless someone asks for it:

- New box: `curl -fsSL aiwizards.com/os.sh | sudo WIZARD_FOUR_USERS=1 bash`. Without `WIZARD_FOUR_USERS=1` the
  installer does exactly what it did before (user `wizard`, `NOPASSWD:ALL`).
- Existing fresh-mode box (rootful Docker, Hermes in the `hermes-agent` app), as root:
  `bash scripts/four-users/migrate.sh`, check with `bash scripts/four-users/verify.sh` (exit code = failures),
  undo with `bash scripts/four-users/rollback.sh`. Alongside boxes and rootless Docker are refused.

wam acts on the layout only when root has written `/etc/wizard-users/layout` (`wam/agent_user.py four_users_box()`);
on every other box its code paths are the ones it had before.

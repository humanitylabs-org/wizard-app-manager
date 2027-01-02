# From alongside to standard mode (#1839)

An alongside box runs WizardOS next to the owner's own Hermes. This moves such a box to standard mode, where the main
agent is the `hermes-agent` app in a container. These steps never delete the host Hermes' files, and change only its
settings (`wizard unlink`) and its schedules, which step 5 pauses; later updates tidy them up
([What is left on the host](#what-is-left-on-the-host)).

```sh
wam alongside --off                  # 1. apps get their data back under their own user and restart
wam bootstrap                        # 2. installs the main agent and the runtime helper (exits 1 if any failed)
wam backup move-agent --yes          # 3. history, memory and schedules move into it; every profile's jobs stay paused
wizard unlink                        # 4. the host Hermes lets go of the apps
hermes gateway stop                  #    and stays off, also after a reboot
hermes gateway uninstall             #    (`sudo hermes gateway uninstall --system` for a system service)
wam backup activate --old-is-off     # 5. resumes what was active on the host Hermes
```

Apps, their data, the Wizard home and Files stay where they are: nothing of them is copied (#1853). What the host
Hermes is told between steps 3 and 4 is not in the main agent, so do them one after the other.

`wam backup undo` reverses step 3. To go back to the host Hermes, stop the main agent with `wam app stop hermes-agent`,
then run `wam alongside` (it returns a host Hermes that was set aside), `hermes gateway install` and `wizard link`. While
the Hermes Agent app runs, `wam alongside` changes nothing and says so (#1921).

## What `move-agent` does

It copies the host Hermes' home (the one `--off` noted, or `--hermes-home DIR`) into the main agent, once. What stock
`hermes backup` leaves out (its code, caches, `node_modules`) and per-machine files such as logs stay behind. The space
check asks for the size of what is copied plus 256 MB, whatever the apps and Files take; on a disk that can share blocks
(btrfs, xfs) only the databases need room. With too little room it says how much it needs and changes nothing.

The copy is never made of hard links: both agents would then write the same files. The host's files stay where they
are for now, and what the new main agent held before is set aside until `wam backup undo`.

Moving to another machine is `wam backup export` there and `wam backup import FILE` here ([BACKUP.md](BACKUP.md)).
Those carry every app and Files, so they need room for several copies of them.

## What `--off` does

Alongside, the Agent Service (and a Claude app linked to the host's sign-in) runs as the owner: container uid 0 on
rootless Docker, the owner's uid on rootful Docker. Its files belong to that identity, while the store recipe runs as
`1000:1000`. For each such app `--off` stops it, changes the owner of exactly those files in its data folder (and in
`media/Inbox` and `media/.wizard-uploads`), and starts it without the alongside settings. Files of any other user, such
as an extra agent's home, are left alone. It also sets `mode` in `release.json` to `fresh`, which get.sh reads on a re-run.

Alongside, the apps that sign in through the agent's dashboard (Claude, ChatGPT, Tinfoil, Importer) used the host's, run
by `wizard-host-dashboard.service`. `--off` removes that service and takes its address and login out of those apps'
settings. They then use the Hermes Agent app (`http://hermes-agent:9119`) with its login, and restart. This happens as
soon as that app is installed: in `--off` when it already is, else in `wam bootstrap`. Every later update checks it
again, and `wam app update <app>` does it for one app (#1921). An address or login you set yourself is left alone. On a
box that still runs alongside, `wam app update <app>` points that app at the host's dashboard, as `wam alongside` does.

What is not done yet is kept in `~/.wizard-os/alongside-off.json`. The next `wam bootstrap` or `wam app update <app>`
finishes it, for example when the App Manager was down or a disk was full. A box switched off by an older version has no
such file: it is recognised by its Agent Service state still belonging to the owner, and repaired the same way.

`wam bootstrap` then saves the container agent's API key in the Agent Service, which until then holds the host Hermes'.
It also installs the release's agent runtime helper and connects the Agent Service to it, so making agents and the USB
phone work right away (#1917). `--off` takes the Agent Service's settings for a `wizard-agent-runtime.service` you
installed by hand away, so bootstrap stops that helper and keeps its unit as `wizard-agent-runtime.service.by-hand`.
When the Agent Service still names a helper, yours is left as it is, and bootstrap and the installer say so.

A backup made alongside holds the Agent Service's data as the owner's. `wam backup import` hands it to the recipe's user
when the box it restores onto is a standard one.

`wam backup activate` refuses while the original gateway still runs on the same box, so one gateway owns the agent.
It also pauses every schedule that is still on in the host Hermes' own files, in each of its profiles, before the main
agent resumes its copies (wizard-os#2081). A host gateway that starts again later, for example after a reboot, then
finds nothing to run or catch up on. When one can't be paused, nothing is activated. What each schedule was is kept in
the move's journal: `wam backup undo` and `wam alongside` give it back (a run missed meanwhile is not caught up on), and
`wam alongside --off` pauses it again. A box that switched with an older version gets this once, at its next update or
nightly maintenance; a schedule you made or resumed in the host Hermes after the switch is then left alone.

## What is left on the host

The container agent can't reach the host, so every WizardOS update and the nightly maintenance tidy up there (#1920).
Only a box that made this switch is touched.

- **The old Hermes home.** Once the main agent was seen healthy for 3 days, the folder is renamed to
  `~/.hermes.wizardos-old-<stamp>`, together with the commands the Hermes installer made in `~/.local/bin` (`hermes*`, and `node`, `npm` or `npx` when
  they are links into it). You get a notification with
  the date it will be deleted: 14 days after that notification. This happens only after `move-agent` and `activate`. It
  stays in its place when anything still uses it (a program, service, cron job, container, app setting, other command, link or mount)
  or when something was added to it after `activate`. It is never deleted by itself when it holds a chat or file from
  after the copy, which the main agent does not have (`config.yaml` and `.env` don't count: `wizard unlink` rewrites them; nor do the marker files a gateway leaves when it stops or
  restarts, #1996): the notification names it, and `wam host-leftovers --delete` is
  your yes. When nothing like that is left in it any more, you get a new notification with a date, 14 days later. `--keep` keeps it, `--put-back` also returns it. It returns by itself when the move is undone or the box runs
  alongside again.
- **The Backup app's host helper** (`~/.local/share/wizard-backup-bridge`) gets the files of the installed Backup release.
- **Drop-ins** of WizardOS's own services (`~/.config/systemd/user/wizard-*.d/`) are taken out.
- **Other services** on the host are only listed.
- **Human Handoff** is not installed or updated for the old Hermes any more (#1961). A copy from before stays, and its
  skill file and cleanup service count as WizardOS's, not as yours.

Replaced host files are kept in `~/.wizard-os/host-leftovers/`. A service that doesn't run on the released files gets its
own back. `wam doctor` shows what is left and why, and so does `wam host-leftovers --status`.

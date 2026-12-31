# From alongside to standard mode (#1839)

An alongside box runs WizardOS next to the owner's own Hermes. This moves such a box to standard mode, where the main
agent is the `hermes-agent` app in a container. The host Hermes' files are never changed or deleted.

```sh
wam alongside --off                  # 1. apps get their data back under their own user and restart
wam bootstrap                        # 2. installs the main agent and the runtime helper (exits 1 if any failed)
wam backup move-agent --yes          # 3. history, memory and schedules move into it; jobs stay paused
wizard unlink                        # 4. the host Hermes lets go of the apps
hermes gateway stop                  #    and stays off, also after a reboot
hermes gateway uninstall             #    (`sudo hermes gateway uninstall --system` for a system service)
wam backup activate --old-is-off     # 5. resumes what was active on the host Hermes
```

Apps, their data, the Wizard home and Files stay where they are: nothing of them is copied (#1853). What the host
Hermes is told between steps 3 and 4 is not in the main agent, so do them one after the other.

`wam backup undo` reverses step 3. `wam alongside`, then `hermes gateway install` and `wizard link`, goes back to the
host Hermes.

## What `move-agent` does

It copies the host Hermes' home (the one `--off` noted, or `--hermes-home DIR`) into the main agent, once. What stock
`hermes backup` leaves out (its code, caches, `node_modules`) and per-machine files such as logs stay behind. The space
check asks for the size of what is copied plus 256 MB, whatever the apps and Files take; on a disk that can share blocks
(btrfs, xfs) only the databases need room. With too little room it says how much it needs and changes nothing.

The copy is never made of hard links: both agents would then write the same files. The host's files stay until you
delete them, and what the new main agent held before is set aside until `wam backup undo`.

Moving to another machine is `wam backup export` there and `wam backup import FILE` here ([BACKUP.md](BACKUP.md)).
Those carry every app and Files, so they need room for several copies of them.

## What `--off` does

Alongside, the Agent Service (and a Claude app linked to the host's sign-in) runs as the owner: container uid 0 on
rootless Docker, the owner's uid on rootful Docker. Its files belong to that identity, while the store recipe runs as
`1000:1000`. For each such app `--off` stops it, changes the owner of exactly those files in its data folder (and in
`media/Inbox` and `media/.wizard-uploads`), and starts it without the alongside settings. Files of any other user, such
as an extra agent's home, are left alone. It also sets `mode` in `release.json` to `fresh`, which get.sh reads on a re-run.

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

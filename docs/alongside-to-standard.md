# From alongside to standard mode (#1839)

An alongside box runs WizardOS next to the owner's own Hermes. This moves such a box to standard mode, where the main
agent is the `hermes-agent` app in a container. The host Hermes' files are never changed or deleted.

```sh
wam backup export                    # 1. while still alongside: the host Hermes is the main agent in this file
wam alongside --off                  # 2. apps get their data back under their own user and restart
wam bootstrap                        # 3. installs the container main agent (exits 1 when any app failed)
wam backup import FILE --yes         # 4. history, memory and schedules move into it; jobs stay paused
wizard unlink                        # 5. the host Hermes lets go of the apps
hermes gateway stop                  #    and stays off, also after a reboot
hermes gateway uninstall             #    (`sudo hermes gateway uninstall --system` for a system service)
wam backup activate --old-is-off     # 6. resumes what was active at export
```

`wam backup undo` reverses step 4. `wam alongside`, then `hermes gateway install` and `wizard link`, goes back to the
host Hermes.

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

A backup made alongside holds the Agent Service's data as the owner's. `wam backup import` hands it to the recipe's user
when the box it restores onto is a standard one.

`wam backup activate` refuses while the original gateway still runs on the same box, so one gateway owns the agent.

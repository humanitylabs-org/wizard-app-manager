# External drives (wizard-os#1949)

Switch `wizard/external-drive`, off by default. The owner sets up a USB drive, and gets a checked copy of his photo library
on it, from a card in the chat. No terminal, and the agent never touches a disk.

    agent: wizard_external_drive      reads what this box can do, the drives and the progress; answers with a card line
    card in the chat                  Review opens the confirmation; later it shows the progress
    owner's device -> owner door      store-install/_external-drive (store_install.check_request)
    wam/external_drive.py             ticket, owner PIN, the job, the copy, the check
    sudo wam/external_drive_root.py   look | erase | mount | unmount, by drive id

## The owner's yes

1. `POST {"op":"review","drive","action":"erase"|"copy","photos"}` looks at the drive read-only and answers with its name,
   serial number, size, what is on it and a ticket. The ticket is for that drive, that plugging-in, that content and that
   action, and lives 15 minutes.
2. `POST {"op":"approve","ticket","pin"}` uses the ticket up. The PIN (6 to 12 digits) is asked every time and kept only as a
   salted scrypt hash in `owner-proof/owner-pin.json`. Five wrong ones lock it for 15 minutes.
3. Choosing the PIN, the first time or after forgetting it (`"new_pin": true`), works only after the drive of that ticket
   was unplugged and plugged back in (`GET ?ticket=` tells when). A program on the box, or a page in the owner's browser, can't do that.

`GET` reads, `{"op":"stop"}` stops a copy. None of these routes answers a program on the box itself.

## Which drives

What a drive is for is never guessed, and nothing but our own mount point is ever unmounted.

- **Refused:** `system` (WizardOS or swap is on it), `busy` (mounted or held by anything else, a desktop or a container
  too, or in a RAID, LVM or ZFS pool), `read_only`, `too_small`, `no_serial` (the drive itself reports none; the one lsblk
  makes up from the model doesn't count), `ambiguous` (two drives look the same), `gone` and `changed` (another drive, or
  other content, than the owner saw). Only USB drives are ever listed. The root half checks all of it again, and the
  kernel's disk sequence number before each step that writes.
- **Set up by erasing:** every other drive. An unreadable library, or photos that don't fit, is refused before the yes and
  looked at once more right before the erase.
- **Photos added without erasing:** only on a volume this Wizard made itself, which is one with a list in
  `~/.wizard-os/external-drive-copies/`.

## The copy

Originals only (`upload`, `library` in `Photos/Library`), to `Wizard Photos/<year>/<month>/<date> <id>.<ending>`, on exFAT
(Mac, Windows and Linux). Each file is hashed while it is read, and written down in that volume's list (one line per change)
before it gets its name on the drive, so a restart at any moment loses nothing. What is on the drive under a file's own name,
or half written, makes way for it and counts as free room. After the last file the drive is closed, opened again and every
new file read back. A file that doesn't match is copied once more, then reported. Nothing is ever deleted from the library
or the phone. Freeing space stays the owner's own separate step.

An unplugged drive, or a restart, in the middle of a copy: it goes on when the same drive is back. In the middle of an
erase: `interrupted`, and it needs a new yes.

However a job ends, `_end` closes the drive. The card says "You can unplug the drive now" only once the kernel confirms
that nothing holds it; until then it says not to, and the watch tries again.

## Limits

An account without passwordless sudo, or a kernel before 5.15 (no disk sequence numbers), can't set up drives, and the agent
is told so. On a box with a desktop that opens drives by itself, the owner closes the drive there first. A Mac's own guest sees no USB drives.
On an alongside box the agent runs as the same user as the App Manager, so there the PIN is no wall against it.

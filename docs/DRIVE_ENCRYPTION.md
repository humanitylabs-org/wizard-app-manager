# Encrypting data drives (wizard-os#2018, wizard-os#2025)

For a drive the owner keeps data on next to the system disk, such as a USB drive with his photo library. The system disk
itself is the install disk's job (wizard-os `spec/DISK_ENCRYPTION.md`) and is never touched here.

    wam disk drive                              which data drives there are, and what can be done with each
    wam disk drive encrypt /mnt/photos          encrypt an ext4 drive in place; its files stay
    wam disk drive setup /dev/sdb /mnt/photos   erase a drive and set it up encrypted

Home > Resources > Health names an unencrypted data drive and points here. Settings > Network & security names
every data drive after the system disk, with how it unlocks. Nothing encrypts a drive by itself.

## The owner's yes

Both commands need a terminal (they ask for root through sudo themselves), say what will happen and to which drive, and go on only after the owner typed the
word (`encrypt` or `erase`). Then the recovery key is shown once, and he types back its first 8 letters. Nothing has changed
up to that point. No option skips this. The key is not printed anywhere else, logged, or passed to a command.

## What a drive gets

- LUKS2, aes-xts-plain64, 512-bit key.
- `/etc/wizard/drives/<name>.key`: 64 random bytes, root only, on the system disk. On a box whose system disk is not
  encrypted this protects a drive that is taken without the box; the command says so.
- a `luks,nofail` line in `/etc/crypttab` and a `nofail` line in `/etc/fstab`: it opens by itself at every start. A start
  without the drive goes on after a minute; until then Docker waits, or an app would start on the empty folder.
- the recovery key in a slot of its own. On another Linux computer: `cryptsetup open /dev/sdX photos`, then type it.

## Encrypting in place

1. Key file, crypttab, fstab and the service are written. They change nothing for a plain drive.
2. The containers that use the drive stop, it is unmounted, checked and made 32 MB smaller, and `cryptsetup reencrypt
   --encrypt --init-only` writes its header. This takes minutes.
3. The drive is mounted at the same place, the containers start again (never without the drive), and `wizard-drive-<name>.service` encrypts it while it is
   in use. Health shows the percentage.
4. A drive that is being encrypted takes no second key, so until then the key file holds the recovery key. At the end the
   service gives the box a key of its own, tests it and replaces the file. From then on the recovery key is on no disk.

A failed step, or a box that goes off, before the header is written: the drive is as it was, and the key, crypttab line
and service are taken away (after a power cut the fstab line stays as written; it mounts the same drive at the same
place). After it: the drive opens at the next start and the service goes on where it was. Either way the apps that were
stopped start again once the drive is back and Docker answers; until then the service keeps trying. Unplugged while it
runs: plug it in and restart the box.

The service runs `/usr/local/lib/wizard/drive_worker.py`, a copy only root can change.

Not for: drives that are not ext4 (they can't be made smaller safely; copy the files and use `setup`), and the photo copies
of `EXTERNAL_DRIVE.md`, which are exFAT so that they open on a Mac.

## Tried

Debian 13 VM with USB drives from QEMU, 1 Jan 2027: a 3 GB ext4 drive with 21,358 files and a running container on it, in
place. The service was stopped once and the power cut once halfway; every file had the same checksum afterwards, as did one
written meanwhile. Unplugged halfway, plugged in again under another device name and restarted: it opened, went on, and Docker
started after the drive was mounted. Also a new 1.5 GB drive, a wrong answer, no terminal, and a drive a program had open.

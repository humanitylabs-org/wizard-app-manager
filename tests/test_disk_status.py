"""wam disk status (wam/disk.py): the plain Settings line for every state in wizard-os spec/DISK_ENCRYPTION.md."""
import json
import sys

import pytest

from wam import disk

SB_ON = b"\x06\x00\x00\x00\x01"
SB_OFF = b"\x06\x00\x00\x00\x00"
PCR = "ab" * 32


@pytest.fixture
def box(tmp_path, monkeypatch):
    """A fake box: /etc/wizard/disk, the chip, efivars, install-info and the commands disk.py runs."""
    d = tmp_path / "disk"; d.mkdir()
    tpm = tmp_path / "tpm"; (tpm / "pcr-sha256").mkdir(parents=True)
    efi = tmp_path / "efivars"; efi.mkdir()
    info = tmp_path / "install-info"
    monkeypatch.setattr(disk, "DISK_DIR", d)
    monkeypatch.setattr(disk, "TPM", tpm)
    monkeypatch.setattr(disk, "EFIVARS", efi)
    monkeypatch.setattr(disk, "INSTALL_INFO", info)
    monkeypatch.setattr(disk, "MAC_HOST_FILE", tmp_path / "no-mac-host.json")
    monkeypatch.setattr(disk, "MAC_GUEST_MARK", tmp_path / "no-mac-files")
    monkeypatch.setattr(disk, "BIOS_VERSION", tmp_path / "bios_version")
    monkeypatch.setattr(sys, "platform", "linux")
    calls = []
    fake = {"luks": False, "virt": "none", "meta": None, "shim": "15.8-1", "candidate": "15.8-1", "fdesetup": ""}

    def run(cmd, timeout=10):
        calls.append(cmd)
        name = cmd[0] if cmd[0] != "sudo" else cmd[2]
        if name == "findmnt":
            return 0, "/dev/mapper/wizard--vg-root\n"
        if name == "lsblk":
            tree = {"name": "/dev/mapper/wizard--vg-root", "type": "lvm", "fstype": "ext4"}
            if fake["luks"]:
                tree["children"] = [{"name": "/dev/mapper/vda3_crypt", "type": "crypt", "fstype": "LVM2_member",
                                     "children": [{"name": "/dev/vda3", "type": "part", "fstype": "crypto_LUKS",
                                                   "uuid": "u-1"}]}]
            else:
                tree = {"name": "/dev/vda1", "type": "part", "fstype": "ext4"}
            return 0, json.dumps({"blockdevices": [tree]})
        if name == "cryptsetup":
            return (0, json.dumps(fake["meta"])) if fake["meta"] else (1, "")
        if name == "systemd-detect-virt":
            return (0 if fake["virt"] != "none" else 1), fake["virt"] + "\n"
        if name == "dpkg-query":
            return 0, fake["shim"]
        if name == "apt-cache":
            return 0, f"shim-signed:\n  Installed: {fake['shim']}\n  Candidate: {fake['candidate']}\n"
        if name == "fdesetup":
            return 0, fake["fdesetup"]
        return 127, ""
    monkeypatch.setattr(disk, "_run", run)

    class Box:
        pass
    b = Box()
    b.d, b.tpm, b.efi, b.info, b.fake, b.calls, b.root = d, tpm, efi, info, fake, calls, tmp_path

    def chip_present(pcr=PCR):
        (tpm / "tpm_version_major").write_text("2\n")
        (tpm / "pcr-sha256" / "7").write_text(pcr.upper() + "\n")

    def secure_boot(on=True):
        (efi / f"SecureBoot-{disk.GLOBAL_GUID}").write_bytes(SB_ON if on else SB_OFF)

    def sealed(**extra):
        st = {"schema": 1, "encrypted": True, "chip": "tpm2", "stage": "sealed", "reason": "",
              "recovery_confirmed": True, "pcrs": [7], "pcr7_sha256": PCR, "shim_version": "15.8-1",
              "bios_version": "", "efivars_sha256": disk.efivar_hashes(efi)}
        st.update(extra)
        (d / "state.json").write_text(json.dumps(st))
        (d / "recovery-confirmed").write_text("2026-11-07T00:00:00Z\n")
    b.chip_present, b.secure_boot, b.sealed = chip_present, secure_boot, sealed
    info.write_text("installer=wizard-os-iso 0.2\n")
    return b


META = {"keyslots": {"1": {"type": "luks2"}, "2": {"type": "luks2"}},
        "tokens": {"0": {"type": "systemd-tpm2", "tpm2-pcrs": [7], "keyslots": ["1"]},
                   "1": {"type": "systemd-recovery", "keyslots": ["2"]}}}


def test_sealed_dedicated_box(box):
    box.fake["luks"] = True; box.chip_present(); box.secure_boot(); box.sealed()
    r = disk.status()
    assert r["state"] == "sealed" and r["level"] == "ok"
    assert r["line"] == "Disk encrypted, unlocks with this box's security chip"
    assert r["encrypted"] and r["chip"]["sealed"] and r["recovery_key"]["confirmed_saved"]


def test_header_read_when_root_is_allowed(box, monkeypatch):
    box.fake["luks"] = True; box.fake["meta"] = META; box.chip_present(); box.secure_boot(); box.sealed()
    monkeypatch.setattr(disk.os, "geteuid", lambda: 0)
    r = disk.status()
    assert r["header_read"] and r["chip"]["pcrs"] == [7] and r["recovery_key"]["enrolled"]


def test_settings_route_never_uses_sudo(box, monkeypatch):
    box.fake["luks"] = True; box.chip_present(); box.secure_boot(); box.sealed()
    monkeypatch.setattr(disk.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(disk.shutil, "which", lambda n: "/usr/bin/" + n)
    disk.status(allow_sudo=False)
    assert not any(c[0] == "sudo" for c in box.calls)


def test_temporary_key_overrides_everything(box):
    box.fake["luks"] = True; box.chip_present(); box.secure_boot(); box.sealed()
    (box.d / "install.key").write_text("x")
    r = disk.status()
    assert r["state"] == "not-protected-yet" and r["level"] == "error"
    assert r["line"].startswith("Not protected yet: the disk key is still stored on this box")


def test_secure_boot_off_note(box):
    box.fake["luks"] = True; box.chip_present(); box.secure_boot(False); box.sealed()
    r = disk.status()
    assert r["state"] == "sealed"
    assert r["line"] == ("Disk encrypted, unlocks with this box's security chip. "
                         "Secure Boot is off: turn it on for stronger protection.")


def test_chip_no_longer_matches(box):
    box.fake["luks"] = True; box.chip_present(pcr="cd" * 32); box.secure_boot(); box.sealed()
    r = disk.status()
    assert r["state"] == "chip-mismatch"
    assert "run `wam disk reseal` at this box" in r["line"]


def test_boot_update_since_seal_and_waiting(box):
    box.fake["luks"] = True; box.chip_present(); box.secure_boot(); box.sealed()
    (box.efi / "dbx-d719b2cb-3d3a-4596-a3bc-dad00e67656f").write_bytes(b"new revocations")
    box.fake["candidate"] = "16.0-1"
    r = disk.status()
    assert "dbx" in r["boot_updates"]["changed_since_seal"]
    assert disk.UPDATE_NOTE in r["line"] and disk.WAITING_NOTE in r["line"]


def test_shim_changed_since_seal(box):
    box.fake["luks"] = True; box.chip_present(); box.secure_boot(); box.sealed(shim_version="15.7-1")
    r = disk.status()
    assert r["boot_updates"]["changed_since_seal"] == ["shim"] and disk.UPDATE_NOTE in r["line"]


def test_no_chip_install(box):
    (box.d / "state.json").write_text(json.dumps({"encrypted": False, "chip": "none", "stage": "plain",
                                                   "reason": "no-security-chip"}))
    r = disk.status()
    assert r["state"] == "no-chip" and not r["encrypted"]
    assert r["line"] == "Not encrypted: no security chip found (it may be turned off in the firmware settings)"


def test_passphrase_only(box):
    box.fake["luks"] = True
    r = disk.status()
    assert r["state"] == "passphrase"


def test_vps(box):
    box.info.unlink(); box.fake["virt"] = "kvm"
    r = disk.status()
    assert r["state"] == "vps"
    assert r["line"] == "Not encrypted by Wizard: relies on your provider's disk encryption"


def test_plain_linux_alongside(box, tmp_path, monkeypatch):
    box.info.unlink(); box.chip_present()
    from wam import alongside
    monkeypatch.setattr(alongside, "load", lambda home: {"mode": "alongside"})
    r = disk.status(tmp_path)
    assert r["platform"] == "alongside" and r["state"] == "plain" and r["line"] == "Not encrypted"


def test_alongside_wizard_data_volume(box, tmp_path, monkeypatch):
    box.info.unlink(); box.fake["luks"] = True; box.chip_present(); box.secure_boot()
    box.sealed(scope="wizard-data", mount="/srv/wizard-data")
    from wam import alongside
    monkeypatch.setattr(alongside, "load", lambda home: {"mode": "alongside"})
    r = disk.status(tmp_path)
    assert r["state"] == "sealed-wizard-data"
    assert r["line"] == "Wizard data encrypted, unlocks with this box's security chip"
    assert ["findmnt", "-no", "SOURCE", "--target", "/srv/wizard-data"] in box.calls


@pytest.mark.parametrize("out,state,line", [
    ("FileVault is On.\n", "mac-on", "Protected by FileVault on this Mac"),
    ("FileVault is Off.\n", "mac-off", "Not encrypted: FileVault is off on this Mac"),
    ("", "mac-unknown", "Couldn't check FileVault on this Mac"),
])
def test_mac(box, monkeypatch, out, state, line):
    monkeypatch.setattr(sys, "platform", "darwin"); box.fake["fdesetup"] = out
    r = disk.status()
    assert (r["state"], r["line"]) == (state, line)


def test_mac_guest_reads_host_file(box, monkeypatch):
    host = box.root / "host.json"; host.write_text(json.dumps({"filevault": "off"}))
    monkeypatch.setattr(disk, "MAC_HOST_FILE", host)
    r = disk.status()
    assert r["platform"] == "mac-guest" and r["state"] == "mac-off"


def volume(name="Macintosh HD", holds=("wizard", "files"), startup=True, encrypted=True):
    return {"name": name, "holds": list(holds), "startup": startup, "encrypted": encrypted}


MAC_HD = volume(holds=["wizard"])


@pytest.mark.parametrize("host, state, level, line, value", [
    ({"filevault": "on", "volumes": [volume()]}, "mac-on", "ok",
     "Protected by FileVault on this Mac. Macintosh HD holds your Wizard and your shared folder.", "FileVault on"),
    ({"filevault": "off", "volumes": [volume(encrypted=False)]}, "mac-off", "warn",
     "Not encrypted: FileVault is off on this Mac. Macintosh HD holds your Wizard and your shared folder.", "FileVault off"),
    ({"filevault": "on", "volumes": [MAC_HD, volume("T7", ["files"], False, False)]}, "mac-drive-off", "warn",
     "Not encrypted: FileVault is on for this Mac, but it doesn't cover another drive. Macintosh HD holds your Wizard, "
     "T7 (not encrypted) holds your shared folder.", "Drive not encrypted"),
    ({"filevault": "on", "volumes": [MAC_HD, volume("T7", ["files"], False, True)]}, "mac-drive-on", "ok",
     "Encrypted: FileVault is on for this Mac, and the other drive has its own encryption. Macintosh HD holds your Wizard, "
     "T7 (encrypted) holds your shared folder.", "FileVault on, drive encrypted"),
    ({"filevault": "on", "volumes": [MAC_HD, volume("nas", ["files"], False, None)]}, "mac-drive-unknown", "warn",
     "FileVault is on for this Mac, but it couldn't check another drive. Macintosh HD holds your Wizard, "
     "nas (couldn't check) holds your shared folder.", "Couldn't check a drive"),
])
def test_mac_guest_names_the_drives(box, monkeypatch, tmp_path, host, state, level, line, value):
    """try-wizard#494: the line and the Health row say FileVault on or off, and which volume holds what."""
    f = box.root / "host.json"; f.write_text(json.dumps(host))
    monkeypatch.setattr(disk, "MAC_HOST_FILE", f)
    r = disk.status()
    assert (r["state"], r["level"], r["line"]) == (state, level, line)
    assert r["encrypted"] is (None if state == "mac-drive-unknown" else level == "ok")
    from wam import backup_health
    row, = backup_health.status(tmp_path)["checks"]
    assert (row["key"], row["status"], row["value"]) == ("mac-encryption", level, value)
    assert row["detail"].startswith(line)


@pytest.mark.parametrize("volumes", [None, "x", ["x", {}, {"name": "T7"}, {"name": "", "holds": ["files"]}, {"name": "T7", "holds": None}]])
def test_mac_guest_with_odd_volumes_still_says_filevault(box, monkeypatch, volumes):
    f = box.root / "host.json"; f.write_text(json.dumps({"filevault": "on", "volumes": volumes}))
    monkeypatch.setattr(disk, "MAC_HOST_FILE", f)
    assert disk.status()["line"] == "Protected by FileVault on this Mac"


def test_no_health_row_until_a_mac_says_something(box, tmp_path):
    from wam import backup_health
    box.info.unlink(); box.fake["virt"] = "apple"   # a Mac guest whose Mac app doesn't send it (its switch is off)
    assert backup_health.status(tmp_path)["checks"] == []
    assert disk.status()["line"] == "Couldn't check FileVault on this Mac"


def test_public_shape_has_no_devices_or_hashes(box):
    box.fake["luks"] = True; box.chip_present(); box.secure_boot(); box.sealed()
    pub = json.dumps(disk.public(disk.status()))
    assert "/dev/" not in pub and PCR not in pub and "efivars" not in pub
    assert json.loads(pub)["line"] == "Disk encrypted, unlocks with this box's security chip"


def test_status_never_writes(box):
    box.fake["luks"] = True; box.chip_present(); box.secure_boot(); box.sealed()
    before = sorted((p.name, p.stat().st_mtime_ns) for p in box.d.iterdir())
    disk.status(); disk.describe(disk.status())
    assert sorted((p.name, p.stat().st_mtime_ns) for p in box.d.iterdir()) == before
    assert not any(c[0] in ("cryptsetup",) and "open" in c for c in box.calls)


def test_gateway_admits_the_disk_route_only_as_get_settings_route():
    from wam import store_install as si
    assert si.gateway_path_ok("/_disk") and "_disk" in si.GATEWAY_CONTROL
    assert not si.gateway_path_ok("/_disk/anything")


def test_try_wizard_guest_on_a_mac_is_never_called_a_vps(box, tmp_path, monkeypatch):
    """Apple's VM (try-wizard) without the host's FileVault file yet: say plainly it could not check, not 'provider'."""
    box.info.unlink(); box.fake["virt"] = "apple"
    st = disk.status(allow_sudo=False)
    assert st["platform"] == "mac-guest" and st["line"] == "Couldn't check FileVault on this Mac"
    box.fake["virt"] = "kvm"
    (tmp_path / "no-mac-files").mkdir()
    assert disk.status(allow_sudo=False)["platform"] == "mac-guest"


def test_no_chip_on_any_linux_box_says_so(box, tmp_path, monkeypatch):
    box.info.unlink()
    from wam import alongside
    monkeypatch.setattr(alongside, "load", lambda home: {"mode": "alongside"})
    r = disk.status(tmp_path)
    assert r["state"] == "no-chip"
    assert r["line"] == "Not encrypted: no security chip found (it may be turned off in the firmware settings)"


SBAT_RT = f"SbatLevelRT-{disk.SHIM_LOCK_GUID}"


def test_sbat_is_read_from_shims_runtime_copy(box):
    """SbatLevel is boot-services only; the installer's seal hashes SbatLevelRT under the SbatLevel name."""
    box.fake["luks"] = True; box.chip_present(); box.secure_boot()
    (box.efi / SBAT_RT).write_bytes(b"sbat,1,2024010900\n")
    (box.efi / "SbatLevel-605dab50-e046-4300-abb6-3dd810dd8b23").write_bytes(b"ignored")
    box.sealed()
    assert disk.efivar_hashes(box.efi)["SbatLevel"] == disk.hashlib.sha256(b"sbat,1,2024010900\n").hexdigest()
    assert disk.UPDATE_NOTE not in disk.status()["line"]
    (box.efi / SBAT_RT).write_bytes(b"sbat,1,2025051000\n")
    assert disk.status()["line"].endswith(disk.UPDATE_NOTE)


def test_secure_boot_variables_are_pinned_to_their_guid(box):
    (box.efi / "db-d719b2cb-3d3a-4596-a3bc-dad00e67656f").write_bytes(b"db")
    (box.efi / "db-00000000-0000-0000-0000-000000000000").write_bytes(b"someone else's db")
    (box.efi / f"dbx-{disk.IMAGE_SECURITY_GUID}").write_bytes(b"dbx")
    h = disk.efivar_hashes(box.efi)
    assert h["db"] == disk.hashlib.sha256(b"db").hexdigest() and h["dbx"] == disk.hashlib.sha256(b"dbx").hexdigest()
    assert h["PK"] == ""


def test_btrfs_and_bind_sources_are_followed_to_the_device(box, monkeypatch):
    seen = []
    def run(cmd, timeout=10):
        seen.append(cmd)
        if cmd[0] == "findmnt":
            return 0, "/dev/mapper/root_crypt[/@home]\n"
        if cmd[0] == "lsblk":
            return 0, json.dumps({"blockdevices": [{"name": "/dev/mapper/root_crypt", "fstype": "btrfs", "children": [
                {"name": "/dev/nvme0n1p3", "fstype": "crypto_LUKS", "uuid": "u-9"}]}]})
        return 127, ""
    monkeypatch.setattr(disk, "_run", run)
    assert disk.crypt_parents("/home") == [{"device": "/dev/nvme0n1p3", "uuid": "u-9"}]
    assert seen[1][-1] == "/dev/mapper/root_crypt"


def test_bios_version_padding_is_not_a_firmware_update(box):
    box.fake["luks"] = True; box.chip_present(); box.secure_boot()
    (box.root / "bios_version").write_text("1.02  \n")
    box.sealed(bios_version="1.02  ")
    assert disk.UPDATE_NOTE not in disk.status()["line"]
    (box.root / "bios_version").write_text("1.03\n")
    assert disk.status()["line"].endswith(disk.UPDATE_NOTE)


def test_unreadable_disk_state_on_a_dedicated_box_is_unknown_not_a_guess(box, monkeypatch):
    real = disk.os.access
    monkeypatch.setattr(disk.os, "access", lambda p, m: False if str(p) == str(box.d) else real(p, m))
    (box.d / "install.key").write_text("k")
    r = disk.status()
    assert r["state"] == "unknown" and r["line"] == "Couldn't check disk encryption on this box"
    assert disk.describe({**r, "disks": [{"label": "System disk", "value": "x"}]}).endswith("System disk: x.")


# --- every disk in Health (wizard-os#2018) ------------------------------------------------------------------------------

def _part(name, fstype, mounts=(), children=(), type="part", uuid=""):
    return {"name": name, "kname": name, "type": type, "fstype": fstype, "uuid": uuid, "mountpoints": list(mounts) or [None],
            "children": list(children)}


def _disk(name, *children, model="", vendor=""):
    return {**_part(name, None, children=children, type="disk"), "model": model, "vendor": vendor}


ROOT_PLAIN = _disk("nvme0n1", _part("nvme0n1p1", "vfat", ["/boot/efi"]), _part("nvme0n1p2", "ext4", ["/"]), model="Kingston")
ROOT_LUKS = _disk("nvme0n1", _part("nvme0n1p1", "vfat", ["/boot/efi"]), _part("nvme0n1p2", "ext4", ["/boot"]),
                  _part("nvme0n1p3", "crypto_LUKS", uuid="u-1", children=[_part("nvme0n1p3_crypt", "LVM2_member", type="crypt", children=[
                      _part("vg-root", "ext4", ["/"], type="lvm"), _part("vg-swap", "swap", ["[SWAP]"], type="lvm")])]))
PHOTOS = [_part("photos", "ext4", ["/srv/photos"], type="crypt")]


@pytest.fixture
def health(box, monkeypatch, tmp_path):
    monkeypatch.setattr(disk, "CRYPTTAB", tmp_path / "crypttab")
    monkeypatch.setattr(disk, "FSTAB", tmp_path / "fstab")
    other = disk._run

    def rows(*tops, crypttab="", fstab=""):
        (tmp_path / "crypttab").write_text(crypttab)
        (tmp_path / "fstab").write_text(fstab)
        monkeypatch.setattr(disk, "_run", lambda cmd, timeout=10: (0, json.dumps({"blockdevices": tops}))
                            if cmd[0] == "lsblk" and "-s" not in cmd else other(cmd, timeout))
        full = disk.health_rows(tmp_path)
        assert all(len(r["value"]) < 24 for r in full), "on a phone a longer value pushes the label out"
        return [(r["label"], r["status"], r["value"]) for r in full], full
    return rows


def test_an_unencrypted_system_disk_is_reported_with_its_fix(box, health):
    box.chip_present()
    short, full = health(ROOT_PLAIN)
    assert short == [("System disk", "warn", "not encrypted")]
    assert "reinstall this computer from the WizardOS install disk, version 0.3 or newer" in full[0]["detail"]
    assert "restore the backup" in full[0]["detail"]


def test_a_box_from_an_install_disk_before_encryption_is_told_plainly(box, health):
    box.d.rmdir(); box.chip_present()          # 0.2 wrote install-info and no /etc/wizard/disk
    assert disk.status()["state"] == "plain"
    assert health(ROOT_PLAIN)[0] == [("System disk", "warn", "not encrypted")]


def test_the_wizard_data_volumes_seal_says_nothing_about_the_system_disk(box, health):
    box.fake["luks"] = True; box.chip_present(); box.secure_boot(); box.sealed(scope="wizard-data")
    for option, how in (("luks", "asks for a passphrase"), ("luks,tpm2-device=auto", "unlocks with this box's security chip")):
        short, full = health(ROOT_LUKS, crypttab=f"nvme0n1p3_crypt UUID=u-1 none {option}\n")
        assert short == [("System disk", "ok", "encrypted")] and how in full[0]["detail"]


def test_an_encrypted_box_and_its_data_drives(box, health):
    box.fake["luks"] = True; box.chip_present(); box.secure_boot(); box.sealed()
    short, full = health(
        ROOT_LUKS, _disk("sda", _part("sda1", "crypto_LUKS", uuid="AB-2", children=PHOTOS), vendor="Samsung", model="T7"),
        _disk("sdb", _part("sdb1", "ext4", ["/mnt/more"]), vendor="ATA     ", model="WDC"),
        crypttab="# data\nphotos UUID=ab-2 /etc/wizard/photos.key luks,nofail\n")
    assert short == [("System disk", "ok", "encrypted"), ("Data drive Samsung T7", "ok", "encrypted"),
                     ("Data drive WDC", "warn", "not encrypted")]
    assert [r["detail"].rstrip(".") for r in full[:2]] == ["Disk encrypted, unlocks with this box's security chip",
                                                           "Samsung T7. Unlocks with a key file on the system disk"]
    assert len({r["key"] for r in full}) == 3


@pytest.mark.parametrize("line,how", [("photos UUID=u-2 none luks\n", "Asks for a passphrase."),
                                        ("x UUID=u-2 none luks,tpm2-device=auto\n", "Unlocks with this box's security chip."),
                                        ("", "")])
def test_how_a_data_drive_unlocks(box, health, line, how):
    drive = _disk("sda", _part("sda1", "crypto_LUKS", uuid="u-2", children=PHOTOS))
    short, full = health(ROOT_PLAIN, drive, crypttab=line)
    assert short[1] == ("Data drive sda", "ok", "encrypted") and full[1]["detail"] == f"sda. {how}".strip()


def test_plain_swap_beside_an_encrypted_root_is_only_partly(box, health):
    box.fake["luks"] = True; box.chip_present(); box.secure_boot(); box.sealed()
    half = {**ROOT_LUKS, "children": [*ROOT_LUKS["children"], _part("nvme0n1p4", "swap", ["[SWAP]"])]}
    assert health(half)[0] == [("System disk", "warn", "partly encrypted")]


def test_an_encrypted_home_beside_a_plain_root_is_only_partly(box, health):
    half = _disk("nvme0n1", _part("p1", "ext4", ["/"]), _part("p2", "crypto_LUKS", uuid="u-3", children=[
        _part("home", "ext4", ["/home"], type="crypt")]))
    assert health(half)[0] == [("System disk", "warn", "partly encrypted")]


def test_swap_on_a_random_key_counts_as_encrypted(box, health):
    box.fake["luks"] = True; box.chip_present(); box.secure_boot(); box.sealed()
    swap = _part("nvme0n1p4", None, children=[_part("swap_crypt", "swap", ["[SWAP]"], type="crypt")])
    short, full = health({**ROOT_LUKS, "children": [swap, *ROOT_LUKS["children"]]},
                         crypttab="swap_crypt /dev/nvme0n1p4 /dev/urandom swap\n")
    assert short == [("System disk", "ok", "encrypted")] and "security chip" in full[0]["detail"]


@pytest.mark.parametrize("fields,how", [("none luks,tpm2-device=auto", "unlocks with this box's security chip"),
                                        ("/etc/k luks", "unlocks with a key file"), ("none luks", "asks for a passphrase")])
def test_a_box_encrypted_by_its_owner_says_how_it_unlocks(box, health, fields, how):
    box.info.unlink(); box.fake["luks"] = True; box.chip_present()      # not our installer: nothing on record
    short, full = health(ROOT_LUKS, crypttab=f"nvme0n1p3_crypt UUID=u-1 {fields}\n")
    assert short == [("System disk", "ok", "encrypted")] and how in full[0]["detail"]


def test_a_stick_plugged_in_for_a_moment_is_not_the_boxs(box, health):
    stick = _disk("sdc", _part("sdc1", "exfat", ["/run/wizard-os/external-drive"]))
    desk = _disk("sdd", _part("sdd1", "vfat", ["/media/me/STICK"]))
    assert len(health(ROOT_PLAIN, stick, desk, _disk("sde"))[0]) == 1
    assert len(health(ROOT_PLAIN, desk, fstab="UUID=1 /media/me/STICK vfat defaults 0 0\n")[0]) == 2


def test_settings_names_the_data_drives_and_how_they_unlock(box, health, tmp_path):
    """wizard-os#2025: Settings spoke of the system disk only, so an encrypted USB drive was nowhere on that page."""
    box.fake["luks"] = True; box.chip_present(); box.secure_boot(); box.sealed()
    t7 = _disk("sda", _part("sda1", "crypto_LUKS", uuid="u-2", children=PHOTOS), vendor="Samsung", model="T7")
    crypttab = "photos UUID=u-2 /etc/wizard/drives/photos.key luks,nofail\n"
    system = "Disk encrypted, unlocks with this box's security chip"
    health(ROOT_LUKS)
    assert disk.settings(tmp_path) == disk.public(disk.status()) and disk.settings(tmp_path)["line"] == system
    health(ROOT_LUKS, t7, crypttab=crypttab)
    res = disk.settings(tmp_path)
    assert res["level"] == "ok"
    assert res["line"] == f"{system}. Data drive Samsung T7: encrypted, unlocks with a key file on the system disk"
    health(ROOT_LUKS, t7, _disk("sdb", _part("sdb1", "ext4", ["/mnt/more"]), model="WDC"), crypttab=crypttab)
    res = disk.settings(tmp_path)
    assert res["level"] == "warn" and res["line"].startswith(f"{system}. Data drive WDC: not encrypted. Data drive Sam")


def test_settings_line_fits_and_says_where_the_other_drives_are(box, health, tmp_path):
    box.chip_present()
    many = [_disk(f"sd{x}", _part(f"sd{x}1", "ext4", [f"/mnt/{x}"]), model="Long Drive Name " * 5) for x in "abcdef"]
    health(ROOT_PLAIN, *many)
    line = disk.settings(tmp_path)["line"]
    assert len(line) <= 300 and line.endswith("More drives: Home > Resources > Health.")


def test_settings_keeps_the_system_line_when_the_drives_cannot_be_read(box, monkeypatch, tmp_path):
    monkeypatch.setattr(disk, "disks", lambda: 1 / 0)
    assert disk.settings(tmp_path)["line"] == disk.status()["line"]


def test_a_vps_is_told_but_never_nagged(box, health):
    box.info.unlink(); box.fake["virt"] = "kvm"
    assert health(ROOT_PLAIN)[0] == [("System disk", "ok", "not encrypted by Wizard")]


def test_a_failing_disk_check_never_takes_the_other_health_rows(monkeypatch, tmp_path):
    from wam import backup_health
    monkeypatch.setattr(disk, "status", lambda *a, **k: 1 / 0)
    assert backup_health.status(tmp_path)["available"] is True

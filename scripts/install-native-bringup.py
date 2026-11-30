#!/usr/bin/env python3
import argparse
import datetime
import hashlib
import importlib.util
import io
import json
import os
import shutil
from pathlib import Path
import plistlib
import subprocess
import sys
import tempfile
import tarfile
import time
import tomllib


SPEC = importlib.util.spec_from_file_location("native_stage", Path(__file__).with_name("stage-native-bringup.py"))
STAGE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(STAGE)


def _gate():
    """The one place a protected replacement is decided, shared with every other writer in the repository."""
    spec = importlib.util.spec_from_file_location("boot_chain_io", Path(__file__).with_name("boot-chain-io.py"))
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


GATE = _gate()


PHONE = Path("/Volumes/EFIESP")
BACKUP_VOLUME = Path("/Volumes/bludssd")
# The host decides how a mounted volume is identified. macOS uses diskutil; Windows uses the
# storage cmdlets, which expose the same two GUIDs (mount-manager volume GUID and GPT partition
# GUID) plus the bus type. Read at call time, so a test can force either backend.
HOST = "windows" if os.name == "nt" else "macos"
FILES = {
    "EFI/BOOT/BOOTAA64.EFI", "EFI/UniXNU/UniXNU.efi", "EFI/UniXNU/Drivers/DarwinBoot.efi",
    "EFI/UniXNU/Drivers/LumiaGpuPower.efi", "EFI/UniXNU/Payloads/kernel.macho",
    "EFI/UniXNU/Payloads/kernel.macho.adt", "EFI/UniXNU/unixnu.toml",
}
CRITICAL = {
    "UEFI.elf": "00420de94f7a1ff3d2056c51ba856298cec10655c9840341114c518f19410c9f",
    "EFI/boot/BootShim.efi": "3b3c7a7f676c297b6035d63b2e3630e012d6223ab9ebb3ab36b76e9884531a3d",
    "EFI/boot/bootarm.efi": "e003475624d425723ac821a02bed50d0d740faed0552a652390c1dae43308509",
    "EFI/Microsoft/BOOT/BCD": "127c7154f1261b2cf8f6422222f80836b77655ede360edaec1c6318954f17759",
    "EFI/boot/BOOTAA64.EFI": "b782ee89bb670a62bf48de079554b94d43c22944ed24add723d93aac82ee34fc",
}


def digest(data):
    return hashlib.sha256(data).hexdigest()


def phone_file(name):
    return PHONE / ("EFI/boot/BOOTAA64.EFI" if name.casefold() == "efi/boot/bootaa64.efi" else name)


def sync():
    """Flush pending writes. os.sync exists on POSIX and macOS only."""
    if hasattr(os, "sync"):
        os.sync()


WINDOWS_VOLUME_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$path = '__PATH__'
$letter = (Split-Path -Qualifier $path).TrimEnd(':')
$partition = Get-Partition -DriveLetter $letter
$volume = Get-Volume -DriveLetter $letter
$disk = Get-Disk -Number $partition.DiskNumber
function GuidOf($value) {
  if ($null -eq $value) { return '' }
  $text = [string]$value
  $match = [regex]::Match($text, '\{[0-9a-fA-F-]{36}\}')
  if ($match.Success) { return $match.Value.Trim('{','}') }
  return $text.Trim('{','}')
}
[pscustomobject]@{
  DriveLetter    = "${letter}:"
  FileSystemType = [string]$volume.FileSystemType
  Size           = [long]$volume.Size
  FreeSpace      = [long]$volume.SizeRemaining
  Label          = [string]$volume.FileSystemLabel
  VolumeGuid     = GuidOf $volume.UniqueId
  PartitionGuid  = GuidOf $partition.Guid
  DiskNumber     = [int]$disk.Number
  DiskSize       = [long]$disk.Size
  BusType        = [string]$disk.BusType
  MediaType      = [string]$disk.MediaType
  IsBoot         = [bool]$disk.IsBoot
} | ConvertTo-Json -Compress
"""


def windows_volume_info(path):
    """Size, filesystem, bus and the two GUIDs of the volume a drive letter is mounted from."""
    drive = Path(path).drive or str(path)
    script = WINDOWS_VOLUME_SCRIPT.replace("__PATH__", drive.replace("'", "''"))
    result = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                            capture_output=True, text=True)
    if result.returncode != 0:
        raise ValueError(f"cannot read the volume at {path}: {(result.stderr or result.stdout).strip()}")
    return json.loads(result.stdout)


def disk_info(device):
    if HOST == "windows":
        return windows_volume_info(device)
    return plistlib.loads(subprocess.check_output(["diskutil", "info", "-plist", str(device)]))


def measured_phone(volume_uuid, partition_uuid):
    if HOST == "windows":
        return measured_phone_windows(partition_uuid)
    volume = disk_info(PHONE)
    whole = disk_info("/dev/" + volume["ParentWholeDisk"])
    if volume.get("VolumeUUID") != volume_uuid or volume.get("DiskUUID") != partition_uuid or \
        volume.get("FilesystemType") != "msdos" or volume.get("MountPoint") != str(PHONE) or \
        volume.get("TotalSize") != 33276416 or not volume.get("Writable") or \
        whole.get("TotalSize") != 31268536320 or whole.get("MediaName") != "Phone MMC Stor" or \
        whole.get("BusProtocol") != "USB" or whole.get("Internal"):
        raise ValueError("connected device is not the explicitly identified Lumia EFIESP")
    return volume, whole


def measured_phone_windows(partition_uuid):
    """The same identity, read through the Windows storage cmdlets.

    The GPT partition GUID is the one diskutil calls DiskUUID and it is compared when the operator
    supplies it. The mount-manager volume GUID is not the FAT serial number diskutil reports, so
    --volume-uuid cannot be matched here; size, FAT and the USB bus are checked instead, and
    phone_identity() then compares the five boot files' SHA-256 values, which is the strongest
    part of the identity on either host.
    """
    info = disk_info(PHONE)
    if info.get("FileSystemType") not in ("FAT", "FAT32"):
        raise ValueError(f"{PHONE} is {info.get('FileSystemType')}, not a FAT volume")
    if info.get("Size") != 33276416:
        raise ValueError(f"{PHONE} is {info.get('Size')} bytes, not the measured 33276416")
    if (info.get("BusType") or "").casefold() != "usb":
        raise ValueError(f"{PHONE} is on a {info.get('BusType')} disk, not USB")
    if info.get("IsBoot"):
        raise ValueError(f"{PHONE} is the boot volume; that is not the phone")
    if partition_uuid and str(info.get("PartitionGuid") or "").casefold() != partition_uuid.casefold():
        raise ValueError(f"{PHONE} partition GUID is {info.get('PartitionGuid')}, not {partition_uuid}")
    volume = {"DeviceIdentifier": f"Windows volume {info['DriveLetter']}",
              "TotalSize": info["Size"], "FreeSpace": info["FreeSpace"],
              "FilesystemType": "msdos", "MountPoint": str(PHONE), "Writable": True,
              "VolumeUUID": info.get("VolumeGuid"), "DiskUUID": info.get("PartitionGuid"),
              "ParentWholeDisk": f"disk{info['DiskNumber']}"}
    whole = {"DeviceIdentifier": f"disk{info['DiskNumber']}", "TotalSize": info.get("DiskSize"),
             "MediaName": info.get("Label"), "BusProtocol": info.get("BusType"),
             "Internal": (info.get("MediaType") or "").casefold() == "fixed"}
    return volume, whole


def backup_root_ok(backup_root, whole):
    """The backup has to survive the phone: a different volume by construction, resolved through any link.

    The letter is not enough on its own. A junction or a symlink under a different letter can land inside the phone's
    volume, and then the "verified backup" dies with the thing it exists to restore -- the same defect the boot-chain gate
    refuses for a single object. So the resolved paths must not nest, and the host-specific separation still has to hold.
    """
    raw_backup = backup_root
    raw_phone = PHONE
    backup_root = Path(backup_root)
    phone = Path(PHONE)
    if HOST == "windows":
        # A path without a drive cannot be shown to be a different volume, so it is refused
        # rather than guessed at. The drive is read from the caller's path object: a PureWindowsPath keeps its drive on a POSIX host,
        # while Path() would drop it and make every Windows answer "no drive".
        backup_drive = (getattr(raw_backup, "drive", "") or "").casefold()
        phone_drive = (getattr(raw_phone, "drive", "") or "").casefold()
        if not (backup_drive and phone_drive and backup_drive != phone_drive):
            return False
    else:
        # Only a backup volume that is actually mounted can be identified. When it is, the backup must live under it and the two must
        # not share a whole disk; when it is not mounted, the callers that matter already refuse, and the nesting check below is what
        # protects the recovery file.
        if BACKUP_VOLUME.exists():
            if not Path(os.path.realpath(backup_root)).is_relative_to(BACKUP_VOLUME.resolve()):
                return False
            if disk_info(BACKUP_VOLUME)["ParentWholeDisk"] == whole["DeviceIdentifier"]:
                return False
    resolved_backup = Path(os.path.realpath(backup_root))
    resolved_phone = Path(os.path.realpath(phone))
    return not (resolved_backup == resolved_phone or resolved_phone in resolved_backup.parents)


def backup_object(destination, backup):
    """A byte copy of one protected object, hash-named, so an authorised replacement has recovery material of its own.

    The volume archive records the ESP as a whole; the gate decides about one object at a time and needs that object's bytes.
    A file whose name already claims this hash is verified rather than overwritten, so re-running an install cannot destroy the
    recovery file the first run left.
    """
    destination = Path(destination)
    if not destination.is_file():
        return None
    data = destination.read_bytes()
    expected = digest(data)
    kept = Path(backup) / "objects" / f"{destination.name}.{expected[:12]}.before"
    kept.parent.mkdir(parents=True, exist_ok=True)
    if kept.is_file():
        if digest(kept.read_bytes()) != expected:
            raise ValueError(f"recovery material at {kept} is not the object it is named for; refusing to overwrite it")
        return kept
    shutil.copy2(destination, kept)
    if digest(kept.read_bytes()) != expected:
        raise ValueError(f"the copy at {kept} does not hash to {destination}")
    return kept


def authorise_object(destination, backup, args, *, delete=False, replace=None):
    """Ask the gate about one object, with that object's own recovery copy and the run's reason.

    The install keeps its own volume identity (a FAT size, a GPT partition GUID, five boot hashes) and its own archive-level
    rollback; what it did not have was a per-object authorisation, which is the part the gate owns. Folding that in is the
    change here: a replacement is authorised for the bytes it is about to replace, and a delete is authorised with a copy of
    what it removes.
    """
    destination = Path(destination)
    # the filesystem decides whether there is something to authorise; a caller's replace=True on a path that is not there used to make the
    # gate try to hash a file that does not exist (the Linux runner hit exactly that on the fallback loader)
    present = destination.is_file()
    kept = backup_object(destination, backup) if present else None
    reason = getattr(args, "reason", None) or (
        "remove the files the native bring-up stage created" if delete else
        "install the verified native bring-up stage on the measured Lumia EFIESP")
    verify = getattr(args, "verify", None) or (
        "before.json and the archive are checked, and every file the restore writes is read back" if delete else
        "every written file is read back against the stage and before.json records the untouched rest")
    decision = GATE.authorise(destination, replace=present, delete=delete, backup=kept, reason=reason, verify=verify,
                              expect_sha=digest(destination.read_bytes()) if present else None)
    if not decision.allowed:
        raise ValueError(decision.message)
    return decision


def write_authorised(destination, data, decision):
    """Write one object the gate authorised for exactly these bytes, re-checking them under the object's lock.

    The lock is the gate's cross-process one, not a thread lock: two installer runs are two processes, and the repository rule is that the
    protection of a protected object does not depend on which tool is holding it.
    """
    destination = Path(destination)
    with GATE.cross_process_lock(destination):
        if decision.object_sha is not None:
            current = digest(destination.read_bytes()) if destination.is_file() else None
            if current != decision.object_sha:
                raise ValueError(f"{destination} changed after the decision was made; nothing else is written")
        write_verified(destination, data)


def phone_identity(volume_uuid, partition_uuid):
    volume, whole = measured_phone(volume_uuid, partition_uuid)
    for name, expected in CRITICAL.items():
        if digest((PHONE / name).read_bytes()) != expected:
            raise ValueError(f"existing boot state changed: {name}; no installation")
    if (PHONE / "EFI/UniXNU").exists():
        raise ValueError("EFI/UniXNU already exists; refuse to overwrite an earlier installation")
    return volume, whole


def stage_files(stage):
    manifest_data = (stage / "native-bringup.json").read_bytes()
    manifest = json.loads(manifest_data)
    if manifest.get("schema") != "lumia950-native-bringup-v1" or \
        manifest.get("merged_kernel_qualification_bypassed") is not False or \
        manifest.get("source_crypto_integrity_verified") is not True or \
        manifest.get("ios_userspace_included") is not False or set(manifest.get("files", {})) != FILES:
        raise ValueError("unexpected native bring-up contract or file set")
    if not manifest.get("build_manifest_sha256"):
        # A tree staged on a laptop carries the operator's hash, not the run that produced the
        # kernel. That is allowed (the device is a research device) but it must be visible.
        print("warning: this stage carries no build-manifest provenance; the kernel hash is an "
              "operator claim, not a record of the build that produced it", file=sys.stderr)
    result = {}
    for name, expected in manifest["files"].items():
        source = stage / name
        if source.is_symlink():
            raise ValueError(f"stage symlink refused: {name}")
        data = source.read_bytes()
        if len(data) != expected["bytes"] or digest(data) != expected["sha256"]:
            raise ValueError(f"stage digest mismatch: {name}")
        result[name] = data
    menu = tomllib.loads(result["EFI/UniXNU/unixnu.toml"].decode())
    if menu["boot"]["default"] != "exit" or [entry["id"] for entry in menu["entry"]] != ["gpu", "xnu", "exit"]:
        raise ValueError("tests must be explicit choices, never automatic boot targets")
    if result["EFI/BOOT/BOOTAA64.EFI"] != result["EFI/UniXNU/UniXNU.efi"]:
        raise ValueError("fallback and named menu differ")
    STAGE.crypto_contract(result["EFI/UniXNU/Payloads/kernel.macho"])
    result["EFI/UniXNU/native-bringup.json"] = manifest_data
    return result


def write_verified(destination, data):
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(prefix=destination.name + ".lumia-", dir=destination.parent, delete=False) as output:
            temporary = Path(output.name)
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        if digest(temporary.read_bytes()) != digest(data):
            raise ValueError(f"temporary write failed verification: {destination}")
        os.replace(temporary, destination)
        temporary = None
        if destination.read_bytes() != data:
            raise ValueError(f"installed file failed verification: {destination}")
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def install(args):
    files = stage_files(args.stage.resolve())
    volume, whole = phone_identity(args.volume_uuid, args.partition_uuid)
    required = sum(len(data) for data in files.values()) + 1024 * 1024
    if volume["FreeSpace"] < required:
        raise ValueError("not enough EFIESP free space for this stage and a 1 MiB reserve")
    summary = {"apply": args.apply, "phone": volume["DeviceIdentifier"],
        "stage_bytes": required - 1024 * 1024, "free_bytes": volume["FreeSpace"],
        "volume_uuid": volume["VolumeUUID"], "partition_uuid": volume["DiskUUID"]}
    if not args.apply:
        print(json.dumps(summary, indent=2))
        return
    backup_root = args.backup_root.resolve()
    if not backup_root_ok(backup_root, whole):
        raise ValueError("the verified backup has to go to a volume that is not the phone's")
    backup_root.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup = Path(tempfile.mkdtemp(prefix=f"native-bringup-{timestamp}-", dir=backup_root))
    baseline = {}
    archived = io.BytesIO()
    archive = tarfile.open(fileobj=archived, mode="w")
    for source in sorted(PHONE.rglob("*")):
        if source.is_symlink():
            raise ValueError(f"unexpected phone symlink: {source}")
        if source.is_file():
            name = source.relative_to(PHONE).as_posix()
            data = source.read_bytes()
            member = tarfile.TarInfo(name)
            member.size = len(data)
            member.mtime = int(source.stat().st_mtime)
            archive.addfile(member, io.BytesIO(data))
            baseline[name] = {"bytes": len(data), "sha256": digest(data)}
    archive.close()
    archive_data = archived.getvalue()
    write_verified(backup / "EFIESP.tar", archive_data)
    write_verified(backup / "fallback-rescue.efi", (PHONE / "EFI/boot/BOOTAA64.EFI").read_bytes())
    write_verified(backup / "before.json", (json.dumps({"summary": summary, "files": baseline}, indent=2) + "\n").encode())
    time.sleep(2)
    if (backup / "EFIESP.tar").read_bytes() != archive_data or \
        digest((backup / "fallback-rescue.efi").read_bytes()) != CRITICAL["EFI/boot/BOOTAA64.EFI"]:
        raise ValueError("SSD backup changed after writing; phone remains untouched")
    with tarfile.open(backup / "EFIESP.tar", "r:") as verified:
        if set(verified.getnames()) != set(baseline):
            raise ValueError("backup archive file set mismatch; phone remains untouched")
        for name, expected in baseline.items():
            if digest(verified.extractfile(name).read()) != expected["sha256"]:
                raise ValueError(f"backup archive verification failed: {name}; phone remains untouched")
    phone_identity(args.volume_uuid, args.partition_uuid)
    # One object, one decision: the fallback is a protected object and it is replaced, so it is authorised for the bytes it holds
    # now, with a copy of those bytes beside the archive. The files the stage creates are protected paths that did not exist, which
    # the gate allows and records.
    decisions = {name: authorise_object(phone_file(name), backup, args)
                 for name in files if name != "EFI/BOOT/BOOTAA64.EFI"}
    fallback = "EFI/BOOT/BOOTAA64.EFI"
    # the actual path on the volume, not the stage's spelling: the test volume carries EFI/boot/BOOTAA64.EFI, and on a case-sensitive host
    # "PHONE / fallback" would create a second file while the readback checks the real one
    decisions[fallback] = authorise_object(phone_file(fallback), backup, args, replace=True)
    for name, data in files.items():
        if name != fallback:
            write_authorised(phone_file(name), data, decisions[name])
    for name, data in files.items():
        if name != fallback and phone_file(name).read_bytes() != data:
            raise ValueError("staged phone files changed; old fallback remains intact")
    # The volume is re-identified immediately before the one write that can leave the phone unbootable. measured_phone, not
    # phone_identity: the payload files are already on the volume, so the pre-install "no EFI/UniXNU" refusal no longer applies --
    # what has to hold is that this is still the same volume and still a FAT ESP on the USB disk.
    measured_phone(args.volume_uuid, args.partition_uuid)
    write_authorised(phone_file(fallback), files[fallback], decisions[fallback])
    sync()
    time.sleep(2)
    for name, data in files.items():
        if phone_file(name).read_bytes() != data:
            raise ValueError(f"final readback mismatch: {name}; backup is {backup}")
    for name, expected in baseline.items():
        if name.casefold() != "efi/boot/bootaa64.efi" and digest((PHONE / name).read_bytes()) != expected["sha256"]:
            raise ValueError(f"pre-existing file changed unexpectedly: {name}; backup is {backup}")
    summary.update(backup=str(backup), installed_files=len(files), all_original_other_files_preserved=True)
    write_verified(backup / "installed.json", (json.dumps(summary, indent=2) + "\n").encode())
    print(json.dumps(summary, indent=2))
    print("Verified FAT-file installation only. BCD, BootShim, UEFI, Windows and partitions preserved. Disk remains mounted.")


def restore(args):
    """Put the phone's EFIESP files back exactly as the verified backup recorded them.

    The install only ever writes the files a stage names, so the rollback only has to revisit those
    names: a name that was in the backup is written back from the archive, and one that was not is a
    file the install created, so it is removed. Anything else on the volume is not touched, and the
    archive is checked against before.json before a single byte is written.
    """
    backup = args.restore.resolve()
    before_path, archive_path = backup / "before.json", backup / "EFIESP.tar"
    if not before_path.is_file() or not archive_path.is_file():
        raise ValueError(f"{backup} is not a backup this installer made: before.json and "
                         "EFIESP.tar are both required")
    recorded = json.loads(before_path.read_text())
    originals = recorded.get("files") or {}
    if not originals:
        raise ValueError(f"{before_path} records no files; nothing can be restored from it")
    # measured_phone, not phone_identity: the rollback runs on a volume that already carries the
    # installation, so the pre-install boot hashes and the EFI/UniXNU refusal do not apply here.
    volume, _ = measured_phone(args.volume_uuid, args.partition_uuid)
    names = stage_files(args.stage.resolve())
    by_folded = {name.casefold(): name for name in originals}
    plan = {}
    for name in names:
        original = by_folded.get(name.casefold())
        plan[name] = ({"action": "restore", "bytes": originals[original]["bytes"]}
                      if original else {"action": "delete"})
    summary = {"mode": "restore", "apply": args.apply, "phone": volume["DeviceIdentifier"],
               "backup": str(backup), "plan": plan}
    if not args.apply:
        print(json.dumps(summary, indent=2))
        return
    with tarfile.open(archive_path, "r:") as archive:
        for name, entry in plan.items():
            target = phone_file(name)
            if entry["action"] == "delete":
                # Removing a file the install created is a protected delete: the gate is asked with a copy of what goes away, so
                # the removal itself can be undone.
                if target.exists():
                    removal = authorise_object(target, backup, args, delete=True)
                    with GATE.cross_process_lock(target):
                        # under the lock: the object must still be the bytes the delete was authorised for
                        if removal.object_sha is not None:
                            current = digest(target.read_bytes()) if target.is_file() else None
                            if current != removal.object_sha:
                                raise ValueError(f"{target} changed after the delete was authorised; nothing is removed")
                        target.unlink()
                continue
            original = by_folded[name.casefold()]
            data = archive.extractfile(original).read()
            if digest(data) != originals[original]["sha256"]:
                raise ValueError(f"{archive_path} does not match {before_path} for {original}; "
                                 "the phone is untouched")
            # A restore is a protected replacement too: the bytes on the phone now are the recovery material for undoing it.
            decision = authorise_object(target, backup, args)
            write_authorised(target, data, decision)
    sync()
    for name, entry in plan.items():
        target = phone_file(name)
        if entry["action"] == "delete":
            if target.exists():
                raise ValueError(f"restore left {name} behind")
            continue
        if digest(target.read_bytes()) != originals[by_folded[name.casefold()]]["sha256"]:
            raise ValueError(f"restored {name} does not match the backup")
    for name in plan:
        parent = phone_file(name).parent
        while parent != PHONE and PHONE in parent.parents and parent.is_dir() and \
                not any(parent.iterdir()):
            parent.rmdir()
            parent = parent.parent
    summary.update(restored=sorted(name for name, entry in plan.items()
                                   if entry["action"] == "restore"),
                   removed=sorted(name for name, entry in plan.items()
                                  if entry["action"] == "delete"),
                   all_restored_files_match=True)
    print(json.dumps(summary, indent=2))
    print("Restored the files this stage replaced; other volume contents were never written by the "
          "installer and were not touched.")


def main():
    parser = argparse.ArgumentParser(description="Reversible file-only installer for the measured Lumia; dry-run unless --apply")
    parser.add_argument("--stage", required=True, type=Path)
    parser.add_argument("--host", choices=("macos", "windows"),
                        help="override the detected host (default: the platform this runs on)")
    parser.add_argument("--phone", type=Path,
                        help="the mounted EFIESP volume: a path on macOS (/Volumes/EFIESP), the "
                             "drive on Windows (E:)")
    parser.add_argument("--volume-uuid",
                        help="macOS: the EFIESP volume UUID (diskutil VolumeUUID)")
    parser.add_argument("--partition-uuid",
                        help="macOS: the partition UUID (diskutil DiskUUID). Windows: the GPT "
                             "partition GUID, optional but compared when given")
    parser.add_argument("--backup-root", type=Path,
                        help="where the verified backup goes; default: a separate volume")
    parser.add_argument("--restore", type=Path,
                        help="roll back to this backup instead of installing: the files are taken "
                             "from EFIESP.tar, checked against before.json first, and the files the "
                             "stage would have created are removed")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    global HOST, PHONE, BACKUP_VOLUME
    if args.host:
        HOST = args.host
    if args.phone:
        PHONE = args.phone
    if HOST == "windows":
        if not args.phone:
            parser.error("--phone is required on Windows: the drive the phone's EFIESP is mounted "
                         "as, for example --phone E:")
        if args.volume_uuid:
            print("note: --volume-uuid is a macOS field; Windows identity uses the partition GUID "
                  "(when given), the size, the FAT filesystem and the five boot-file hashes")
        if args.backup_root is None:
            args.backup_root = Path.home() / "Lumia950-backups"
    else:
        if not args.volume_uuid or not args.partition_uuid:
            parser.error("--volume-uuid and --partition-uuid are required on macOS (diskutil info)")
        if args.backup_root is None:
            args.backup_root = BACKUP_VOLUME / "Lumia950-backups"
    try:
        if args.restore is not None:
            restore(args)
        else:
            install(args)
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"error: {error}\n")


if __name__ == "__main__":
    main()

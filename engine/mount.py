"""iPod filesystem mount control (container owns the mount).

The container mounts the iPod's FAT32 partition itself, so it can also unmount it
cleanly for a safe eject — no host-namespace tricks. Requires CAP_SYS_ADMIN and the
partition device passed in (--device /dev/sdX1).

Mount options mirror what Unraid's Unassigned Devices uses for the iPod, so libgpod
sees identical filename handling.
"""
from __future__ import annotations

import os
import re
import subprocess
import time

# Matches the Unassigned Devices vfat mount for the iPod.
VFAT_OPTS = "rw,nosuid,nodev,relatime,fmask=0000,dmask=0000,allow_utime=0022,codepage=437,iocharset=utf8,shortname=mixed,errors=remount-ro"


class MountError(RuntimeError):
    pass


def find_partition(label: str = "IPOD") -> str:
    """Resolve the iPod partition by FAT label, so the device node (/dev/sdX1) can
    change across replugs without breaking anything. Returns "" if not present.

    Prefer the udev by-label symlink, but fall back to blkid: for a hot-plugged device
    the symlink can lag behind the partition node appearing (or be left dangling after a
    removal), so blkid catches the connect sooner and more reliably. os.path.exists on a
    dangling symlink is False, so a stale link never produces a false positive."""
    by_label = f"/dev/disk/by-label/{label}"
    if os.path.exists(by_label):
        return os.path.realpath(by_label)
    try:
        out = subprocess.run(
            ["blkid", "-L", label], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, timeout=5,
        )
        dev = out.stdout.strip()
        if dev and os.path.exists(dev):
            return dev
    except (OSError, subprocess.SubprocessError):
        pass
    return ""


def whole_disk(partition: str) -> str:
    """Derive the whole-disk device from a partition, for SCSI SysInfoExtended/eject.
    /dev/sdg1 -> /dev/sdg ; /dev/nvme0n1p1 -> /dev/nvme0n1 ; /dev/mmcblk0p1 -> /dev/mmcblk0."""
    if not partition:
        return ""
    base = os.path.basename(partition)
    base = re.sub(r"p\d+$", "", base) if re.search(r"\d+p\d+$", base) else re.sub(r"\d+$", "", base)
    return "/dev/" + base


def is_mounted(mountpoint: str) -> bool:
    mp = os.path.realpath(mountpoint)
    try:
        with open("/proc/mounts") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 2 and os.path.realpath(parts[1]) == mp:
                    return True
    except OSError:
        pass
    return False


def partition_present(partition: str) -> bool:
    return os.path.exists(partition)


def _mount_source_present(mountpoint: str) -> bool:
    """Whether the device backing an existing mount still exists (False => stale mount)."""
    mp = os.path.realpath(mountpoint)
    try:
        with open("/proc/mounts") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 2 and os.path.realpath(parts[1]) == mp:
                    return os.path.exists(parts[0])
    except OSError:
        pass
    return True


def mount_ipod(partition: str, mountpoint: str) -> bool:
    """Mount the iPod partition. Returns True if a mount was performed,
    False if it was already mounted. Raises MountError on failure."""
    if is_mounted(mountpoint):
        # A stale mount can linger if the device vanished while mounted (e.g. a race during
        # eject): the mountpoint is listed but its source device is gone. Lazy-unmount it so
        # we can mount the real device, rather than reporting a false "already mounted".
        if not _mount_source_present(mountpoint):
            subprocess.run(["umount", "-l", mountpoint], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            return False
    if not partition_present(partition):
        raise MountError(f"partition {partition} not present (is the iPod connected?)")
    os.makedirs(mountpoint, exist_ok=True)
    proc = subprocess.run(
        ["mount", "-t", "vfat", "-o", VFAT_OPTS, partition, mountpoint],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    if proc.returncode != 0:
        raise MountError(f"mount failed: {proc.stdout.strip()}")
    return True


def eject_ipod(mountpoint: str, device: str = "") -> dict:
    """Flush, unmount, then eject so the iPod leaves disk mode and is safe to unplug.

    Unmounting alone leaves the iPod showing "connected / do not disconnect"; a physical
    unplug then looks like a dirty disconnect and the iPod rebuilds on boot. On a headless
    server the iPod's own screen ("OK to disconnect") is the only done/safe signal, so the
    eject must return it to its menu. This iPod ignores every SCSI eject (STOP UNIT just
    spins down; START STOP UNIT with LOEJ returns "Illegal request"), and deleting the SCSI
    disk still leaves the firmware in disk mode because the USB device stays enumerated.
    The one thing that works is a USB-level logical remove of the whole device, so that is
    what we do. Returns {"unmounted": bool, "ejected_via": str|None}.
    """
    unmounted = False
    if is_mounted(mountpoint):
        subprocess.run(["sync"], check=False)
        last = ""
        for _ in range(5):
            proc = subprocess.run(
                ["umount", mountpoint], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
            )
            if proc.returncode == 0:
                unmounted = True
                break
            last = proc.stdout.strip()
            time.sleep(1)
        else:
            raise MountError(f"umount failed: {last}")

    ejected_via = _eject_device(device) if device else None
    return {"unmounted": unmounted, "ejected_via": ejected_via}


def _read(path: str) -> str:
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return ""


def _usb_device_dir(device: str) -> str:
    """Map a whole-disk node (/dev/sdX) to its USB device's sysfs dir, e.g.
    /sys/bus/usb/devices/1-6 — the node that carries `authorized`. Walks up from the block
    device past the SCSI host and USB interface (1-6:1.0, has a ':') to the first ancestor
    that is a real USB device (has `idVendor`). Returns "" if not a USB-backed disk."""
    blk = os.path.join("/sys/block", os.path.basename(device))
    if not os.path.exists(blk):
        return ""
    cur = os.path.dirname(os.path.realpath(blk))
    while cur.startswith("/sys/") and cur != "/sys":
        if ":" not in os.path.basename(cur) and os.path.exists(os.path.join(cur, "idVendor")):
            return cur
        cur = os.path.dirname(cur)
    return ""


def _iter_usb_devices() -> "list[str]":
    """Sysfs dirs of real USB devices (not root hubs 'usbN' or interfaces '1-6:1.0')."""
    base = "/sys/bus/usb/devices"
    out = []
    try:
        for name in os.listdir(base):
            if name.startswith("usb") or ":" in name:
                continue
            out.append(os.path.join(base, name))
    except OSError:
        pass
    return out


def find_ejected_ipod() -> str:
    """Sysfs dir of a deauthorized iPod USB device (authorized=0), ready to re-enable.
    "" if none — e.g. the iPod is active, or was physically unplugged after eject."""
    for d in _iter_usb_devices():
        if "ipod" in _read(os.path.join(d, "product")).lower() and _read(os.path.join(d, "authorized")) == "0":
            return d
    return ""


def reconnect_ipod() -> dict:
    """Re-enable a deauthorized iPod (`echo 1 > <usbdev>/authorized`) so it re-enters disk
    mode without a physical replug. Pairs with the deauthorize-based eject."""
    d = find_ejected_ipod()
    if not d:
        raise MountError("no ejected iPod to reconnect (physically replug it)")
    authf = os.path.join(d, "authorized")
    try:
        with open(authf, "w") as f:
            f.write("1\n")
    except OSError as e:
        raise MountError(f"reconnect failed at {authf}: {e}")
    return {"reconnected": True, "device": os.path.basename(d)}


def _eject_device(device: str) -> str:
    """Return the iPod to its menu by DEAUTHORIZING its USB device (`echo 0 > authorized`).

    This iPod ignores every SCSI eject, and a USB `remove` works but is irreversible — the
    device is gone until a physical replug. Deauthorize is the reversible equivalent: it
    drops the block device and returns the iPod to its menu just the same, but the USB
    device struct persists with authorized=0, so reconnect_ipod() can bring it back in
    software. Needs host /sys mounted writable (the container's own /sys is read-only).
    """
    if not os.path.exists(device):
        return "device-gone"          # already detached — nothing to do
    usb_dir = _usb_device_dir(device)
    if not usb_dir:
        raise MountError(f"could not find USB device for {device} (not a USB disk?)")
    subprocess.run(["sync"], check=False)
    authf = os.path.join(usb_dir, "authorized")
    try:
        with open(authf, "w") as f:
            f.write("0\n")
    except OSError as e:
        # Most likely /sys is read-only in the container — needs `-v /sys:/sys` (rw).
        raise MountError(f"USB deauthorize failed at {authf}: {e}")
    return "usb-deauthorize"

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


def mount_ipod(partition: str, mountpoint: str) -> bool:
    """Mount the iPod partition. Returns True if a mount was performed,
    False if it was already mounted. Raises MountError on failure."""
    if is_mounted(mountpoint):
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


def _usb_device_dir(device: str) -> str:
    """Map a whole-disk node (/dev/sdX) to its USB device's sysfs dir, e.g.
    /sys/bus/usb/devices/1-6 — the node that carries `remove`. Walks up from the block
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


def _eject_device(device: str) -> str:
    """Return the iPod to its menu via a USB logical remove (`echo 1 > <usbdev>/remove`).

    This cascades to the child SCSI disk, so /dev/sdX disappears and the firmware leaves
    disk mode. Needs host /sys mounted writable (the container's own /sys is read-only).
    """
    if not os.path.exists(device):
        return "device-gone"          # already detached — nothing to do
    usb_dir = _usb_device_dir(device)
    if not usb_dir:
        raise MountError(f"could not find USB device for {device} (not a USB disk?)")
    subprocess.run(["sync"], check=False)
    remove = os.path.join(usb_dir, "remove")
    try:
        with open(remove, "w") as f:
            f.write("1\n")
    except OSError as e:
        # Most likely /sys is read-only in the container — needs `-v /sys:/sys` (rw).
        raise MountError(f"USB remove failed at {remove}: {e}")
    return "usb-remove"

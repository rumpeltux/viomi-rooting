#!/usr/bin/env python3
"""
Boot stock viomi.vacuum.v8 (CRL-200S / Allwinner A33/R16) TinaLinux into a full
root UART shell entirely in RAM (0 bytes written to NAND).

How it works:
1. Catches the U-Boot prompt (sunxi#). Supports both bootdelay>0 and stock bootdelay=0.
2. Appends 'ramfs' to bootargs in RAM (no saveenv unless --save-bootdelay is passed)
   via `setenv loglevel "4 ramfs"; run setargs_nand; run boot_normal`.
3. Stock /rdinit parses `ramfs` from /proc/cmdline and drops to /bin/sh before
   running `exec /init_sunxi`.
4. Patches /init_sunxi in initramfs RAM to bind-mount a tmpfs preinit hook over
   /mnt/lib/preinit/99_10_run_init right before `exec switch_root /mnt /sbin/init`.
5. Exits the ramfs shell so stock /init_sunxi runs dm-verity, mounts the rootfs and
   /dev/nande overlay, starts Wi-Fi and AuxCtrl (disabling the GD32 ~3-minute MCU
   power-off timer), and spawns a passwordless root shell on /dev/ttyS2 in RAM.
"""

import argparse
import sys
import threading
import time
import serial


class SerialSession:
    def __init__(self, port: str, baud: int, log_path: str | None = None):
        self.ser = serial.Serial(port, baud, timeout=0.05)
        self.ser.reset_input_buffer()
        self.logf = open(log_path, "wb") if log_path else None
        self.buf = bytearray()
        self.lock = threading.Lock()
        self.stop = False
        self.thread = threading.Thread(target=self._reader, daemon=True)
        self.thread.start()

    def _reader(self):
        while not self.stop:
            try:
                data = self.ser.read(1024)
            except Exception:
                break
            if data:
                if self.logf:
                    self.logf.write(data)
                    self.logf.flush()
                sys.stdout.buffer.write(data)
                sys.stdout.flush()
                with self.lock:
                    self.buf.extend(data)

    def clear(self):
        with self.lock:
            self.buf.clear()

    def snapshot(self) -> bytes:
        with self.lock:
            return bytes(self.buf)

    def write(self, data: bytes):
        self.ser.write(data)
        self.ser.flush()

    def send_slow(self, line: str, char_delay: float = 0.003, delay: float = 0.5):
        if self.logf:
            self.logf.write(f"\n>>> {line}\n".encode())
            self.logf.flush()
        print(f"\n>>> {line}", flush=True)
        for ch in (line + "\r").encode():
            self.ser.write(bytes([ch]))
            self.ser.flush()
            time.sleep(char_delay)
        time.sleep(delay)

    def wait_for(self, needles, timeout: float) -> bytes | None:
        if isinstance(needles, (bytes, bytearray)):
            needles = [needles]
        deadline = time.time() + timeout
        while time.time() < deadline:
            snap = self.snapshot()
            for needle in needles:
                if needle in snap:
                    return needle
            time.sleep(0.05)
        return None

    def close(self):
        self.stop = True
        time.sleep(0.1)
        self.ser.close()
        if self.logf:
            self.logf.close()


def catch_uboot(sess: SerialSession, deadline: float, spam_bootdelay0: bool) -> bool:
    if spam_bootdelay0:
        print(
            "[*] Listening on UART (bootdelay=0 spam mode). Power on the robot now...",
            flush=True,
        )
    else:
        print("[*] Listening on UART for U-Boot. Power on the robot now...", flush=True)

    saw_autoboot = False
    while time.time() < deadline:
        snap = sess.snapshot()
        if b"sunxi#" in snap:
            return True
        if spam_bootdelay0:
            # Stock bootdelay=0 has a ~1 ms tstc() window; continuously send space
            # once BOOT0/U-Boot starts (or immediately while waiting).
            sess.write(b" ")
            time.sleep(0.002)
        elif b"Hit any key to stop autoboot" in snap:
            if not saw_autoboot:
                print("\n[*] Autoboot prompt detected! Sending key...", flush=True)
                saw_autoboot = True
            sess.write(b" ")
            time.sleep(0.1)
        else:
            time.sleep(0.05)
    return b"sunxi#" in sess.snapshot()


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Boot stock viomi.vacuum.v8 TinaLinux with a RAM-only UART root shell."
    )
    ap.add_argument("--port", required=True, help="Serial device (e.g. /dev/ttyUSB0 or /dev/tty.usbserial-...)")
    ap.add_argument("--baud", type=int, default=115200, help="UART baud rate (default: 115200)")
    ap.add_argument("--wait", type=float, default=300.0, help="Seconds to wait for U-Boot (default: 300)")
    ap.add_argument(
        "--spam-bootdelay0",
        action="store_true",
        help="Continuously spam space to catch stock bootdelay=0 (~1 ms window)",
    )
    ap.add_argument(
        "--save-bootdelay",
        type=int,
        default=None,
        help="Optionally persist `bootdelay=<N>` via saveenv (only env change; default: disabled)",
    )
    ap.add_argument("--log", default=None, help="Optional file path to save raw UART output")
    args = ap.parse_args()

    sess = SerialSession(args.port, args.baud, args.log)
    try:
        overall_deadline = time.time() + args.wait
        while True:
            if not catch_uboot(sess, overall_deadline, args.spam_bootdelay0):
                print("\n[!] Timed out waiting for U-Boot.", flush=True)
                return 1

            time.sleep(0.4)
            sess.clear()
            sess.write(b"\x03\r")
            time.sleep(0.4)
            sess.send_slow("", delay=0.4)
            if b"sunxi#" not in sess.snapshot():
                print(
                    "\n[!] sunxi# stopped responding (power cut during button cycle?); continuing to listen...",
                    flush=True,
                )
                sess.clear()
                continue

            if args.save_bootdelay is not None:
                print(f"\n[*] Saving bootdelay={args.save_bootdelay} to U-Boot env...", flush=True)
                sess.send_slow(f"setenv bootdelay {args.save_bootdelay}", char_delay=0.004, delay=0.5)
                sess.send_slow("saveenv", char_delay=0.004, delay=1.5)

            print("\n[*] Caught sunxi#! Enabling RAM-only 'ramfs' mode (NO saveenv)...", flush=True)
            sess.send_slow('setenv loglevel "4 ramfs"', char_delay=0.004, delay=0.5)
            sess.send_slow("run setargs_nand", char_delay=0.004, delay=0.5)
            sess.clear()
            sess.send_slow("printenv bootargs", char_delay=0.004, delay=0.7)
            env_out = sess.snapshot()

            if b"ramfs" not in env_out:
                sess.send_slow("setenv loglevel '4 ramfs'", char_delay=0.004, delay=0.5)
                sess.send_slow("run setargs_nand", char_delay=0.004, delay=0.5)
                sess.clear()
                sess.send_slow("printenv bootargs", char_delay=0.004, delay=0.7)
                env_out = sess.snapshot()

            if b"ramfs" in env_out and b"partitions=" in env_out:
                break

            print("\n[!] Unexpected bootargs (or power cut); resuming listen...", flush=True)
            sess.clear()

        print("\n[*] bootargs verified! Booting stock kernel with ramfs...", flush=True)
        sess.clear()
        sess.send_slow("run boot_normal", char_delay=0.004, delay=0.5)

        hit = sess.wait_for([b"/ #", b"can't access tty", b"Kernel panic"], timeout=35.0)
        print(f"\n[*] ramfs boot hit: {hit!r}", flush=True)
        time.sleep(1.0)
        if hit == b"Kernel panic":
            return 3

        sess.clear()
        sess.send_slow("echo __RAMFS_READY__", char_delay=0.002, delay=0.8)
        if b"__RAMFS_READY__" not in sess.snapshot():
            sess.send_slow("", char_delay=0.002, delay=0.3)
            sess.send_slow("echo __RAMFS_READY__", char_delay=0.002, delay=0.8)
        if b"__RAMFS_READY__" not in sess.snapshot():
            print("\n[!] ramfs shell did not respond.", flush=True)
            return 4

        print("\n[*] In /rdinit ramfs shell! Injecting RAM-only preinit hook into /init_sunxi...", flush=True)
        hook_cmds = [
            "cat > /h.sh << 'H_EOF'",
            "#!/bin/sh",
            "mkdir -p /dev/.h",
            "mount -t tmpfs tmpfs /dev/.h",
            "cat > /dev/.h/99_10_run_init << 'R_EOF'",
            "#!/bin/sh",
            "run_init() {",
            "preinit_ip_deconfig",
            "sed 's|/bin/login|/bin/ash|' /etc/inittab > /tmp/.ri",
            "mount -o bind /tmp/.ri /etc/inittab",
            "sed 's|^root:[^:]*:|root::|' /etc/shadow > /tmp/.rs",
            "mount -o bind /tmp/.rs /etc/shadow",
            "}",
            "boot_hook_add preinit_main run_init",
            "R_EOF",
            "mount -o bind /dev/.h/99_10_run_init /mnt/lib/preinit/99_10_run_init",
            "H_EOF",
            "sed -i 's|\\[ -x /mnt/sbin/init \\]|sh /h.sh; [ -x /mnt/sbin/init ]|' /init_sunxi",
        ]
        for cmd in hook_cmds:
            sess.send_slow(cmd, char_delay=0.002, delay=0.25)

        sess.clear()
        sess.send_slow("tail -n 6 /init_sunxi", char_delay=0.002, delay=0.6)
        if b"sh /h.sh;" not in sess.snapshot():
            print("\n[!] Failed to patch /init_sunxi in RAM!", flush=True)
            return 5

        print("\n[*] /init_sunxi patched in RAM! Exiting ramfs shell to continue normal boot...", flush=True)
        sess.clear()
        sess.send_slow("exit", char_delay=0.002, delay=0.5)

        hit2 = sess.wait_for(
            [b"Please press Enter to activate this console", b"Kernel panic", b"TinaLinux login:"],
            timeout=45.0,
        )
        print(f"\n[*] Full Linux boot hit: {hit2!r}", flush=True)
        time.sleep(3.0)

        sess.clear()
        sess.send_slow("", char_delay=0.002, delay=0.8)
        sess.send_slow(
            "echo __FULL_ROOT_OK__; id; uname -a; mount | grep -E 'inittab|shadow|overlay'",
            char_delay=0.002,
            delay=1.2,
        )
        sess.send_slow("ifconfig wlan0 2>&1 || true", char_delay=0.002, delay=1.0)
        time.sleep(1.5)

        if b"__FULL_ROOT_OK__" in sess.snapshot():
            print("\n[*] FULL LINUX ROOT SHELL ACTIVE ON UART (0 BYTES WRITTEN TO NAND)!", flush=True)
            print("[*] Next step: run nand_backup.py before writing anything to /overlay.", flush=True)
            return 0

        print("\n[!] Did not observe __FULL_ROOT_OK__. Inspect UART output above.", flush=True)
        return 6
    finally:
        sess.close()


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""
Install a static Dropbear multi-binary onto viomi.vacuum.v8 over UART + Wi-Fi.

Only writes to the writable /overlay (rootfs_data) partition; boot, rootfs, and
dm-verity remain completely untouched.

Run nand_backup.py FIRST before running this script.
"""

import argparse
import os
import serial
import socket
import sys
import threading
import time


def uart_cmd(ser: serial.Serial, cmd: str, tag: str, timeout: float = 60.0) -> str:
    ser.reset_input_buffer()
    marker = f"__OK_{tag}__"
    ser.write(f'{cmd}; echo __OK_"{tag}"__\r'.encode())
    ser.flush()
    buf = ""
    deadline = time.time() + timeout
    while time.time() < deadline:
        chunk = ser.read(4096)
        if chunk:
            s = chunk.decode("latin-1", errors="replace")
            buf += s
            print(s, end="", flush=True)
            if marker in buf:
                time.sleep(0.15)
                extra = ser.read(4096)
                if extra:
                    es = extra.decode("latin-1", errors="replace")
                    buf += es
                    print(es, end="", flush=True)
                break
        else:
            time.sleep(0.05)
    return buf


def push_file(ser: serial.Serial, host_ip: str, local_path: str, remote_path: str) -> None:
    data = open(local_path, "rb").read()
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("0.0.0.0", 0))
    port = srv.getsockname()[1]
    srv.listen(1)
    srv.settimeout(30.0)

    err = []

    def sender():
        try:
            conn, _ = srv.accept()
            conn.sendall(data)
            conn.shutdown(socket.SHUT_WR)
            conn.close()
        except Exception as exc:
            err.append(str(exc))
        finally:
            srv.close()

    t = threading.Thread(target=sender, daemon=True)
    t.start()
    time.sleep(0.15)

    out = uart_cmd(ser, f"nc {host_ip} {port} > {remote_path}", "PUSH", timeout=60.0)
    t.join(timeout=15.0)
    if err or "__OK_PUSH__" not in out:
        raise RuntimeError(f"Failed to push {local_path}: {err}")


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Install persistent static Dropbear SSH (key-only) into /overlay."
    )
    ap.add_argument("--port", required=True, help="Serial device (e.g. /dev/ttyUSB0 or /dev/tty.usbserial-...)")
    ap.add_argument("--host-ip", required=True, help="LAN IP of this host reachable from the robot")
    ap.add_argument("--binary", required=True, help="Path to dropbearmulti-armv7 built by build_dropbear_static.sh")
    ap.add_argument(
        "--pubkey",
        required=True,
        action="append",
        help="Path to an SSH public key file (can be passed multiple times)",
    )
    ap.add_argument("--baud", type=int, default=115200, help="UART baud rate (default: 115200)")
    args = ap.parse_args()

    keys = []
    for p in args.pubkey:
        expanded = os.path.expanduser(p)
        content = open(expanded, "r").read().strip()
        if not content:
            print(f"[!] Empty public key file: {expanded}", flush=True)
            return 1
        keys.append(content)
    authorized_keys_blob = "\n".join(keys)

    ser = serial.Serial(args.port, args.baud, timeout=0.2)
    try:
        # 1. Stage binary in /tmp (RAM) and verify it runs on this kernel before touching /overlay
        print(f"[*] Staging {args.binary} in /tmp/dropbearmulti (RAM test)...", flush=True)
        push_file(ser, args.host_ip, args.binary, "/tmp/dropbearmulti")
        test_out = uart_cmd(
            ser,
            "chmod +x /tmp/dropbearmulti && /tmp/dropbearmulti dropbear -V 2>&1",
            "VERIFY",
            timeout=20.0,
        )
        if "Dropbear v" not in test_out:
            print("\n[!] Binary verification failed in /tmp; aborting before any NAND writes.", flush=True)
            return 2

        # 2. Install into /overlay, generate host keys, configure procd service, unmount RAM shadow bind
        print("\n[*] Binary verified! Installing Dropbear into /overlay...", flush=True)
        install_script = f"""set -e
cp /tmp/dropbearmulti /usr/sbin/dropbear
chmod 755 /usr/sbin/dropbear
rm -f /tmp/dropbearmulti
ln -sf /usr/sbin/dropbear /usr/bin/dropbearkey
ln -sf /usr/sbin/dropbear /usr/bin/scp
ln -sf /usr/sbin/dropbear /usr/bin/ssh
ln -sf /usr/sbin/dropbear /usr/bin/dbclient

mkdir -p /etc/dropbear
chmod 700 /etc/dropbear
[ -f /etc/dropbear/dropbear_ed25519_host_key ] || /usr/bin/dropbearkey -t ed25519 -f /etc/dropbear/dropbear_ed25519_host_key
[ -f /etc/dropbear/dropbear_rsa_host_key ] || /usr/bin/dropbearkey -t rsa -s 2048 -f /etc/dropbear/dropbear_rsa_host_key

mkdir -p /root/.ssh
chmod 700 /root /root/.ssh
cat > /root/.ssh/authorized_keys << 'KEYS_EOF'
{authorized_keys_blob}
KEYS_EOF
chmod 600 /root/.ssh/authorized_keys
chown -R root:root /root/.ssh /etc/dropbear

cat > /etc/init.d/dropbear << 'INIT_EOF'
#!/bin/sh /etc/rc.common
START=50
STOP=50

USE_PROCD=1
PROG=/usr/sbin/dropbear

start_service() {{
	[ -d /etc/dropbear ] || mkdir -p /etc/dropbear
	[ -f /etc/dropbear/dropbear_ed25519_host_key ] || /usr/bin/dropbearkey -t ed25519 -f /etc/dropbear/dropbear_ed25519_host_key
	[ -f /etc/dropbear/dropbear_rsa_host_key ] || /usr/bin/dropbearkey -t rsa -s 2048 -f /etc/dropbear/dropbear_rsa_host_key
	procd_open_instance
	procd_set_param command $PROG -F -E -s -g -p 22 -r /etc/dropbear/dropbear_ed25519_host_key -r /etc/dropbear/dropbear_rsa_host_key
	procd_set_param respawn
	procd_close_instance
}}
INIT_EOF
chmod 755 /etc/init.d/dropbear
/etc/init.d/dropbear enable
sync
umount /etc/shadow || true
/etc/init.d/dropbear start
sleep 1
netstat -tlnp 2>&1 || ps | grep dropbear
"""
        out = uart_cmd(
            ser,
            "cat > /tmp/install_db.sh << 'SCR_EOF'\n"
            + install_script
            + "\nSCR_EOF\nsh /tmp/install_db.sh 2>&1; rm -f /tmp/install_db.sh",
            "INSTALL",
            timeout=90.0,
        )
        if ":22 " in out or "dropbear" in out:
            print("\n[*] Dropbear installed and listening on port 22!", flush=True)
            print("[*] Test SSH now:  ssh root@<ROBOT_IP>", flush=True)
            print("[*] Then verify persistence across reboot:  ssh root@<ROBOT_IP> 'sync && reboot'", flush=True)
            return 0
        return 3
    finally:
        ser.close()


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""
Full verified NAND backup of viomi.vacuum.v8 over Wi-Fi using the live UART root shell.

Streams every /dev/nand* partition listed in /proc/partitions over TCP (`dd | nc`)
directly to the host, checks exact byte sizes, verifies MD5 against `md5sum /dev/nand*`
on the robot for all non-rw-mounted partitions, and also archives /overlay, /mnt/SNN,
and /secret as tar.gz files.
"""

import argparse
import hashlib
import os
import re
import serial
import socket
import sys
import threading
import time


def uart_cmd(ser: serial.Serial, cmd: str, tag: str, timeout: float = 120.0) -> str:
    ser.reset_input_buffer()
    # Split marker in the command string so UART echo never triggers early completion.
    marker = f"__MK_{tag}_OK__"
    full_cmd = f'{cmd}; echo __MK_"{tag}"_OK__'
    ser.write((full_cmd + "\r").encode())
    ser.flush()
    buf = ""
    deadline = time.time() + timeout
    while time.time() < deadline:
        chunk = ser.read(4096)
        if chunk:
            buf += chunk.decode("latin-1", errors="replace")
            if marker in buf:
                time.sleep(0.15)
                extra = ser.read(4096)
                if extra:
                    buf += extra.decode("latin-1", errors="replace")
                break
        else:
            time.sleep(0.05)
    return buf


def pull_stream(
    ser: serial.Serial,
    host_ip: str,
    robot_cmd: str,
    dest_path: str,
    timeout: float = 240.0,
) -> dict:
    result = {"size": 0, "md5": None, "sha256": None, "err": None}

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("0.0.0.0", 0))
    port = srv.getsockname()[1]
    srv.listen(1)
    srv.settimeout(timeout)

    def receiver():
        md5 = hashlib.md5()
        sha = hashlib.sha256()
        total = 0
        try:
            conn, _ = srv.accept()
            conn.settimeout(60.0)
            tmp_path = dest_path + ".tmp"
            with open(tmp_path, "wb") as f:
                while True:
                    data = conn.recv(65536)
                    if not data:
                        break
                    f.write(data)
                    md5.update(data)
                    sha.update(data)
                    total += len(data)
            conn.close()
            os.replace(tmp_path, dest_path)
            result["size"] = total
            result["md5"] = md5.hexdigest()
            result["sha256"] = sha.hexdigest()
        except Exception as exc:
            result["err"] = str(exc)
        finally:
            try:
                srv.close()
            except Exception:
                pass

    t = threading.Thread(target=receiver, daemon=True)
    t.start()
    time.sleep(0.15)

    tag = os.path.basename(dest_path).replace(".", "_")
    out = uart_cmd(ser, f"({robot_cmd}) | nc {host_ip} {port}", tag, timeout=timeout)
    t.join(timeout=timeout)
    if result["err"]:
        raise RuntimeError(f"Receive failed for {dest_path}: {result['err']}\nUART: {out}")
    return result


def parse_partition_labels(cmdline: str) -> dict[str, str]:
    labels: dict[str, str] = {}
    m = re.search(r"partitions=([^\s]+)", cmdline)
    if not m:
        return labels
    for item in m.group(1).split(":"):
        if "@" in item:
            label, dev = item.split("@", 1)
            labels[dev.strip()] = label.strip()
    return labels


def parse_nand_partitions(proc_partitions: str) -> list[tuple[str, int]]:
    parts: list[tuple[str, int]] = []
    for line in proc_partitions.splitlines():
        m = re.match(r"\s*\d+\s+\d+\s+(\d+)\s+(nand[a-z]+)\s*$", line)
        if m:
            blocks = int(m.group(1))
            dev = m.group(2)
            parts.append((dev, blocks * 1024))
    return parts


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Back up all NAND partitions from a viomi.vacuum.v8 UART root shell over Wi-Fi."
    )
    ap.add_argument("--port", required=True, help="Serial device (e.g. /dev/ttyUSB0 or /dev/tty.usbserial-...)")
    ap.add_argument("--host-ip", required=True, help="LAN IP of this host reachable from the robot")
    ap.add_argument("--out", default="./dumps", help="Output directory (default: ./dumps)")
    ap.add_argument("--baud", type=int, default=115200, help="UART baud rate (default: 115200)")
    args = ap.parse_args()

    os.makedirs(args.out, exist_ok=True)
    ser = serial.Serial(args.port, args.baud, timeout=0.2)

    try:
        ser.write(b"\x03\r")
        ser.flush()
        time.sleep(0.4)

        part_out = uart_cmd(ser, "cat /proc/partitions", "PART", timeout=10.0)
        if "__MK_PART_OK__" not in part_out:
            print("[!] UART root shell is not responding!", flush=True)
            return 1

        cmdline_out = uart_cmd(ser, "cat /proc/cmdline", "CMDLINE", timeout=10.0)
        mount_out = uart_cmd(ser, "mount", "MOUNT", timeout=10.0)

        with open(os.path.join(args.out, "partitions.txt"), "w") as f:
            f.write(part_out)

        labels = parse_partition_labels(cmdline_out)
        nand_parts = parse_nand_partitions(part_out)
        if not nand_parts:
            print("[!] No /dev/nand* partitions found in /proc/partitions.", flush=True)
            return 2

        # Detect which partition labels are currently mounted rw (raw md5 can change mid-read).
        rw_labels = set()
        for line in mount_out.splitlines():
            if "(rw," in line or "(rw)" in line:
                m = re.search(r"/dev/by-name/([^\s]+)", line)
                if m:
                    rw_labels.add(m.group(1))

        md5_lines = []
        sha_lines = []
        failures = []
        t_start = time.time()

        for dev, expected_bytes in nand_parts:
            label = labels.get(dev, dev)
            verify_ro_md5 = label not in rw_labels
            fname = f"{dev}_{label}.bin" if label != dev else f"{dev}.bin"
            dest = os.path.join(args.out, fname)

            t0 = time.time()
            print(
                f"[*] Backing up /dev/{dev} ({label}, {expected_bytes / 1048576:.2f} MiB)...",
                flush=True,
            )
            res = pull_stream(
                ser,
                args.host_ip,
                f"sync; dd if=/dev/{dev} bs=65536 2>/dev/null",
                dest,
                timeout=300.0,
            )
            dt = time.time() - t0
            speed = (res["size"] / 1048576.0) / max(dt, 0.01)

            size_ok = res["size"] == expected_bytes
            md5_status = "rw-skip"
            if verify_ro_md5:
                m_out = uart_cmd(ser, f"md5sum /dev/{dev}", f"MD5_{dev}", timeout=180.0)
                m = re.search(r"([0-9a-f]{32})\s+/dev/" + dev, m_out)
                robot_md5 = m.group(1) if m else None
                if robot_md5 and robot_md5 == res["md5"]:
                    md5_status = "MATCH"
                else:
                    md5_status = f"MISMATCH (robot={robot_md5} host={res['md5']})"
                    failures.append(f"{dev}: {md5_status}")
            if not size_ok:
                failures.append(f"{dev}: size {res['size']} != expected {expected_bytes}")

            print(
                f"    -> {fname}: {res['size']} bytes "
                f"({'OK' if size_ok else 'BAD SIZE'}), {speed:.2f} MiB/s, "
                f"md5={res['md5']} [{md5_status}]",
                flush=True,
            )
            md5_lines.append(f"{res['md5']}  {fname}")
            sha_lines.append(f"{res['sha256']}  {fname}")

        extras = [
            ("overlay.tar.gz", "[ -d /overlay ] && tar czf - -C / overlay 2>/dev/null"),
            ("private_SNN.tar.gz", "[ -d /mnt/SNN ] && tar czf - -C /mnt SNN 2>/dev/null"),
            ("secret.tar.gz", "[ -d /secret ] && tar czf - -C / secret 2>/dev/null"),
        ]
        for fname, cmd in extras:
            dest = os.path.join(args.out, fname)
            print(f"[*] Archiving {fname}...", flush=True)
            res = pull_stream(ser, args.host_ip, cmd, dest, timeout=120.0)
            if res["size"] > 0:
                print(f"    -> {fname}: {res['size']} bytes, md5={res['md5']}", flush=True)
                md5_lines.append(f"{res['md5']}  {fname}")
                sha_lines.append(f"{res['sha256']}  {fname}")
            else:
                os.remove(dest)
                print(f"    -> {fname}: skipped (not present)", flush=True)

        with open(os.path.join(args.out, "MD5SUMS"), "w") as f:
            f.write("\n".join(md5_lines) + "\n")
        with open(os.path.join(args.out, "SHA256SUMS"), "w") as f:
            f.write("\n".join(sha_lines) + "\n")

        total_s = time.time() - t_start
        print(f"\n[*] Backup finished in {total_s:.1f}s. Failures: {len(failures)}", flush=True)
        for fail in failures:
            print(f"    [!] {fail}", flush=True)
        return 1 if failures else 0
    finally:
        ser.close()


if __name__ == "__main__":
    sys.exit(main())

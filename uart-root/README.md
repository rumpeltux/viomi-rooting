# UART Root, Full NAND Backup & Persistent SSH for `viomi.vacuum.v8` (CRL-200S)

This directory documents a **non-destructive, reproducible UART method** to gain root access, take a complete verified NAND backup over Wi-Fi, and install modern persistent SSH (`Dropbear 2024.86` with `ssh-ed25519`) on newer `viomi.vacuum.v8` (`3irobotix CRL-200S`) units where ADB, FEL, `miIO.ota`, and `init=/bin/sh` do not work.

**Tested hardware & stock firmware:**
* Model: `viomi.vacuum.v8` (Mijia STYTJ02YM)
* Board: `3irobotix CRL-200S` (`CRL200S_01_V006 2018_11_30`)
* SoC / MCU / NAND: Allwinner A33/R16, GD32F103VCT6, Macronix 256 MiB NAND (`nanda`–`nandk`)
* Stock firmware: `3.5.3_0017` (`TinaLinux 3.4.39`, `dm-verity` enabled)

> **Key property:** `boot`, `rootfs`, `verity_block`, and U-Boot remain untouched (`dm-verity` continues to report `Verified OK`). Only the writable `/overlay` (`rootfs_data`) partition is modified, and only **after** a complete byte-verified NAND backup has been saved to your host.

---

## Why this works (when ADB and `init=/bin/sh` fail)

On stock `viomi.vacuum.v8` (`3.5.3_0017`):
* USB ADB is disabled and `miIO.ota` is ignored.
* Passing `init=/bin/sh` in U-Boot `bootargs` fails because the stock initramfs (`/rdinit` → `/init_sunxi`) ignores the kernel `init=` parameter and hardcodes `exec switch_root /mnt /sbin/init`.
* Dumping NAND from U-Boot via `md.b` is impractical (~2.3 KB/s) because the GD32 MCU enforces a hard **~3–5 minute power-off watchdog** while stuck in U-Boot (even when docked).
* However, the stock `/rdinit` script inside `uImage_verity` contains a built-in **`ramfs` kernel command-line flag**:
  ```sh
  [ "x$RAMFS_MODE" = "x1" ] && /bin/sh
  exec /init_sunxi
  ```

By appending `ramfs` to `bootargs` in RAM (`setenv loglevel "4 ramfs"; run setargs_nand; run boot_normal` — **no `saveenv`**):
1. `/rdinit` drops to `/bin/sh` with `/proc`, `/sys`, and `/dev` already mounted.
2. While in initramfs RAM, `uart_ram_root.py` patches `/init_sunxi` (in RAM only) to bind-mount a `tmpfs` hook onto `/mnt/lib/preinit/99_10_run_init` right before `exec switch_root /mnt /sbin/init`.
3. Exiting `/bin/sh` lets stock `/init_sunxi` run normally: `dm-verity` verifies `rootfs`, OpenWrt `mount_root` mounts `/dev/nande` (`/overlay`), and our RAM-only `run_init()` bind-mounts `/tmp/.ri` → `/etc/inittab` (`/bin/login` → `/bin/ash`) and `/tmp/.rs` → `/etc/shadow` right before `procd` starts.
4. Full stock TinaLinux boots with Wi-Fi and `AuxCtrl` running (which keeps the GD32 MCU heartbeat alive indefinitely) **and** a passwordless root shell on UART — with **0 bytes written to NAND**.

---

## Hardware setup

You need:
* A **3.3V** USB-to-UART adapter (e.g. FTDI FT232RL switched to **3.3V** — **do not use 5V** and **do not connect VCC**).
* The robot already connected to your local Wi-Fi network (for fast backup and SSH).
* Python 3 (`pip install -r uart-root/requirements.txt`) and Docker (to build the static Dropbear binary).

### Locating the UART header

The 4-pin UART header (`J22`, next to test points `T1`–`T4`) is located directly beside the micro-USB port (`J20`/`J21`). Use **115200 8N1**, connecting only **GND**, **TX**, and **RX** (TX ↔ RX crossed):

| Board front (`CRL200S_01_V006`) | Board back (UART highlighted) | Close-up near micro-USB |
| :---: | :---: | :---: |
| ![Board front](images/board_front.jpg) | ![Board back](images/board_back.jpg) | ![UART close-up](images/uart_header_closeup.jpg) |

---

## Step-by-step guide

### 0. Install Python dependency

```sh
python3 -m venv .venv
.venv/bin/pip install -r uart-root/requirements.txt
```

### 1. Boot into a RAM-only root shell (0 NAND writes)

Start the script while the robot is powered off, then power it on with the Power button:

```sh
# First time (stock bootdelay=0 — spams space to catch the ~1 ms autoboot window).
# Optionally add `--save-bootdelay 5` if you want a 5-second U-Boot window on future boots.
.venv/bin/python uart-root/uart_ram_root.py \
  --port /dev/ttyUSB0 \
  --spam-bootdelay0
```

*(If you already saved `bootdelay=5`, omit `--spam-bootdelay0`.)*

When it finishes you will see:
```text
[*] FULL LINUX ROOT SHELL ACTIVE ON UART (0 BYTES WRITTEN TO NAND)!
```

Wait ~10–15 seconds for Wi-Fi to associate and confirm the robot answers `ping <ROBOT_IP>`.

### 2. Take a full verified NAND backup over Wi-Fi

Run `nand_backup.py` **before making any persistent changes**. Replace `<HOST_IP>` with your computer's LAN IP reachable from the robot (the script opens an ephemeral TCP port to receive `dd | nc` streams):

```sh
.venv/bin/python uart-root/nand_backup.py \
  --port /dev/ttyUSB0 \
  --host-ip <HOST_IP> \
  --out ./dumps
```

This pulls all 11 NAND partitions (`nanda`..`nandk`, ~244 MiB total, ~1.5 minutes over Wi-Fi) plus `overlay.tar.gz`, `private_SNN.tar.gz`, `secret.tar.gz`, `partitions.txt`, `MD5SUMS`, and `SHA256SUMS`. Every read-only partition is byte-for-byte MD5-verified against `md5sum /dev/nand*` on the robot.

> **Keep `./dumps` private and backed up!** It contains your device's Wi-Fi credentials, miIO token, and calibration/private data. Never commit it to Git.

### 3. Build static Dropbear (with native `ssh-ed25519` & `scp`)

Why build a static binary instead of using stock OpenWrt `.ipk` packages?
* Legacy `dropbear_2015.71-2_sunxi.ipk` does not support `ssh-ed25519` keys and requires legacy OpenSSH workarounds.
* OpenWrt 21.02+ dynamic `dropbear` packages fail on TinaLinux's older musl (`getrandom` / `explicit_bzero` / `__clock_gettime64` symbol errors).
* A static `armv7` musl `Dropbear 2024.86` binary is only ~314 KiB, has zero shared-library dependencies, falls back cleanly to `/dev/urandom` on Linux 3.4.39, and works out of the box with modern OpenSSH `ed25519` keys.

```sh
./uart-root/build_dropbear_static.sh ./dropbearmulti-armv7
```

### 4. Install persistent SSH into `/overlay`

```sh
.venv/bin/python uart-root/install_ssh.py \
  --port /dev/ttyUSB0 \
  --host-ip <HOST_IP> \
  --binary ./dropbearmulti-armv7 \
  --pubkey ~/.ssh/id_ed25519.pub
```

`install_ssh.py` first tests the binary in `/tmp` (RAM) before writing anything to NAND, then installs `/usr/sbin/dropbear`, symlinks `dropbearkey`/`scp`/`ssh`/`dbclient`, generates host keys in `/etc/dropbear/`, writes `/root/.ssh/authorized_keys`, enables `/etc/init.d/dropbear` (key-only: `-s -g`), unmounts the temporary RAM `/etc/shadow` bind-mount, and starts the daemon.

### 5. Verify SSH and reboot persistence

```sh
ssh root@<ROBOT_IP> 'id; uname -a'
ssh root@<ROBOT_IP> 'sync && reboot'
```

After ~30 seconds the robot boots cleanly through stock `dm-verity` (`Verified OK`), reconnects to Wi-Fi, and starts Dropbear automatically — no physical buttons or UART required from this point on.

### 6. (Optional) Enable persistent Micro-USB access (`rndis,adb` + root `adb shell`)

Stock firmware `3.5.3_0017` still includes `/bin/adbd` and the kernel `android_usb` gadget (`adb`, `rndis`, `acm`), but `/usr/sbin/log-server` runs `echo 0 > /sys/class/android_usb/android0/enable` at boot and stock `/bin/adb_shell` prompts for `/bin/login`.

To re-enable high-speed (480 Mbps) Micro-USB access persistently in `/overlay`:

```sh
ssh root@<ROBOT_IP> 'sh -s' < uart-root/enable_usb_adb.sh
```

This configures a `procd` service (`/etc/init.d/usb-adb`, `S99usb-adb`) with a short boot-window guard against `log-server`, installs an OpenWrt net hotplug hook (`/etc/hotplug.d/net/50-rndis0`) so `rndis0` automatically restores its static IP whenever USB reconnects or `adbd` rebinds the Linux 3.4 composite gadget, replaces `/bin/adb_shell` in `/overlay` with `/bin/ash`, and exposes a composite **`rndis,adb`** gadget:
* **macOS / Linux / Windows (`adb`):**
  ```sh
  adb devices
  adb shell
  adb forward tcp:2222 tcp:22 && ssh -p 2222 root@127.0.0.1
  ```
* **Linux / Raspberry Pi (`rndis0` USB Ethernet):** automatically appears as a 480 Mbps network interface (`usb0` / `enx...`) with the robot at static IP `192.168.42.10/24` (configurable via `RNDIS_IP=...`). If you add a host `udev` rule to assign a stable interface name, match on USB `idVendor=="18d1"`, `idProduct=="4e24"`, and `serial` rather than MAC address, since `android_usb` randomizes the host MAC on `adbd` rebinds.

### 7. Recommended post-root checklist

* **Block Xiaomi cloud / OTA updates** so an unintended OTA cannot wipe `/overlay`:
  ```sh
  ssh root@<ROBOT_IP> 'for d in "" de. ea. in. pv. ru. sg. st. tw. us.; do echo "127.0.0.1 ${d}ot.io.mi.com ${d}ott.io.mi.com"; done >> /etc/hosts && sync'
  ```
* **Set your own `root` password for UART login** (optional — SSH remains key-only via `-s -g`):
  ```sh
  ssh root@<ROBOT_IP> passwd
  ```
* **Watch partition space:** `/overlay` has only ~7.7 MiB free; store larger binaries, maps, or custom software (e.g. Valetudo or VacuumTiger) under `/mnt/UDISK` (~75 MiB free).

---

## Dead ends & hardware notes (to save others time)

* **GD32 MCU power-off timer:** In U-Boot, the GD32 MCU cuts power after ~3–5 minutes regardless of dock status. Do not attempt multi-megabyte UART dumps from U-Boot.
* **Missing U-Boot commands:** `loady`/`loadx`/`loadb`, `tftpput`, and `sunxi_flash write`/`erase` are not compiled into this U-Boot; `mmc0` (microSD) is unpopulated.
* **BusyBox `switch_root` quirk:** Running `switch_root` manually from `/rdinit` fails with `switch_root: /init is not a regular file` unless `/init` exists (`touch /init`), which `/init_sunxi` handles automatically.
* **Root password hashes:** Stock squashfs (`/dev/nandd`) contains the older known Viomi root hash, but the `/dev/nande` overlay overrides `/etc/shadow` with a different hash. You do not need to crack it — use key-based SSH above.
* **TinaLinux `procd` stdout/stderr pipe deadlock:** Do not set `procd_set_param stdout 1` or `procd_set_param stderr 1` on long-running custom daemons (such as `sangam-io`). TinaLinux 3.4.39's older `procd` stops draining the pipe after startup, so once the 64 KiB kernel pipe buffer fills the daemon blocks permanently in `pipe_wait`. Omit those parameters so fds `1`/`2` bind to `/dev/null` (or log directly to a file).
* **Micro-USB power path & cable routing:** The AXP223 PMIC enforces a 500 mA VBUS hardware limit (`REG[0x30]=0x61`) isolated from the 14.4 V battery/motor/LiDAR rail, making it safe to connect directly to a Raspberry Pi USB host port. When the vacuum is powered off, USB 5 V powers only the Allwinner A33 Linux board; holding the physical Power button (~3 s) wakes the 14.4 V rail and GD32 MCU. Route straight Micro-USB connectors carefully so reinserting the 4S battery pack does not physically deflect the recessed plug.
* **Reversibility:** Because `boot` and `rootfs` are untouched, removing `/overlay`'s Dropbear files (or restoring `overlay.tar.gz`) returns the robot to stock.

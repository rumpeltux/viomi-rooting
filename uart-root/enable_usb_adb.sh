#!/bin/sh
# Enable persistent Micro-USB composite gadget (rndis,adb) + passwordless root adb_shell
# on viomi.vacuum.v8 (CRL-200S / TinaLinux 3.4.39).
#
# Only writes to /overlay; stock /rom (squashfs) and dm-verity remain untouched.
#
# Usage from host over SSH:
#   ssh root@<ROBOT_IP> 'sh -s' < uart-root/enable_usb_adb.sh
# Optional override:
#   ssh root@<ROBOT_IP> 'RNDIS_IP=192.168.42.10 sh -s' < uart-root/enable_usb_adb.sh

set -e

RNDIS_IP="${RNDIS_IP:-192.168.42.10}"
RNDIS_MASK="${RNDIS_MASK:-255.255.255.0}"
RNDIS_HOST_MAC="${RNDIS_HOST_MAC:-02:56:49:4f:4d:01}"
RNDIS_DEV_MAC="${RNDIS_DEV_MAC:-02:56:49:4f:4d:02}"

if [ ! -d /sys/class/android_usb/android0 ]; then
	echo "ERROR: /sys/class/android_usb/android0 not found" >&2
	exit 1
fi

if [ ! -x /bin/adbd ]; then
	echo "ERROR: /bin/adbd not found" >&2
	exit 1
fi

# 1. Replace /bin/adb_shell in /overlay (stock /rom/bin/adb_shell calls /bin/login)
cat > /bin/adb_shell << 'EOF'
#!/bin/sh
export ENV='/etc/adb_profile'
export PATH='/usr/sbin:/usr/bin:/sbin:/bin'
if [ "$1" = "-" ]; then
	exec /bin/ash -l
elif [ "$1" = "-c" ]; then
	exec /bin/ash -c "$2"
else
	exec /bin/ash "$@"
fi
EOF
chmod 755 /bin/adb_shell

# 2. Quiet wrapper for stock adbd (it prints verbose debug lines for every packet)
cat > /usr/sbin/adbd-quiet << 'EOF'
#!/bin/sh
exec /bin/adbd </dev/null >/dev/null 2>&1
EOF
chmod 755 /usr/sbin/adbd-quiet

# 3. USB gadget setup helper with a 25-second boot-window guard against stock log-server
#    (log-server runs "echo 0 > /sys/class/android_usb/android0/enable" once at startup).
cat > /usr/sbin/usb-adb-setup << EOF
#!/bin/sh
G=/sys/class/android_usb/android0
[ -d "\$G" ] || exit 1

setup_gadget() {
	echo 0 > "\$G/enable"
	printf '%s' 'Viomi' > "\$G/iManufacturer"
	printf '%s' 'viomi-v8' > "\$G/iProduct"
	SERIAL=\$(sed -n 's/.*boot\\.serialno=\\([^ ]*\\).*/\\1/p' /proc/cmdline)
	[ -n "\$SERIAL" ] || SERIAL="viomi-v8"
	printf '%s' "\$SERIAL" > "\$G/iSerial"
	echo 18d1 > "\$G/idVendor"
	echo 4e24 > "\$G/idProduct"
	echo 1 > "\$G/f_rndis/wceis"
	printf '%s' '${RNDIS_HOST_MAC}' > "\$G/f_rndis/ethaddr" 2>/dev/null || true
	echo 'rndis,adb' > "\$G/functions"
	echo 1 > "\$G/enable"
	ifconfig rndis0 hw ether '${RNDIS_DEV_MAC}' 2>/dev/null || true
	ifconfig rndis0 '${RNDIS_IP}' netmask '${RNDIS_MASK}' up 2>/dev/null || true
}

setup_gadget

(
	i=0
	while [ "\$i" -lt 25 ]; do
		sleep 1
		if [ "\$(cat "\$G/enable" 2>/dev/null)" != "1" ]; then
			setup_gadget
		elif ! ifconfig rndis0 2>/dev/null | grep -q '${RNDIS_IP}'; then
			ifconfig rndis0 hw ether '${RNDIS_DEV_MAC}' 2>/dev/null || true
			ifconfig rndis0 '${RNDIS_IP}' netmask '${RNDIS_MASK}' up 2>/dev/null || true
		fi
		i=\$((i + 1))
	done
) </dev/null >/dev/null 2>&1 &
EOF
chmod 755 /usr/sbin/usb-adb-setup

# 4. Hotplug hook: Linux 3.4 android_usb recreates rndis0 (dropping its IP/MAC)
#    whenever adbd rebinds the composite gadget on USB connect/disconnect.
mkdir -p /etc/hotplug.d/net
cat > /etc/hotplug.d/net/50-rndis0 << EOF
#!/bin/sh
DEV="\${DEVICENAME:-\$INTERFACE}"
[ "\$DEV" = "rndis0" ] || exit 0
case "\$ACTION" in
	add|move)
		ifconfig rndis0 hw ether '${RNDIS_DEV_MAC}' 2>/dev/null || true
		ifconfig rndis0 '${RNDIS_IP}' netmask '${RNDIS_MASK}' up 2>/dev/null || true
		;;
esac
EOF
chmod 755 /etc/hotplug.d/net/50-rndis0

# 5. procd init service (starts after S90robotManager)
cat > /etc/init.d/usb-adb << 'EOF'
#!/bin/sh /etc/rc.common
START=99
STOP=10

USE_PROCD=1

start_service() {
	/usr/sbin/usb-adb-setup
	procd_open_instance
	procd_set_param command /usr/sbin/adbd-quiet
	procd_set_param respawn
	procd_close_instance
}

stop_service() {
	echo 0 > /sys/class/android_usb/android0/enable 2>/dev/null || true
}
EOF
chmod 755 /etc/init.d/usb-adb

/etc/init.d/usb-adb enable
/etc/init.d/usb-adb restart
sync

echo "USB rndis,adb + adbd enabled (rndis0=${RNDIS_IP}/${RNDIS_MASK})."

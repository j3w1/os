#!/usr/bin/env bash
# DESTRUCTIVE ONLY TO THE EXPLICIT NEW, BLANK 620-GiB DATA DISK.
set -Eeuo pipefail
[[ $EUID == 0 ]] || { echo 'Run with sudo.' >&2; exit 1; }
expected_host=${2:-}
_om_out=$(/usr/bin/python3 -IB - <<'PYTHON'
import os, re, stat, tomllib

_USER_RE = re.compile(r'^[a-z_][a-z0-9_-]{0,31}\Z')
_HOST_RE = re.compile(r'^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z')
_UNSAFE_RE = re.compile(r'[\s%$`"\';&|<>()\\{}\[\]*?~!\x00-\x1f\x7f:]')

def _valid_home(value):
    if not isinstance(value, str) or not value or not value.startswith('/') or value in ('/', '/root') or value.startswith('//'):
        raise SystemExit('Unsafe or invalid home in /etc/om/settings.toml.')
    if _UNSAFE_RE.search(value) or '..' in value.split('/'):
        raise SystemExit('Unsafe or invalid home in /etc/om/settings.toml.')
    norm = os.path.normpath(value)
    if norm in ('/', '/root') or norm.startswith('//') or not norm.startswith('/') or _UNSAFE_RE.search(norm):
        raise SystemExit('Unsafe or invalid home in /etc/om/settings.toml.')
    return norm

try:
    fd = os.open('/etc/om/settings.toml', os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as source:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise SystemExit('Unsafe /etc/om/settings.toml ownership, mode or file type.')
        data = tomllib.load(source)
except FileNotFoundError:
    raise SystemExit('Missing /etc/om/settings.toml; set machine_name, linux_user and home first.')
except (OSError, tomllib.TOMLDecodeError):
    raise SystemExit('Cannot read /etc/om/settings.toml as TOML.')

name = data.get('machine_name')
if name is not None and (not isinstance(name, str) or not _HOST_RE.fullmatch(name)):
    raise SystemExit('Unsafe or invalid machine_name in /etc/om/settings.toml.')
user = data.get('linux_user')
home = _valid_home(data.get('home'))
if not isinstance(user, str) or user == 'root' or not _USER_RE.fullmatch(user):
    raise SystemExit('Unsafe or invalid linux_user in /etc/om/settings.toml.')
print(name or '')
print(user)
print(home)
PYTHON
)
readarray -t _om_settings <<<"$_om_out"
[[ -n $expected_host ]] || expected_host=${_om_settings[0]:-}
owner_user=${_om_settings[1]:-}
owner_home=${_om_settings[2]:-}
[[ -n $owner_user && -n $owner_home ]] || { echo 'Set valid linux_user and home in /etc/om/settings.toml.' >&2; exit 1; }
[[ -n $expected_host ]] || { echo 'Set machine_name in /etc/om/settings.toml or pass EXPECTED_HOST after the disk.' >&2; exit 1; }
[[ $(cat /proc/sys/kernel/hostname) == "$expected_host" ]] || { echo 'Current hostname does not match the expected host.' >&2; exit 1; }
D=${1:-}
[[ $# -le 2 && -b $D && $D =~ ^/dev/sd[a-z]+$ ]] || { echo 'Usage: sudo bash 00-prepare-home.sh /dev/sdb [EXPECTED_HOST] (requires /etc/om/settings.toml with valid linux_user and home even when EXPECTED_HOST is given)' >&2; exit 1; }
exec 9>/run/om-home-prepare.lock
flock -n 9 || { echo 'Another /home operation is running.'; exit 1; }
if mountpoint -q /home; then
  [[ $(findmnt -n -o FSTYPE --mountpoint /home) == ext4 && $(df --output=size -B1 /home | tail -1) -gt 600000000000 ]] || { echo '/home is mounted, but not on the intended large ext4 volume. Stop and inspect.'; exit 1; }
  echo '/home already has the expected large ext4 volume. No formatting performed.'; exit 0
fi
! systemctl is-active --quiet orca-serve || { echo 'Drain and stop Orca first.'; exit 1; }
if grep -Eq '^[^#]*[[:space:]]/home[[:space:]]' /etc/fstab; then
  echo 'fstab already declares /home, but it is not mounted. Resolve this instead of formatting another disk.'; exit 1
fi
[[ $(blockdev --getsize64 "$D") == 665719930880 ]] || { echo 'Expected exactly 620 GiB. Inspect lsblk; no changes made.' >&2; exit 1; }
[[ $(lsblk -nrpo NAME "$D" | wc -l) == 1 ]] || { echo 'Disk has partitions; refusing.' >&2; exit 1; }
[[ -z $(wipefs --no-act --noheadings "$D") ]] || { echo 'Disk has a signature; refusing.' >&2; exit 1; }
[[ -z $(lsblk -nrpo MOUNTPOINTS "$D" | tr -d '[:space:]') ]] || { echo 'Disk is mounted; refusing.' >&2; exit 1; }
[[ ! -e /root/home-before-data-disk ]] || { echo 'Previous /home migration exists; inspect it first.'; exit 1; }
command -v parted >/dev/null; command -v rsync >/dev/null
lsblk -o NAME,SIZE,FSTYPE,MOUNTPOINTS,MODEL
printf '\nThis will format %s and move /home to it. Agents must not be running.\n' "$D"
read -r -p "Type FORMAT $D 620GiB to continue: " answer
[[ $answer == "FORMAT $D 620GiB" ]] || { echo "Confirmation did not match; nothing formatted. Required: FORMAT $D 620GiB"; exit 1; }
parted -s "$D" mklabel gpt mkpart om-home ext4 1MiB 100%
udevadm settle
P=${D}1
mkfs.ext4 -m 1 -L om-home "$P"
install -d -m 0755 /mnt/om-home-new
mount "$P" /mnt/om-home-new
rsync -aHAX --numeric-ids /home/ /mnt/om-home-new/
UUID=$(blkid -s UUID -o value "$P")
cp -a /etc/fstab /root/fstab-before-home
# Fail closed if /home cannot mount; deliberately no nofail option.
printf '\nUUID=%s /home ext4 defaults,noatime 0 2\n' "$UUID" >> /etc/fstab
cd /
umount /mnt/om-home-new
mv /home /root/home-before-data-disk
install -d -m 0755 /home
if ! mount /home; then
  rmdir /home
  mv /root/home-before-data-disk /home
  cp -a /root/fstab-before-home /etc/fstab
  echo 'Mount failed; original /home and fstab restored. Do not reformat the data disk.' >&2
  exit 1
fi
systemctl daemon-reload
findmnt --verify
findmnt /home
ls -ld -- "$owner_home" "$owner_home/.ssh"
install -d -m 0700 /var/lib/om
install -d -m 0755 /var/lib/om-hold
printf '%s\n' "$(cat /proc/sys/kernel/random/boot_id)" >/var/lib/om/home-migration-boot
printf '\nOpen a NEW SSH session before closing the old session. Reboot before agents run.\n'
printf 'After a verified reboot, run sudo omctl host disk finalize apply to retire the exact rollback copy.\n'

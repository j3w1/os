"""Prepare an overlay for the pinned OS Phone image without running it."""
import os
from pathlib import Path
import shutil
import stat
import sys


HERE = Path(__file__).resolve().parent
NETWORK_SYSCTLS = frozenset('/proc/sys/net/' + item for item in (
    'ipv4/ping_group_range', 'ipv4/fwmark_reflect', 'ipv6/fwmark_reflect',
    'ipv4/tcp_fwmark_accept', 'ipv4/conf/all/accept_redirects', 'ipv6/conf/all/accept_redirects',
    'ipv4/tcp_default_init_rwnd', 'unix/max_dgram_qlen', 'core/xfrm_acq_expires',
))
PRIVATE_SYS = ('/sys/fs/cgroup', '/sys/fs/bpf')
KERNEL_PATHS = (
    '/proc/sys', '/proc/sysrq-trigger', '/proc/cpu', '/proc/pressure', '/proc/cmdline',
    '/proc/bootconfig', '/proc/vmallocinfo', '/proc/slabinfo', '/proc/pagetypeinfo',
    '/proc/kmsg', '/proc/last_kmsg', '/sys', '/config', '/dev/kmsg',
)
SHARED_MOUNTS = frozenset(('tracefs', 'debugfs', 'pstore', 'configfs'))
MUTATIONS = frozenset(('write', 'copy', 'copy_per_line', 'chmod', 'chown', 'mkdir', 'rmdir',
                       'rm', 'restorecon', 'restorecon_recursive', 'symlink', 'umount', 'file'))
VENDOR_BRIDGE = {
    'ro.enable.native.bridge.exec=1\n': 'ro.enable.native.bridge.exec=0\n',
    'ro.dalvik.vm.isa.arm64=x86_64\n': '',
    'ro.dalvik.vm.native.bridge=libnb.so\n': 'ro.dalvik.vm.native.bridge=0\n',
}


def below(path, roots):
    return any(path == root or path.startswith(root + '/') for root in roots)


def suppress_host_writes(source):
    """Retain guest paths and selected namespace-local tuning. Strip host kernel actions."""
    output = []
    for line in source.splitlines(keepends=True):
        fields = line.split()
        if fields:
            command, *args = fields
            if command == 'mount' and args[0] in SHARED_MOUNTS:
                continue
            if command == 'mount' and args[:3] == ['binder', 'binder', '/dev/binderfs']:
                line = line.replace(' stats=global', '')
            if command in MUTATIONS and any(
                    below(arg, KERNEL_PATHS) and arg not in NETWORK_SYSCTLS and not below(arg, PRIVATE_SYS)
                    for arg in args):
                continue
            if (command == 'exec' and '/system/bin/extra_free_kbytes.sh' in args) or command == 'swapon_all':
                continue
            if command == 'start' and args == ['llkd-${ro.debuggable:-0}']:
                continue
            if command == 'capabilities' and args == ['SYS_BOOT']:
                continue
        output.append(line)
    return ''.join(output)


def secure_properties(source):
    before = 'ro.adb.secure=0\n'
    if source.count(before) != 1:
        raise ValueError('Unexpected upstream ADB property')
    return source.replace(before, 'ro.adb.secure=1\n')


def secure_guest_identity(source):
    properties = [line for line in source.splitlines(keepends=True)
                  if line.partition('=')[0].strip() in ('ro.secure', 'ro.debuggable')]
    if sorted(properties) != ['ro.debuggable=1\n', 'ro.secure=1\n']:
        raise ValueError('Unexpected upstream guest identity properties')
    return source.replace('ro.debuggable=1\n', 'ro.debuggable=0\n')


def suppress_su(root, overlay):
    relative = Path('system/xbin/su')
    source = root / relative
    info = source.lstat()
    if (not source.resolve().is_relative_to(root)
            or (info.st_mode, info.st_uid, info.st_gid, info.st_size) != (stat.S_IFREG | 0o4750, 0, 2000, 51224)):
        raise ValueError('Unexpected upstream su file')
    # Replace the setuid binary without executing code from the base image.
    target = overlay / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.touch(mode=0, exist_ok=False)


def userspace_logd(source):
    """Keep Android's app logs with the service's host log and audit capabilities dropped."""
    daemon, separator, tail = source.partition('\n# Limit SELinux denial generation')
    _, fs, tail = tail.partition('\non fs\n')
    if not (separator and fs and daemon.count('    capabilities SYSLOG AUDIT_CONTROL\n') == 1
            and tail.count('    start logd-auditctl\n') == 2):
        raise ValueError('Unexpected upstream logd configuration')
    return daemon.replace('    capabilities SYSLOG AUDIT_CONTROL\n', '') + fs + tail.split('\non property:', 1)[0]


def native_x86_only(source):
    for original, replacement in VENDOR_BRIDGE.items():
        if source.count(original) != 1:
            raise ValueError('Unexpected upstream native bridge properties')
        source = source.replace(original, replacement)
    return source


def tcp_only_adbd(source):
    """Keep the stock adbd service and its directories, and replace the USB triggers."""
    marker = 'on property:vendor.sys.usb.adb.disabled=*\n'
    if source.count(marker) != 1 or 'service adbd /system/bin/adbd ' not in source:
        raise ValueError('Unexpected upstream adbd service')
    return source.split(marker, 1)[0] + '''on post-fs-data
    setprop service.adb.tcp.port 5555
    start adbd
'''


def preserve_directories(root, overlay):
    """COPY carries directory metadata into the guest, including under a private host umask."""
    for directory, _, _ in os.walk(overlay):
        path = Path(directory)
        source = root / path.relative_to(overlay)
        path.chmod(stat.S_IMODE(source.stat().st_mode))


def prepare(root, context):
    # All edits are copies into the build context. The mounted source image is read only here.
    init = Path('system/etc/init/hw/init.rc')
    usb = Path('system/etc/init/hw/init.usb.rc')
    configfs = Path('system/etc/init/hw/init.usb.configfs.rc')
    logd = Path('system/etc/init/logd.rc')
    system = Path('system/build.prop')
    props = Path('system/system_ext/etc/build.prop')
    vendor = Path('vendor/build.prop')
    overlay = context / 'overlay'
    changed = set()
    for path in sorted(set(root.rglob('*.rc')) | {root / system, root / props, root / vendor}):
        if path.is_symlink() or not path.is_file():
            continue
        if not path.resolve().is_relative_to(root):
            raise ValueError('Unexpected upstream image path')
        relative = path.relative_to(root)
        source = path.read_text()
        if relative == props:
            result = secure_properties(source) + '\nro.logd.kernel=false\nro.logd.auditd=false\n'
        elif relative == system:
            result = secure_guest_identity(source)
        elif relative == vendor:
            result = native_x86_only(source)
        else:
            result = suppress_host_writes(source)
        if relative == usb:
            result = tcp_only_adbd(result)
        if relative == configfs:
            result = '# No USB gadget is configured in OS Phone.\n'
        if relative == logd:
            result = userspace_logd(result)
        if result != source:
            changed.add(relative)
            target = overlay / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(result)
            target.chmod(stat.S_IMODE(path.stat().st_mode) if relative == system else 0o644)
    if not {init, usb, configfs, logd, system, props, vendor, Path('vendor/etc/init/redroid.common.rc')} <= changed:
        raise ValueError('Expected upstream image entries missing')
    suppress_su(root, overlay)
    preserve_directories(root, overlay)
    shutil.copyfile(HERE / 'Containerfile', context / 'Containerfile')


if __name__ == '__main__':
    try:
        prepare(Path(sys.argv[1]).resolve(strict=True), Path(sys.argv[2]))
    except (IndexError, OSError, ValueError):
        sys.exit('OS Phone: could not prepare pinned image overlay')

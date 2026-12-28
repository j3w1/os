# ESXi virtual machines, Arch install and host checks

The exact VM settings, the Arch install, and the checks only the ESXi host can answer. Terms:
**vmx-20** is the ESXi 8 virtual hardware version, **PVSCSI** VMware's paravirtual disk
controller, **VMXNET3** its paravirtual network card, and **TSM-SSH** the ESXi host's own SSH
service.

## Resource budget

Reserve all guest memory for the development VM. The tested machine had 64 GiB. Check host
capacity and the other guests' allocations before increasing memory. For example, to grow to
80 GiB, power off the VM, increase its memory and reservation, boot, then run
`sudo omctl host limits configure` and, after reviewing it, `sudo omctl host limits configure apply`.

ESXi keeps a swap file for configured memory minus reservation even with guest swap off, and small
VMX-overhead swap files can exist. Never delete them by hand.

## Create the VMs

Create/Register → new VM → name it using your `machine_name`; compatibility ESXi 8 / vmx-20; Linux / Other 6.x
or later, 64-bit; datastore `example-ds`.

The following example uses the sizes from a tested machine. To format a new dedicated `/home`
disk, the installer in [REBUILD.md](REBUILD.md) requires a blank disk of exactly 620 GiB.

| Field | Value |
|---|---|
| CPU | Match `dev_vcpu` (tested with 24 vCPU, 12 cores per socket, 2 virtual sockets) |
| CPU reservation / limit / shares | None / Unlimited / Normal |
| CPU affinity, hot add | Unset, Off |
| Nested virtualization / IOMMU / performance counters | Off |
| RAM | Reserve all guest memory (tested with 64 GiB = 65536 MB) |
| RAM limit / shares / hot plug | Unlimited / Normal / Off |
| SCSI | VMware Paravirtual (PVSCSI); no bus sharing |
| Disk 1 | System disk (tested with 80 GiB), thin, Dependent, SCSI 0:0, `example-ds` |
| Disk 2 | Dedicated `/home` disk (tested with 620 GiB), thin, Dependent, SCSI 0:1, `example-ds` |
| NIC | VMXNET3, VM Network, connected and connect at power on, automatic MAC |
| Firmware | EFI; Secure Boot off |
| Boot delay | 5000 ms during installation |
| Video | Default basic display; 3D off |
| Latency sensitivity | Normal |
| USB / IDE / SATA | Nothing extra; keep the default controllers |
| CD/DVD | Verified Arch ISO via SATA; connect at power on during installation |

After saving, reopen the settings and confirm the selected topology (2 × 12 in the example).
If the wizard reports "invalid configuration for device 5", save without the ISO, attach it afterwards, and read
`hostd` if it repeats. Never delete a registered VM's directory to clear a wizard error, and do not
change `Cpu.AllowWideVsmp`, BIOS or NUMA for it.

## Archinstall

Use an independently reviewed installation profile for this machine. Check disk identity and size,
network access, locale, recovery credentials and the destination hostname before writing anything.
Preserve a verified recovery path and use the checklist below to review the selections.

| Menu item | Selection |
|---|---|
| Language / keyboard / locale | English / us / en_US.UTF-8 |
| Disk | Example system disk of 80 GiB |
| Layout | GPT; FAT32 EFI `/boot` about 1 GiB; ext4 root; no separate home |
| Encryption | None |
| Swap / zram | Disabled |
| Bootloader / kernel | systemd-boot / linux-lts only |
| Hostname | `machine_name` from your settings |
| User | `linux_user` from your settings (the built-in owner user until step 2b unlocks custom owner identities), sudo/wheel; a private emergency root password |
| Profile | Minimal, no desktop or audio |
| Network | NetworkManager / DHCP |
| Firewall application | None (no UFW) |
| Timezone / NTP | UTC / enabled |
| Extra packages, dev | `openssh tailscale open-vm-tools inetutils sudo rsync parted python git bind vim` |

These packages are just enough to verify the release and run the DNS preflight; foundation
installs everything else. The files are written for archinstall **4.4**. If a newer ISO renames a
setting, read the menu before installing and fix the file in a reviewed change, not on the ISO.

## Host and benchmark checks

Use the host web interface to check VMFS free space, CPU Ready and ballooning.
If you use TSM-SSH, verify the ESXi host key first and turn it off afterward. Never add a public SSH forward.

1. On **ESXi**, find the VM's ID and read its summary:

   ```sh
   vim-cmd vmsvc/getallvms | grep YOUR_MACHINE_NAME
   vim-cmd vmsvc/get.summary VMID
   ```

   `VMID` is the number the first command prints; `get.config` and `snapshot.get` take it too.
   Require the vCPU count set by `dev_vcpu` and the chosen socket layout, all configured memory
   reserved, unlimited CPU and memory limits, Tools running, a green heartbeat, no consolidation
   needed, and zero ballooned and swapped memory.

2. In `esxtop`, press `c` and read `%RDY` (vCPU waiting for a core), `%CSTP` (co-scheduling stops)
   and `%MLMTD` (held back by a limit), per vCPU. Press `m` and read `MCTLSZ` (ballooned) and
   `SWCUR` (host-swapped); both should be zero. Sustained behaviour under real work matters more
   than an idle chart, and high CPU during a benchmark is not an error.

3. On **dev**, with no other heavy jobs, run a bounded baseline. This example uses the tested 24 vCPU machine.

   ```bash
   B=$HOME/.local/state/om/benchmarks
   mkdir -p "$B"
   sysbench cpu --threads=12 --time=60 run | tee "$B/balanced-cpu12.txt"
   sysbench cpu --threads=24 --time=60 run | tee "$B/balanced-cpu24.txt"
   fio --name=om-file --filename="$HOME/.cache/om-fio-test.bin" --size=2G --rw=randrw --rwmixread=70 --bs=16k --iodepth=16 --ioengine=libaio --direct=1 --runtime=60 --time_based --group_reporting --output="$B/balanced-io.txt"
   rm -f "$HOME/.cache/om-fio-test.bin"
   ```

   Never point fio at a raw disk device or a VMDK. Read the whole output file, not the progress
   line, and compare a real build and test run too.

4. Optionally compare the host power policy. On ESXi:

   ```sh
   esxcli hardware power policy get
   esxcli hardware power policy choices list
   ```

   Note the current policy ID, set High Performance with
   `esxcli hardware power policy set --id=ID` using the ID the host printed, and repeat the tests
   into differently named files. Keep it only if the measured gain justifies the power and heat;
   otherwise set the original ID back. Change one thing at a time: topology, BIOS or power policy.

## Datastore space and snapshots

On ESXi:

```sh
esxcli storage filesystem list
ls -lh /vmfs/volumes/example-ds/YOUR_MACHINE_NAME/
du -h /vmfs/volumes/example-ds/YOUR_MACHINE_NAME/
```

For example, `ls` can show 700 GiB for the tested machine's two thin disks (80 GiB and 620 GiB)
while far less is allocated. Trust `du` and the free bytes.
Divide the byte count by 1,073,741,824 to get GiB. Recheck free space
before adding VMs, snapshots or large build caches.

Judge snapshot state from `snapshot.get`, the consolidation state and the delta files together,
not from an empty `.vmsd`. Never delete VMDKs or swap files by hand.

## Host clock and autostart

1. Check the ESXi host's own time and NTP sources; a guest's `clock-synchronized=yes` says nothing
   about the host.
2. Host → Manage → System → Autostart: globally **Enabled**, start and stop delay 120 seconds,
   stop action **Guest shutdown**, never a hard power off. Start dependencies first. Verify the saved global summary.
3. Stop TSM-SSH when you are done.

Never reboot ESXi to test autostart without an independent recovery path to the host.

## Baseline snapshot

After acceptance, drain jobs, shut dev down cleanly and take a disk-only snapshot with memory
off. Name it with the date and the kit release. Power on and check SSH, the `/home` mount, Orca
and the timers. After a short validation window, normally 24–72 hours, delete (consolidate) it.

**Delete keeps the current state; Revert discards everything since the snapshot.** A snapshot
holds neither edge, the ESXi settings, DNS nor cloud databases, and it is not a backup.

import argparse
import logging
import os
import pathlib
import re
import signal
import subprocess
import sys
import yaml

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))

parser = argparse.ArgumentParser(description="Back up Proxmox VMs, ZFS datasets, and host directories to Restic.")
parser.add_argument(
    "-c",
    "--config",
    type=pathlib.Path,
    default=pathlib.Path("config.yaml"),
    help="Path to config.yaml (default: ./config.yaml)",
)
subparsers = parser.add_subparsers(dest="command", required=True)
subparsers.add_parser("backup", help="Back up all configured VMs and host directories")
restore_parser = subparsers.add_parser("restore", help="Restore a VM's config, disks, and ZFS datasets from the latest backup")
restore_parser.add_argument("vmid", type=int, help="ID of the VM to restore")
args = parser.parse_args()

with args.config.open("r") as file:
    config = yaml.safe_load(file)

env = os.environ.copy()
env["RESTIC_REPOSITORY"] = config["secrets"]["restic_repository"]
env["RESTIC_PASSWORD"] = config["secrets"]["restic_encryption_password"]


def backup():
    for virtualmachine in config.get("virtualmachines", []):
        vmid = str(int(virtualmachine["id"]))
        datasets = virtualmachine.get("datasets", [])
        quiesced = False
        suspended = False

        logging.info("Virtual Machine %s: Beginning backup process", vmid)

        disks = []

        for line in subprocess.run(["qm", "config", vmid], capture_output=True, text=True, check=True).stdout.splitlines():
            key, _, value = line.partition(": ")
            volid, *options = value.split(",")
            if re.match(r"^scsi\d+$", key) and "media=cdrom" not in options and "backup=0" not in options:
                path = subprocess.run(["pvesm", "path", volid], capture_output=True, text=True, check=True).stdout.strip()
                disks.append(path.removeprefix("/dev/"))
                subprocess.run(["lvremove", "-y", f"{path}-backup"], stderr=subprocess.DEVNULL, check=False)

        for dataset in datasets:
            subprocess.run(["zfs", "destroy", f"{dataset}@pve-backup"], stderr=subprocess.DEVNULL, check=False)

        try:
            if virtualmachine.get("requires_quiesce", False):
                logging.info("Virtual Machine %s: Quiescing services now", vmid)
                subprocess.run(["qm", "guest", "exec", vmid, "--", "/usr/local/sbin/quiesce-suspend.sh"], check=True)
                quiesced = True

            if "status: running" in subprocess.run(["qm", "status", vmid], capture_output=True, text=True, check=True).stdout:
                logging.info("Virtual Machine %s: Suspending virtual machine now", vmid)
                subprocess.run(["qm", "suspend", vmid], check=True)
                suspended = True

            for disk in disks:
                logging.info("Virtual Machine %s: Creating snapshot of LVM volume \"%s\"", vmid, disk.split('/')[1])
                subprocess.run(["lvcreate", "-s", "-kn", "-n", f"{disk.split('/')[1]}-backup", disk], check=True)
  
            for dataset in datasets:
                logging.info("Virtual Machine %s: Creating snapshot of ZFS dataset \"%s\"", vmid, dataset)
                subprocess.run(["zfs", "snapshot", f"{dataset}@pve-backup"], check=True)

            if suspended:
                logging.info("Virtual Machine %s: Resuming virtual machine now", vmid)
                subprocess.run(["qm", "resume", vmid], check=True)
                suspended = False

            if quiesced:
                logging.info("Virtual Machine %s: Resuming services now", vmid)
                subprocess.run(["qm", "guest", "exec", vmid, "--", "/usr/local/sbin/quiesce-resume.sh"], check=True)
                quiesced = False

            for disk in disks:
                logging.info("Virtual Machine %s: Adding LVM volume \"%s\" to restic repository", vmid, disk.split('/')[1])
                subprocess.run(
                    [
                        "restic",
                        "backup",
                        "--stdin-filename",
                        f"{disk.split('/')[1]}.raw",
                        "--stdin-from-command",
                        "--",
                        "dd",
                        f"if=/dev/{disk}-backup",
                        "bs=4M",
                        "status=none",
                    ],
                    env=env,
                    check=True,
                )

            snapshot_paths = []

            for dataset in datasets:
                mp = subprocess.run(
                    ["zfs", "get", "-H", "-o", "value", "mountpoint", dataset],
                    capture_output=True,
                    text=True,
                    check=True,
                ).stdout.strip()
                snapshot_paths.append(f"{mp}/.zfs/snapshot/pve-backup")

            backup_paths = [f"/etc/pve/qemu-server/{vmid}.conf", *snapshot_paths]
            logging.info("Virtual Machine %s: Adding config and ZFS snapshots to restic repository (%s)", vmid, ", ".join(backup_paths))
            subprocess.run(["restic", "backup", "--", *backup_paths], env=env, check=True)

        finally:
            logging.info("Virtual Machine %s: Cleaning up from backup", vmid)

            if suspended:
                subprocess.run(["qm", "resume", vmid], check=False)

            if quiesced:
                subprocess.run(["qm", "guest", "exec", vmid, "--", "/usr/local/sbin/quiesce-resume.sh"], check=False)

            for disk in disks:
                subprocess.run(["lvremove", "-y", f"{disk}-backup"], check=False)

            for dataset in datasets:
                subprocess.run(["zfs", "destroy", f"{dataset}@pve-backup"], check=False)

        logging.info("Virtual Machine %s: Backup was successful", vmid)

    resolved_directories = [str(pathlib.Path(directory).resolve()) for directory in config["directories"]]
    logging.info("Backing up hypervisor directories: %s", ", ".join(resolved_directories))
    subprocess.run(["restic", "backup", "--", *resolved_directories], env=env, check=True)


def restore(vmid):
    vmid = str(int(vmid))
    config_path = f"/etc/pve/qemu-server/{vmid}.conf"

    logging.info("Virtual Machine %s: Beginning restore process", vmid)

    if os.path.exists(config_path):
        raise SystemExit(f"Virtual Machine {vmid}: Already exists, remove it before restoring")

    vm_config = subprocess.run(
        ["restic", "dump", "--path", config_path, "latest", config_path],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout

    for line in vm_config.split("\n[")[0].splitlines():
        key, _, value = line.partition(": ")
        if not re.match(r"^scsi\d+$", key):
            continue

        volid, *options = value.split(",")
        if volid == "none" or "media=cdrom" in options or "backup=0" in options:
            continue

        storage, volname = volid.split(":", 1)
        size = next(option.split("=", 1)[1] for option in options if option.startswith("size="))

        logging.info("Virtual Machine %s: Creating LVM volume \"%s\" (%s) on storage \"%s\"", vmid, volname, size, storage)
        subprocess.run(["pvesm", "alloc", storage, vmid, volname, size], check=True)

        path = subprocess.run(["pvesm", "path", volid], capture_output=True, text=True, check=True).stdout.strip()
        subprocess.run(["lvchange", "-ay", path], check=True)

        logging.info("Virtual Machine %s: Restoring LVM volume \"%s\" from restic repository", vmid, volname)

        dump = subprocess.Popen(
            ["restic", "dump", "--path", f"/{volname}.raw", "latest", f"/{volname}.raw"],
            env=env,
            stdout=subprocess.PIPE,
        )
        dd = subprocess.Popen(
            ["dd", f"of={path}", "bs=4M", "conv=sparse", "status=progress"],
            stdin=dump.stdout,
        )
        dump.stdout.close()

        if dd.wait() != 0 or dump.wait() != 0:
            raise SystemExit(f"Virtual Machine {vmid}: Failed to restore LVM volume \"{volname}\"")

    virtualmachine = next((vm for vm in config.get("virtualmachines", []) if str(int(vm["id"])) == vmid), {})

    for dataset in virtualmachine.get("datasets", []):
        if subprocess.run(["zfs", "list", dataset], capture_output=True, check=False).returncode != 0:
            logging.info("Virtual Machine %s: Creating ZFS dataset \"%s\"", vmid, dataset)
            subprocess.run(["zfs", "create", "-p", dataset], check=True)

        mp = subprocess.run(
            ["zfs", "get", "-H", "-o", "value", "mountpoint", dataset],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

        logging.info("Virtual Machine %s: Restoring ZFS dataset \"%s\" from restic repository", vmid, dataset)
        subprocess.run(
            [
                "restic",
                "restore",
                "--path",
                f"{mp}/.zfs/snapshot/pve-backup",
                f"latest:{mp}/.zfs/snapshot/pve-backup",
                "--target",
                mp,
            ],
            env=env,
            check=True,
        )

    with open(config_path, "w") as file:
        file.write(vm_config)

    logging.info("Virtual Machine %s: Restore was successful", vmid)


if args.command == "backup":
    backup()
elif args.command == "restore":
    restore(args.vmid)

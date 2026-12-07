import argparse
import logging
import os
import pathlib
import signal
import subprocess
import sys
import yaml

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)

signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))

parser = argparse.ArgumentParser(description="Back up Proxmox VMs, ZFS datasets, and host directories to Restic.")
parser.add_argument(
    "-c",
    "--config",
    type=pathlib.Path,
    default=pathlib.Path("config.yaml"),
    help="Path to config.yaml (default: ./config.yaml)",
)
args = parser.parse_args()

with args.config.open("r") as file:
    config = yaml.safe_load(file)

env = os.environ.copy()
env["RESTIC_REPOSITORY"] = config["secrets"]["restic_repository"]
env["RESTIC_PASSWORD"] = config["secrets"]["restic_encryption_password"]

for virtualmachine in config.get("virtualmachines", []):
    vmid = str(int(virtualmachine["id"]))
    quiesced = False

    logging.info("Virtual Machine %s: Beginning backup process", vmid)

    created_snapshots: list[str] = []
    snapshot_paths: list[str] = []

    try:
        if virtualmachine.get("requires_quiesce", False):
            logging.info("Virtual Machine %s: Quiescing services now", vmid)
            subprocess.run(["qm", "guest", "exec", vmid, "--", "/usr/local/sbin/quiesce-suspend.sh"], check=True)
            quiesced = True

        for dataset in virtualmachine.get("datasets", []):
            subprocess.run(["zfs", "destroy", f"{dataset}@pve-backup"], stderr=subprocess.DEVNULL, check=False)

            logging.info("Virtual Machine %s: Creating snapshot of ZFS dataset \"%s\"", vmid, dataset)

            snap = f"{dataset}@pve-backup"
            subprocess.run(["zfs", "snapshot", snap], check=True)
            created_snapshots.append(snap)

            mp = subprocess.run(
                ["zfs", "get", "-H", "-o", "value", "mountpoint", dataset],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
            snapshot_paths.append(f"{mp}/.zfs/snapshot/pve-backup")

        logging.info("Virtual Machine %s: Adding VZDump to restic repository", vmid)

        subprocess.run(
            [
                "restic",
                "backup",
                "--stdin-filename",
                f"vm-{vmid}.vma",
                "--stdin-from-command",
                "--",
                "vzdump",
                vmid,
                "--stdout",
                "--compress",
                "0",
            ],
            env=env,
            check=True,
        )

        if snapshot_paths:
            logging.info("Virtual Machine %s: Adding ZFS snapshots to restic repository (%s)", vmid, ", ".join(snapshot_paths))
            subprocess.run(["restic", "backup", "--", *snapshot_paths], env=env, check=True)

    finally:
        logging.info("Virtual Machine %s: Cleaning up from backup", vmid)

        if quiesced:
            subprocess.run(["qm", "guest", "exec", vmid, "--", "/usr/local/sbin/quiesce-resume.sh"], check=False)

        for snap in created_snapshots:
            subprocess.run(["zfs", "destroy", snap], check=False)

    logging.info("Virtual Machine %s: Backup was successful", vmid)

resolved_directories = [str(pathlib.Path(directory).resolve()) for directory in config["directories"]]
logging.info("Backing up hypervisor directories: %s", ", ".join(resolved_directories))
subprocess.run(["restic", "backup", "--", *resolved_directories], env=env, check=True)

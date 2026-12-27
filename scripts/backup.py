#!/usr/bin/python3
"""Pi-hole stopped-volume backup. Run --check before enabling the timer."""

import argparse
import datetime
import fcntl
import gzip
import hashlib
import json
import os
import re
from pathlib import Path
import shutil
import signal
import shlex
import socket
import subprocess
import sys
import tempfile
import time


def validate_config(values):
    required = {"container", "volume", "source", "repo", "destination", "staging"}
    if not isinstance(values, dict) or set(values) != required:
        raise ValueError("Backup config must contain exactly: " + ", ".join(sorted(required)))
    if any(not isinstance(value, str) or not value.strip() for value in values.values()):
        raise ValueError("Backup config values must be nonempty strings")
    for key in ("repo", "destination", "staging"):
        values[key] = Path(values[key])
        if not values[key].is_absolute():
            raise ValueError(f"Backup config {key} must be an absolute path")
    return argparse.Namespace(**values)


def load_config(path):
    return validate_config(json.loads(path.read_text()))


def load_env(path):
    """Read literal BACKUP_ values only; never source/execute the Compose env."""
    fields = {"BACKUP_CONTAINER": "container", "BACKUP_VOLUME": "volume",
              "BACKUP_SOURCE": "source", "BACKUP_DESTINATION": "destination",
              "BACKUP_STAGING": "staging"}
    values = {"repo": str(path.resolve().parent)}
    seen = set()
    for number, line in enumerate(path.read_text().splitlines(), 1):
        line = line.strip()
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, separator, value = line.partition("=")
        key = key.strip()
        if not key.startswith("BACKUP_"):
            continue
        if not separator or key not in fields or key in seen:
            raise ValueError(f"Invalid, unknown, or duplicate backup setting on line {number}")
        # Shell-style quoting is accepted as data. There is no interpolation,
        # command substitution, or dependency on the invoking shell environment.
        words = shlex.split(value, comments=True)
        if len(words) != 1:
            raise ValueError(f"Expected one literal value for {key} on line {number}")
        values[fields[key]] = words[0]
        seen.add(key)
    return validate_config(values)


def write_config(path, config):
    # Publish a complete root-only settings snapshot for the scheduled job.
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            json.dump({key: str(value) for key, value in vars(config).items()}, stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def run(*args, timeout=60):
    return subprocess.check_output(args, text=True, timeout=timeout).strip()


def inspect(container):
    return json.loads(run("docker", "inspect", container))[0]


def git(repo, *args):
    # Root must not refresh/replace the checkout owner's index during status.
    return run("git", "--no-optional-locks", "-c", f"safe.directory={repo}",
               "-C", str(repo), *args)


def check_mount(destination, expected_source):
    # Access triggers systemd's automount. Reject autofs and local fallbacks.
    # Keep the literal /. so path resolution enters the automounted directory.
    run("timeout", "30", "stat", str(destination) + "/.", timeout=35)
    entries = json.loads(run("findmnt", "-J", "-T", str(destination),
                             "-o", "SOURCE,FSTYPE,TARGET"))["filesystems"]
    if not any(e["source"] == expected_source and e["fstype"] in ("nfs", "nfs4")
               and e["target"] == str(destination) for e in entries):
        raise RuntimeError("Expected NFS export is not mounted; refusing local fallback")


def preflight(config):
    repo, destination, staging = config.repo, config.destination, config.staging
    for tool in ("docker", "tar", "git", "dig", "findmnt", "timeout", "stat", "du"):
        if not shutil.which(tool):
            raise RuntimeError(f"Missing command: {tool}")
    for name in (".env", ".secrets/pihole_password"):
        if not (repo / name).is_file() or not (repo / name).stat().st_size:
            raise RuntimeError(f"Missing or empty {repo / name}")
    git(repo, "rev-parse", "HEAD")
    state = inspect(config.container)
    if not state["State"]["Running"]:
        raise RuntimeError("Pi-hole must already be running; refusing a backup during maintenance")
    mounts = [m for m in state["Mounts"] if m["Destination"] == "/etc/pihole"
              and m["Type"] == "volume" and m["Name"] == config.volume]
    if len(mounts) != 1:
        raise RuntimeError("Unexpected /etc/pihole mount")
    volume_path = Path(mounts[0]["Source"])
    check_mount(destination, config.source)
    # Both probes happen before any Docker stop operation.
    for directory in (staging, destination):
        with tempfile.TemporaryFile(dir=directory) as probe:
            probe.write(b"Pi-hole backup write test\n")
            probe.flush()
            os.fsync(probe.fileno())
    size = int(run("du", "-sb", str(volume_path)).split()[0])
    # Uncompressed archive and compressed output coexist during compression.
    required = size * 3 + 256 * 1024 * 1024
    for directory in (staging, destination):
        if shutil.disk_usage(directory).free < required:
            raise RuntimeError(f"Insufficient free space in {directory}: need {required} bytes")
    return state, volume_path


def capture_volume(volume_path, archive, container):
    # Set the restart guard BEFORE stop: even a timed-out stop needs recovery.
    try:
        print("Stopping Pi-hole for local volume capture", flush=True)
        run("docker", "stop", "--time", "30", container)
        stopped = inspect(container)["State"]
        if stopped["Running"]:
            raise RuntimeError("Container did not stop")
        if stopped.get("ExitCode") == 137:
            raise RuntimeError("Pi-hole was killed rather than stopped gracefully; refusing recovery point")
        run("tar", "--numeric-owner", "--acls", "--xattrs", "-cpf", str(archive),
            "-C", str(volume_path), ".", timeout=300)
    finally:
        print("Starting Pi-hole", flush=True)
        run("docker", "start", container)


def check_dns(state):
    # Use the actual published endpoint, not a separately maintained IP setting.
    bindings = state["HostConfig"]["PortBindings"]
    for protocol in ("udp", "tcp"):
        binding = bindings[f"53/{protocol}"][0]
        address = binding["HostIp"] or "127.0.0.1"
        if address == "0.0.0.0":
            address = "127.0.0.1"
        elif address == "::":
            address = "::1"
        for attempt in range(15):
            args = ["dig", f"@{address}", "-p", binding["HostPort"],
                    "example.com", "+time=2", "+tries=1"]
            if protocol == "tcp":
                args.append("+tcp")
            try:
                if "status: NOERROR" in run(*args, timeout=5):
                    break
            except (subprocess.SubprocessError, OSError):
                pass
            if attempt == 14:
                raise RuntimeError(f"Pi-hole {protocol} DNS check failed")
            time.sleep(2)
    print("UDP and TCP DNS checks passed", flush=True)


def digest(path):
    hasher = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def publish(local, destination, expected_source):
    check_mount(destination, expected_source)
    remote = destination
    partial = remote / ("." + local.name + ".partial")
    partial.mkdir(mode=0o700)
    # Incomplete transfers remain visibly .partial, never a completed set.
    for path in sorted(local.iterdir()):
        target = partial / path.name
        with path.open("rb") as source, target.open("xb") as output:
            shutil.copyfileobj(source, output)
            output.flush()
            os.fsync(output.fileno())
        if digest(path) != digest(target):
            raise RuntimeError(f"NAS checksum mismatch: {path.name}")
    final = remote / local.name
    partial.rename(final)
    return final


# Only directories published by this backup format and matching this source are
# eligible. Never traverse unexpected contents or count partial/foreign sets.
KEEP_COMPLETED = 30
SET_NAME = re.compile(r"^(\d{8}T\d{6}Z)-[a-z0-9_]{8}$")
RECOVERY_FILES = {"config.tar.gz", "pihole-data.tar.gz", "manifest.json", "SHA256SUMS"}
CHECKED_FILES = RECOVERY_FILES - {"SHA256SUMS"}


def is_completed_set(path, hostname, volume):
    match = SET_NAME.fullmatch(path.name)
    if not match or path.is_symlink() or not path.is_dir():
        return False
    try:
        datetime.datetime.strptime(match.group(1), "%Y%m%dT%H%M%SZ")
        entries = list(path.iterdir())
        if {entry.name for entry in entries} != RECOVERY_FILES:
            return False
        if any(entry.is_symlink() or not entry.is_file() for entry in entries):
            return False
        manifest = json.loads((path / "manifest.json").read_text())
        if (not isinstance(manifest, dict) or manifest.get("hostname") != hostname or manifest.get("volume") != volume
                or manifest.get("created_utc") != match.group(1)):
            return False
        lines = (path / "SHA256SUMS").read_text().splitlines()
        checks = [re.fullmatch(r"[0-9a-f]{64}  ([a-zA-Z0-9.-]+)", line) for line in lines]
        return (all(checks) and len(checks) == len(CHECKED_FILES)
                and {check.group(1) for check in checks} == CHECKED_FILES)
    except (OSError, ValueError, TypeError, json.JSONDecodeError, UnicodeError):
        # An unreadable or malformed set is preserved for investigation.
        return False


def retention(destination, expected_source, volume, *, published=None, dry_run=False):
    check_mount(destination, expected_source)
    hostname = socket.gethostname()
    candidates = sorted((p for p in destination.iterdir()
                         if is_completed_set(p, hostname, volume)),
                        key=lambda p: p.name, reverse=True)
    print(f"Retention: {len(candidates)} recognized completed sets; keep {KEEP_COMPLETED}", flush=True)
    if published is not None:
        if published not in candidates:
            raise RuntimeError("Published backup is not a recognized retention candidate")
        # Do not prune with a backward clock or other unexpected timestamp order.
        if candidates and candidates[0].name[:16] > published.name[:16]:
            raise RuntimeError("A backup is newer than the just-published set; refusing cleanup")
        candidates.remove(published)
        candidates.insert(0, published)
    expired = candidates[KEEP_COMPLETED:]
    for path in expired:
        if dry_run:
            print(f"Would delete: {path.name}", flush=True)
            continue
        check_mount(destination, expected_source)
        if not is_completed_set(path, hostname, volume):
            raise RuntimeError(f"Retention candidate changed; refusing deletion: {path.name}")
        shutil.rmtree(path)
        print(f"Deleted backup: {path.name}", flush=True)
    if not expired:
        print("Retention: no completed sets to delete", flush=True)
    return len(candidates), len(expired)


def backup(config, state, volume_path):
    repo, destination, staging = config.repo, config.destination, config.staging
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    local = Path(tempfile.mkdtemp(prefix=stamp + "-", dir=staging))
    print(f"Local recovery set: {local}", flush=True)
    # Keep failed staging and partial sets for investigation.
    manifest = {
        "created_utc": stamp, "hostname": socket.gethostname(), "volume": config.volume,
        "backup_config": {key: str(value) for key, value in vars(config).items()},
        "git_commit": git(repo, "rev-parse", "HEAD"),
        "git_status": git(repo, "status", "--porcelain"),
        "image_reference": state["Config"]["Image"], "image_id": state["Image"],
        "image_digests": json.loads(run("docker", "image", "inspect", state["Image"],
                                         "--format", "{{json .RepoDigests}}")),
    }
    (local / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    run("tar", "--numeric-owner", "--acls", "--xattrs", "-czpf", str(local / "config.tar.gz"),
        "-C", str(repo), ".env", ".secrets")
    raw = local / "pihole-data.tar"
    stopped_at = time.monotonic()
    capture_volume(volume_path, raw, config.container)
    check_dns(state)
    manifest["stop_through_dns_validation_seconds"] = round(time.monotonic() - stopped_at, 2)
    (local / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    # Compression and all NAS writes happen after Pi-hole has restarted.
    with raw.open("rb") as source, gzip.open(local / "pihole-data.tar.gz", "wb", compresslevel=1) as target:
        shutil.copyfileobj(source, target)
    raw.unlink()
    run("tar", "-tzf", str(local / "pihole-data.tar.gz"), timeout=300)
    checksums = "".join(f"{digest(p)}  {p.name}\n" for p in sorted(local.iterdir()))
    (local / "SHA256SUMS").write_text(checksums)
    final = publish(local, destination, config.source)
    shutil.rmtree(local)
    print(f"Backup complete and NAS checksums verified: {final}", flush=True)
    retention(destination, config.source, config.volume, published=final)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--check", action="store_true", help="Check prerequisites without stopping Pi-hole")
    modes.add_argument("--retention-dry-run", action="store_true", help="List completed sets that exceed the retention count without deleting or stopping Pi-hole")
    sources = parser.add_mutually_exclusive_group()
    sources.add_argument("--config", type=Path, default=Path("/etc/pihole-backup.json"),
                        help="Deployment settings (default: /etc/pihole-backup.json)")
    sources.add_argument("--env-file", type=Path, help="Read BACKUP_ settings from checkout .env")
    parser.add_argument("--write-config", type=Path,
                        help="Install settings snapshot from --env-file, without running a backup")
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.error("Run with sudo")
    if args.write_config and (args.check or args.retention_dry_run):
        parser.error("--write-config cannot be combined with a check mode")
    if args.write_config and not args.env_file:
        parser.error("--write-config requires --env-file")
    config = load_env(args.env_file) if args.env_file else load_config(args.config)
    os.umask(0o077)
    if args.write_config:
        write_config(args.write_config, config)
        print(f"Installed backup settings: {args.write_config}", flush=True)
        return
    config.staging.mkdir(mode=0o700, parents=True, exist_ok=True)
    config.staging.chmod(0o700)
    with (config.staging / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.retention_dry_run:
            retention(config.destination, config.source, config.volume, dry_run=True)
            return
        state, volume_path = preflight(config)
        check_dns(state)
        print("Preflight passed; Pi-hole is still running", flush=True)
        if not args.check:
            backup(config, state, volume_path)


def interrupted(signum, frame):
    # A graceful service stop still passes through capture_volume's finally.
    raise RuntimeError(f"Interrupted by signal {signum}")


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, interrupted)
    try:
        main()
    except (OSError, RuntimeError, subprocess.SubprocessError, KeyError, ValueError) as error:
        print(f"Backup failed: {error}", file=sys.stderr, flush=True)
        sys.exit(1)

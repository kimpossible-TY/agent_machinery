"""GCE lifecycle for disposable Spot instances and one pinned, shared fallback."""
from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import shlex
import subprocess
import tempfile
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .policy import WARM_SECONDS, ZONES, Policy, Unavailable

BOOT_SECONDS = 180
TRANSFER_SECONDS = 120


class Capacity(Unavailable):
    """Creation explicitly failed because this zone is out of capacity."""


class Lost(Unavailable):
    """The specific Spot instance has disappeared or stopped."""


@dataclass(frozen=True)
class Result:
    code: int
    timed_out: bool
    log: bytes


def _call(argv, *, timeout, data=b""):
    return subprocess.run(argv, input=data, capture_output=True, timeout=timeout)


def _decode(output: bytes, request: dict) -> Result:
    header, separator, log = output.partition(b"\n")
    if not separator or len(header) > 1024 or len(log) > 16 * 1024 * 1024:
        raise Unavailable("incomplete or oversized guest result")
    result = json.loads(header)
    if (not isinstance(result, dict) or result.get("id") != request["id"]
            or result.get("snapshot") != request["snapshot"]
            or type(result.get("code")) is not int or type(result.get("timeout")) is not bool
            or result.get("log_sha256") != hashlib.sha256(log).hexdigest()):
        raise Unavailable("mismatched guest result")
    return Result(result["code"], result["timeout"], log)


def _guest_program() -> str:
    here = Path(__file__).parent
    return "\n".join(((here.parent / "process_groups.py").read_text(),
                      (here / "guest.py").read_text(),
                      "execute(wait_group, terminate_process_group)"))


class Worker:
    def __init__(self, policy: Policy, zone: str):
        self.policy = policy
        self.zone = zone
        self.spot = zone != ZONES[-1]
        self.token = uuid.uuid4().hex
        self.name = "omb-spot-" + self.token if self.spot else policy.standard
        self.instance_id = None if self.spot else policy.standard_id
        self.started = False
        self.reused = self.retained = False
        self.host_key = None
        self.deadline = 0

    @classmethod
    def restore(cls, policy, item):
        if (item["zone"] not in ZONES[:2] or not re.fullmatch("[0-9a-f]{32}", item["token"])
                or not re.fullmatch("[0-9]{1,20}", item["id"])
                or not re.fullmatch("ssh-ed25519 [a-zA-Z0-9+/]+=*", item["key"])):
            raise Unavailable("invalid idle Spot identity")
        worker = cls(policy, item["zone"])
        worker.token = item["token"]
        worker.name = "omb-spot-" + worker.token
        worker.instance_id = item["id"]
        worker.host_key = item["key"]
        worker.deadline = item["deadline"]
        worker.reused = True
        return worker

    def _gcloud(self, action, *options, timeout=30):
        result = _call([
            "gcloud", "compute", "instances", action, self.name,
            "--project=" + self.policy.project, "--zone=" + self.zone,
            "--quiet", "--format=json", *options,
        ], timeout=timeout)
        if result.returncode:
            error = result.stderr.decode(errors="replace")
            zone = f"projects/{self.policy.project}/zones/{self.zone}"
            normalized = " ".join(error.split())
            zone_ref = rf"(?:{re.escape(self.zone)}|{re.escape(zone)})"
            if action == "create" and (
                re.search(r"\b(?:ZONE_RESOURCE_POOL_EXHAUSTED(?:_WITH_DETAILS)?|POOL_CAPACITY_INSUFFICIENT)\b", error)
                or re.search(rf"The zone '{zone_ref}' does not have enough resources available", normalized)
                or re.search(
                    rf"\bAn? '?e2-standard-8'? VM instance is currently unavailable in the '?{zone_ref}'? zone\b",
                    normalized,
                )
            ):
                raise Capacity("Spot capacity unavailable")
            if action == "get-guest-attributes" and "'hostkeys/'" in error and "was not found" in error:
                return []
            if (action in ("describe", "delete", "get-guest-attributes") and self.spot
                    and f"'{zone}/instances/{self.name}' was not found" in error):
                raise Lost("Spot instance no longer exists")
            # Never persist SDK diagnostics that could contain operator data.
            raise Unavailable(f"gcloud {action} failed in {self.zone} (exit {result.returncode})")
        return json.loads(result.stdout or b"null")

    def _describe(self):
        vm = self._gcloud("describe")
        if (not isinstance(vm, dict) or vm.get("name") != self.name
                or str(vm.get("zone", "")).split("/")[-1] != self.zone
                or str(vm.get("machineType", "")).split("/")[-1] != "e2-standard-8"
                or not re.fullmatch(r"[0-9]+", str(vm.get("id", "")))
                or (self.instance_id and str(vm["id"]) != self.instance_id)
                or vm.get("scheduling", {}).get("provisioningModel") != ("SPOT" if self.spot else "STANDARD")
                or (self.spot and vm.get("labels", {}).get("omb-attempt") != self.token)):
            raise Unavailable("unexpected GCE instance identity or configuration")
        self.instance_id = str(vm["id"])
        return vm

    def _create(self, directory: Path, duration: int):
        pubkey = self.policy.read_public_key()
        metadata = directory / "keys"
        metadata.write_text(f"{self.policy.user}:ssh-ed25519 {pubkey} {self.policy.user}\n")
        _, project, _, _, image = self.policy.image.split("/")
        created = self._gcloud(
            "create", "--machine-type=e2-standard-8", "--image=" + image, "--image-project=" + project,
            "--provisioning-model=SPOT", "--maintenance-policy=TERMINATE", "--no-restart-on-failure",
            "--instance-termination-action=DELETE", f"--max-run-duration={duration}s",
            "--boot-disk-type=pd-balanced", "--boot-disk-size=30GB", "--boot-disk-auto-delete",
            "--no-service-account", "--no-scopes", "--labels=omb-attempt=" + self.token,
            "--metadata=block-project-ssh-keys=TRUE,enable-guest-attributes=TRUE",
            "--metadata-from-file=ssh-keys=" + str(metadata), timeout=120,
        )

        if isinstance(created, list) and len(created) == 1 and created[0].get("id"):
            self.instance_id = str(created[0]["id"])

    def _host_key(self):
        if not self.spot:
            return self.policy.standard_key
        if self.host_key:
            return self.host_key
        attributes = self._gcloud("get-guest-attributes", "--query-path=hostkeys/")
        for item in attributes:
            if item.get("namespace") == "hostkeys" and item.get("key") == "ssh-ed25519":
                value = item["value"].split()[0]
                if not re.fullmatch(r"[a-zA-Z0-9+/]+=*", value):
                    raise Unavailable("invalid guest host key")
                return "ssh-ed25519 " + value
        return None

    def _running(self):
        vm = self._describe()
        if self.spot and vm["status"] in ("STOPPING", "TERMINATED"):
            raise Lost("Spot instance stopped")
        return vm

    def _ready(self, directory: Path):
        deadline = time.monotonic() + BOOT_SECONDS
        while time.monotonic() < deadline:
            vm = self._running()
            if vm["status"] == "RUNNING" and (key := self._host_key()):
                address = ipaddress.IPv4Address(vm["networkInterfaces"][0]["accessConfigs"][0]["natIP"])
                hosts = directory / "hosts"
                hosts.write_text(f"omb-{self.instance_id} {key}\n")
                self.ssh = [
                    "ssh", "-F", "/dev/null", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
                    "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3",
                    "-o", "ForwardAgent=no", "-o", "IdentitiesOnly=yes", "-o", "StrictHostKeyChecking=yes",
                    "-o", "GlobalKnownHostsFile=/dev/null", "-o", f"UserKnownHostsFile={hosts}",
                    "-o", f"HostKeyAlias=omb-{self.instance_id}", "-i", self.policy.key,
                    f"{self.policy.user}@{address}",
                ]
                try:
                    probe = _call([*self.ssh, "true"], timeout=15)
                except subprocess.TimeoutExpired:
                    if self.spot:
                        self._running()  # raises Lost if VM disappeared/stopped during boot
                else:
                    if not probe.returncode:
                        self.host_key = key
                        return
                    if b"Host key verification failed" in probe.stderr:
                        raise Unavailable("SSH host identity mismatch")
                    if self.spot and probe.returncode == 255:
                        self._running()
            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(3, remaining))
        raise Unavailable(f"worker unavailable during startup in {self.zone}")

    @contextmanager
    def open(self, duration: int):
        created_or_reused = self.reused
        try:
            with tempfile.TemporaryDirectory(prefix="omb-gce-") as scratch:
                directory = Path(scratch)
                if self.spot and not self.reused:
                    lifetime = duration + (WARM_SECONDS if self.policy.reuse else 0)
                    self.deadline = int(time.time()) + lifetime
                    self._create(directory, lifetime)
                    created_or_reused = True
                elif not self.spot:
                    status = self._describe()["status"]
                    if status == "TERMINATED":
                        self._gcloud("start", timeout=120)
                        self.started = True
                    elif status != "RUNNING":
                        raise Unavailable("standard worker unavailable")
                self._ready(directory)
                yield self
        finally:
            if self.spot and created_or_reused and not self.retained:
                self.delete_spot()

    def delete_spot(self):
        if not self.spot or self.zone not in ZONES[:2] or self.name != "omb-spot-" + self.token:
            raise Unavailable("refusing to delete a non-Spot worker")
        try:
            vm = self._describe()
            deleting = (vm["status"] == "STOPPING" and
                        vm["scheduling"].get("instanceTerminationAction") == "DELETE")
            if not deleting:
                self._gcloud("delete", timeout=120)
        except Lost:
            pass  # GCE already removed our Spot VM during preemption.

    def check(self, command, snapshot, env, timeout, attempt_id):
        request = {"id": attempt_id, "command": command, "timeout": timeout, "env": env,
                   "standard": not self.spot,
                   "snapshot": hashlib.sha256(snapshot).hexdigest()}
        payload = json.dumps(request).encode() + b"\n" + snapshot
        remote = "python3 -I -c " + shlex.quote(_guest_program())
        try:
            proc = _call([*self.ssh, remote], data=payload, timeout=timeout + TRANSFER_SECONDS)
        except subprocess.TimeoutExpired:
            if self.spot:
                self._running()  # raises Lost only on confirmed disappearance
            raise Unavailable("remote check response timed out") from None
        if proc.returncode:
            if self.spot and proc.returncode == 255:
                self._running()
            raise Unavailable(f"remote check transport failed in {self.zone}")
        return _decode(proc.stdout, request)

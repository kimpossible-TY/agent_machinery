"""GCE lifecycle for disposable Spot instances and one pinned, shared fallback."""
from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import selectors
import shlex
import subprocess
import tempfile
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from ..process_groups import terminate_process_group, wait_group
from .guest import BATCH_READY, MAX_LOG_BYTES, MAX_RESULT_BYTES, MAX_RESULT_HEADER_BYTES
from .policy import (
    ZONES,
    Policy,
    Unavailable,
    valid_ed25519_blob,
    valid_host_key,
    valid_instance_id,
    worker_lifetime,
)

BOOT_SECONDS = 180
TRANSFER_SECONDS = 120
MAX_TRANSPORT_BYTES = MAX_LOG_BYTES + 65536  # shared log cap plus bounded header/stderr
MACHINE_TYPE = "e2-standard-8"
CONFIRM_ATTEMPTS = 3
CONFIRM_INTERVAL = 0.25
CONFIRM_TIMEOUT = 5


class Capacity(Unavailable):
    """Creation explicitly failed because this zone is out of capacity."""


class CreateRejected(Unavailable):
    """Creation or start was explicitly rejected; no VM was created or billed."""


class Lost(Unavailable):
    """The specific Spot instance has disappeared or stopped."""


@dataclass(frozen=True)
class Result:
    code: int
    timed_out: bool
    log: bytes


class _Transport:
    def __init__(self, proc, selector):
        self.proc = proc
        self.selector = selector
        self.stderr = bytearray()
        for pipe in (proc.stdin, proc.stdout, proc.stderr):
            os.set_blocking(pipe.fileno(), False)

    def transfer(self, data, deadline, *, count=None):
        """Write a request and collect an exact frame, or close stdin and drain to EOF."""
        proc, selector = self.proc, self.selector
        stdout = bytearray()
        written = 0
        try:
            if data:
                selector.register(proc.stdin, selectors.EVENT_WRITE)
            elif count is None:
                proc.stdin.close()
            if count != 0 and not proc.stdout.closed:
                selector.register(proc.stdout, selectors.EVENT_READ, stdout)
            if not proc.stderr.closed:
                selector.register(proc.stderr, selectors.EVENT_READ, self.stderr)
            while selector.get_map():
                if count is not None and len(stdout) == count and written == len(data):
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not (events := selector.select(remaining)):
                    raise subprocess.TimeoutExpired(proc.args, max(0, remaining))
                for key, event in events:
                    pipe = key.fileobj
                    try:
                        if event == selectors.EVENT_WRITE:
                            try:
                                written += os.write(key.fd, data[written:written + 65536])
                            except (BrokenPipeError, ConnectionResetError):
                                if count is not None:
                                    raise Unavailable("standard batch connection closed") from None
                            else:
                                if written < len(data):
                                    continue
                            selector.unregister(pipe)
                            if count is None:
                                pipe.close()
                            continue
                        limit = MAX_TRANSPORT_BYTES - len(stdout) - len(self.stderr)
                        size = min(65536, limit + 1)
                        if key.data is stdout and count is not None:
                            size = min(size, count - len(stdout))
                        chunk = os.read(key.fd, size)
                        if chunk:
                            if len(chunk) > limit:
                                raise Unavailable("oversized command output")
                            key.data.extend(chunk)
                            if key.data is stdout and len(stdout) == count:
                                selector.unregister(pipe)
                            continue
                    except BlockingIOError:
                        continue
                    selector.unregister(pipe)
                    pipe.close()
                    if pipe is proc.stdout and count is not None:
                        raise Unavailable("incomplete standard batch response")
        finally:
            for fd in list(selector.get_map()):
                selector.unregister(fd)
        return bytes(stdout)

    def finish(self, deadline, data=b""):
        output = self.transfer(data, deadline)
        code = wait_group(self.proc, max(0.0, deadline - time.monotonic()))
        return subprocess.CompletedProcess(self.proc.args, code, output, bytes(self.stderr))


@contextmanager
def _connect(argv):
    with selectors.DefaultSelector() as selector, subprocess.Popen(
        argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        bufsize=0, start_new_session=True,
    ) as proc:
        try:
            yield _Transport(proc, selector)
        except BaseException:
            terminate_process_group(proc)
            raise


def _call(argv, *, timeout, data=b""):
    """Run a command with a shared deadline and bounded, streaming output."""
    deadline = time.monotonic() + timeout
    with _connect(argv) as transport:
        try:
            return transport.finish(deadline, data)
        except subprocess.TimeoutExpired as exc:
            exc.stderr = bytes(transport.stderr)
            raise


def _ssh_identity_failure(stderr):
    diagnostic = (stderr or b"").lower()
    return any(message in diagnostic for message in (
        b"host key verification failed", b"remote host identification has changed",
        b"permission denied", b"authentication failed", b"authentication failures",
    ))


_UNCERTAIN_CREATE_RE = re.compile(
    r"timeout|timed out|deadline|unavailable|internal error|service unavailable|"
    r"\b50[0-9]\b|connection|reset by peer|broken pipe|\beof\b|network|"
    r"already exists|ALREADY_EXISTS|unknown error|rate limit|temporary|"
    # gcloud create/start can accept the request and then fail while polling
    # the operation (for example on compute.zoneOperations.get). The VM may
    # already exist and be billed, so never settle those attempts as zero.
    r"zone[_ ]?operations?|global[_ ]?operations?|operations?\.get|/operations(?:/|\b)|"
    r"\boperations?\b|instances\.(?:get|list)\b|disks\.get\b",
    re.IGNORECASE,
)

_DEFINITE_CREATE_REJECTION_RE = re.compile(
    r"permission[_ ]denied|forbidden|not authorized|required .* permission|"
    r"does not have permission|quota.*exceeded|QUOTA_EXCEEDED|"
    r"INVALID_ARGUMENT|invalid value for field|invalid parameter|"
    r"was not found|NOT_FOUND|BILLING_DISABLED|billing .* not enabled|"
    r"constraints/[^\s]+ violated|violates organization policy",
    re.IGNORECASE,
)


def _create_rejected_error(diagnostic: str) -> bool:
    if _UNCERTAIN_CREATE_RE.search(diagnostic):
        return False
    return bool(_DEFINITE_CREATE_REJECTION_RE.search(diagnostic))


def _remaining_timeout(limit: float, deadline: float | None) -> float:
    if deadline is None:
        return limit
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise Unavailable("worker batch deadline exceeded")
    return min(limit, remaining)


_CAPACITY_CODE = r"ZONE_RESOURCE_POOL_EXHAUSTED(?:_WITH_DETAILS)?|POOL_CAPACITY_INSUFFICIENT"
_YAML_DOCUMENT = re.compile(r"^---[ \t]*\r?\n", re.MULTILINE)
_YAML_ERROR_CODE = re.compile(r"^code:[ \t]*([A-Z0-9_]+)[ \t]*\r?$", re.MULTILINE)
_CREATE_ERROR_HEADER = re.compile(
    r"^ERROR: \(gcloud\.compute\.instances\.create\)[ \t][^\r\n]*\r?\n", re.MULTILINE,
)


def _create_capacity_error(error, diagnostic, zone, resource_zone):
    if re.search(r"permission[_ ]denied|forbidden|not authorized|required .* permission",
                 diagnostic, re.IGNORECASE):
        return False
    # A standalone reason code refers to the scope of this single create request.
    if re.fullmatch(_CAPACITY_CODE, diagnostic):
        return True
    header = _CREATE_ERROR_HEADER.search(error)
    if header:
        body = error[header.end():]
        preamble, *documents = _YAML_DOCUMENT.split(body)
        if documents and not preamble.strip():
            # gcloud prints one YAML document per error. A code inside an
            # indented detail or multiline message is not an operation code.
            for document in documents:
                codes = _YAML_ERROR_CODE.findall(document)
                if len(codes) != 1 or not re.fullmatch(_CAPACITY_CODE, codes[0]):
                    return False
            return True
        # The SDK's plain list formatter can also emit a bare code as an item.
        items = [line.strip() for line in body.splitlines() if line.strip()]
        if items and all(item.startswith("- ") and re.fullmatch(_CAPACITY_CODE, item[2:]) for item in items):
            return True
    zone_ref = rf"(?:{re.escape(zone)}|{re.escape(resource_zone)})"
    return bool(
        re.search(rf"The zone '{zone_ref}' does not have enough resources available\b", diagnostic)
        or re.search(
            rf"\bAn? '?{re.escape(MACHINE_TYPE)}'? VM instance(?: with [^.!?;]+?)?"
            rf" is currently unavailable in the '?{zone_ref}'? zone(?:,? because of\b|\.|$)",
            diagnostic,
        )
    )


def _decode(output: bytes, request: dict) -> Result:
    header, separator, log = output.partition(b"\n")
    if not separator or len(header) > MAX_RESULT_HEADER_BYTES or len(log) > MAX_LOG_BYTES:
        raise Unavailable("incomplete or oversized guest result")
    result = json.loads(header)
    if (not isinstance(result, dict) or result.get("id") != request["id"]
            or result.get("snapshot") != request["snapshot"]
            or type(result.get("code")) is not int or type(result.get("timeout")) is not bool
            or result.get("log_sha256") != hashlib.sha256(log).hexdigest()):
        raise Unavailable("mismatched guest result")
    return Result(result["code"], result["timeout"], log)


def _guest_program(entrypoint="execute(wait_group, terminate_process_group, open_lock_file)") -> str:
    here = Path(__file__).parent
    return "\n".join(((here.parent / "process_groups.py").read_text(),
                      (here.parent / "private_lock.py").read_text(),
                      (here / "guest.py").read_text(),
                      entrypoint))


class Worker:
    def __init__(self, policy: Policy, zone: str):
        self.policy = policy
        self.zone = zone
        self.spot = zone != ZONES[-1]
        self.token = uuid.uuid4().hex
        self.name = "omb-spot-" + self.token if self.spot else policy.standard
        self.instance_id = None if self.spot else policy.standard_id
        self.reused = self.retained = False
        self.deleted = False
        self.may_have_cost = False
        self.host_key = None
        self.deadline = 0
        self._batch_deadline = None

    @classmethod
    def restore(cls, policy, item):
        if (item.get("zone") not in ZONES[:2]
                or not isinstance(item.get("token"), str)
                or not re.fullmatch("[0-9a-f]{32}", item["token"])
                or not valid_instance_id(item.get("id"))
                or not valid_host_key(item.get("key"))):
            raise Unavailable("invalid idle Spot identity")
        worker = cls(policy, item["zone"])
        worker.token = item["token"]
        worker.name = "omb-spot-" + worker.token
        worker.instance_id = item["id"]
        worker.host_key = item["key"]
        worker.deadline = item["deadline"]
        worker.reused = True
        return worker

    def _gcloud(self, action, *options, timeout=30, target=None):
        resource = self.name if target is None else target
        result = _call([
            "gcloud", "compute", "instances", action, resource,
            "--project=" + self.policy.project, "--zone=" + self.zone,
            "--quiet", "--format=json", *options,
        ], timeout=timeout)
        if result.returncode:
            error = result.stderr.decode(errors="replace")
            zone = f"projects/{self.policy.project}/zones/{self.zone}"
            normalized = " ".join(error.split())
            if action == "create" and _create_capacity_error(error, normalized, self.zone, zone):
                raise Capacity("Spot capacity unavailable")
            if (action == "create" or (not self.spot and action == "start")) and _create_rejected_error(normalized):
                # Never persist SDK diagnostics that could contain operator data.
                raise CreateRejected(f"gcloud {action} failed in {self.zone} (exit {result.returncode})")
            if action == "get-guest-attributes" and "'hostkeys/'" in error and "was not found" in error:
                return []
            if (action in ("describe", "delete", "get-guest-attributes") and self.spot
                    and any(f"'{zone}/instances/{value}' was not found" in normalized
                            for value in (self.name, resource))):
                raise Lost("Spot instance no longer exists")
            # Never persist SDK diagnostics that could contain operator data.
            raise Unavailable(f"gcloud {action} failed in {self.zone} (exit {result.returncode})")
        return json.loads(result.stdout or b"null")

    def _describe(self, *, timeout=30):
        vm = self._gcloud("describe", timeout=timeout)
        if not isinstance(vm, dict):
            raise Unavailable("unexpected GCE instance identity or configuration")
        scheduling = vm.get("scheduling", {})
        if not isinstance(scheduling, dict):
            raise Unavailable("unexpected GCE instance identity or configuration")
        if self.spot:
            scheduling_ok = scheduling.get("provisioningModel") == "SPOT"
        else:
            scheduling_ok = (
                scheduling.get("provisioningModel") in (None, "STANDARD")
                and scheduling.get("preemptible") in (None, False)
            )
        labels = vm.get("labels", {})
        if (vm.get("name") != self.name
                or str(vm.get("zone", "")).split("/")[-1] != self.zone
                or str(vm.get("machineType", "")).split("/")[-1] != MACHINE_TYPE
                or not valid_instance_id(vm.get("id"))
                or (self.instance_id and vm["id"] != self.instance_id)
                or not scheduling_ok
                or (self.spot and (not isinstance(labels, dict) or labels.get("omb-attempt") != self.token))):
            raise Unavailable("unexpected GCE instance identity or configuration")
        self.instance_id = vm["id"]
        return vm

    def _create(self, directory: Path, duration: int, *, deadline: float | None = None):
        pubkey = self.policy.read_public_key()
        metadata = directory / "keys"
        metadata.write_text(f"{self.policy.user}:ssh-ed25519 {pubkey} {self.policy.user}\n")
        _, project, _, _, image = self.policy.image.split("/")
        create_timeout = _remaining_timeout(120, deadline)
        self.may_have_cost = True
        created = self._gcloud(
            "create", "--machine-type=" + MACHINE_TYPE, "--image=" + image, "--image-project=" + project,
            "--provisioning-model=SPOT", "--maintenance-policy=TERMINATE", "--no-restart-on-failure",
            "--instance-termination-action=DELETE", f"--max-run-duration={duration}s",
            "--boot-disk-type=pd-balanced", "--boot-disk-size=30GB", "--boot-disk-auto-delete",
            "--no-service-account", "--no-scopes", "--labels=omb-attempt=" + self.token,
            "--metadata=block-project-ssh-keys=TRUE,enable-guest-attributes=TRUE",
            "--metadata-from-file=ssh-keys=" + str(metadata),
            timeout=create_timeout,
        )

        if isinstance(created, list) and len(created) == 1 and created[0].get("id"):
            instance_id = created[0]["id"]
            if not valid_instance_id(instance_id):
                raise Unavailable("unexpected GCE instance identity or configuration")
            self.instance_id = instance_id

    def _host_key(self, *, timeout=30):
        if not self.spot:
            return self.policy.standard_key
        if self.host_key:
            return self.host_key
        attributes = self._gcloud("get-guest-attributes", "--query-path=hostkeys/", timeout=timeout)
        for item in attributes:
            if (isinstance(item, dict) and item.get("namespace") == "hostkeys"
                    and item.get("key") == "ssh-ed25519"):
                raw = item.get("value")
                if not isinstance(raw, str) or not raw.split():
                    raise Unavailable("invalid guest host key")
                value = raw.split()[0]
                if not valid_ed25519_blob(value):
                    raise Unavailable("invalid guest host key")
                return "ssh-ed25519 " + value
        return None

    def _running(self, *, timeout=30):
        vm = self._describe(timeout=timeout)
        if self.spot and vm["status"] in ("STOPPING", "TERMINATED"):
            raise Lost("Spot instance stopped")
        return vm

    def _confirm_loss(self):
        for attempt in range(CONFIRM_ATTEMPTS):
            if attempt:
                time.sleep(CONFIRM_INTERVAL)
            if self._running(timeout=CONFIRM_TIMEOUT)["status"] != "RUNNING":
                return

    def _ready(self, directory: Path, *, deadline: float | None = None):
        ready_deadline = time.monotonic() + BOOT_SECONDS
        if deadline is not None:
            ready_deadline = min(ready_deadline, deadline)
        while time.monotonic() < ready_deadline:
            vm = self._running(timeout=_remaining_timeout(30, ready_deadline))
            if vm["status"] == "RUNNING" and (key := self._host_key(timeout=_remaining_timeout(30, ready_deadline))):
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
                    probe = _call([*self.ssh, "true"], timeout=_remaining_timeout(15, ready_deadline))
                except subprocess.TimeoutExpired as exc:
                    if _ssh_identity_failure(exc.stderr):
                        raise Unavailable("SSH host identity or authentication failed") from None
                    if self.spot:
                        self._running(timeout=_remaining_timeout(30, ready_deadline))  # raises Lost if VM disappeared/stopped during boot
                else:
                    if not probe.returncode:
                        self.host_key = key
                        return
                    if _ssh_identity_failure(probe.stderr):
                        raise Unavailable("SSH host identity or authentication failed")
                    if self.spot and probe.returncode == 255:
                        self._running(timeout=_remaining_timeout(30, ready_deadline))
            remaining = ready_deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(3, remaining))
        raise Unavailable(f"worker unavailable during startup in {self.zone}")

    @contextmanager
    def open(self, duration: int, snapshot_size: int, *, deadline: float | None = None):
        created_or_reused = self.reused
        batch_deadline = time.monotonic() + duration if deadline is None else deadline
        self._batch_deadline = batch_deadline
        try:
            with tempfile.TemporaryDirectory(prefix="omb-gce-") as scratch:
                directory = Path(scratch)
                if self.spot and not self.reused:
                    lifetime = worker_lifetime(self.policy, duration)
                    self.deadline = int(time.time()) + lifetime
                    self._create(directory, lifetime, deadline=batch_deadline)
                    created_or_reused = True
                elif not self.spot:
                    status = self._describe(timeout=_remaining_timeout(30, batch_deadline))["status"]
                    if status == "TERMINATED":
                        # Address the verified instance by its pinned numeric ID so a
                        # same-name replacement cannot receive our start request.
                        start_timeout = _remaining_timeout(120, batch_deadline)
                        self.may_have_cost = True
                        self._gcloud("start", timeout=start_timeout, target=self.instance_id)
                    elif status != "RUNNING":
                        raise Unavailable("standard worker unavailable")
                self._ready(directory, deadline=batch_deadline)
                if self.spot:
                    yield self
                else:
                    remaining_guest = batch_deadline - time.monotonic()
                    if remaining_guest <= 0:
                        raise Unavailable("worker batch deadline exceeded")
                    guest_duration = max(1, int(remaining_guest))
                    entrypoint = (
                        "execute_batch(wait_group, terminate_process_group, open_lock_file, "
                        f"{snapshot_size}, {guest_duration})"
                    )
                    remote = "python3 -I -c " + shlex.quote(_guest_program(entrypoint))
                    with _connect([*self.ssh, remote]) as transport:
                        self.may_have_cost = True
                        self.batch = transport
                        try:
                            handshake_deadline = time.monotonic() + _remaining_timeout(TRANSFER_SECONDS, batch_deadline)
                            ready = transport.transfer(b"", handshake_deadline, count=len(BATCH_READY))
                            if ready != BATCH_READY:
                                raise Unavailable("invalid standard batch handshake")
                            yield self
                            finish_deadline = time.monotonic() + _remaining_timeout(TRANSFER_SECONDS, batch_deadline)
                            result = transport.finish(finish_deadline)
                            if result.returncode or result.stdout:
                                raise Unavailable("standard batch did not close cleanly")
                        finally:
                            self.batch = None
        finally:
            self._batch_deadline = None
            if self.spot and created_or_reused and not self.retained:
                self.delete_spot()
                self.deleted = True

    def delete_spot(self):
        if not self.spot or self.zone not in ZONES[:2] or self.name != "omb-spot-" + self.token:
            raise Unavailable("refusing to delete a non-Spot worker")
        try:
            self._describe()
        except Lost:
            return  # GCE already removed our Spot VM during preemption.
        try:
            # gcloud delete waits for the operation. Address the verified
            # instance by its pinned numeric ID so a same-name replacement
            # cannot be deleted. Only a completed delete or a confirmed
            # "not found" proves the VM and boot disk are gone.
            self._gcloud("delete", timeout=120, target=self.instance_id)
        except Lost:
            pass  # Disappeared between describe and delete; confirmed gone.
        except (Unavailable, subprocess.TimeoutExpired):
            # An automatic delete can start after the pre-delete describe even
            # if it reported RUNNING, making our delete race with it. Re-query
            # this exact instance before deciding cleanup failed; a stopped VM
            # is insufficient evidence to release its hold.
            for attempt in range(CONFIRM_ATTEMPTS):
                if attempt:
                    time.sleep(CONFIRM_INTERVAL)
                try:
                    self._describe(timeout=CONFIRM_TIMEOUT)
                except Lost:
                    return
                except (Unavailable, subprocess.TimeoutExpired):
                    break
            raise

    def check(self, command, snapshot, env, timeout, attempt_id, *, deadline: float | None = None):
        request = {"id": attempt_id, "command": command, "timeout": timeout, "env": env,
                   "standard": not self.spot,
                   "snapshot": hashlib.sha256(snapshot).hexdigest()}
        payload = json.dumps(request).encode() + b"\n" + snapshot
        batch_deadline = self._batch_deadline if deadline is None else deadline
        check_timeout = _remaining_timeout(timeout + TRANSFER_SECONDS, batch_deadline)
        try:
            if not self.spot:
                check_deadline = time.monotonic() + check_timeout
                size = int.from_bytes(self.batch.transfer(payload, check_deadline, count=4), "big")
                if not 0 < size <= MAX_RESULT_BYTES:
                    raise Unavailable("invalid standard batch result size")
                return _decode(self.batch.transfer(b"", check_deadline, count=size), request)
            remote = "python3 -I -c " + shlex.quote(_guest_program())
            proc = _call([*self.ssh, remote], data=payload, timeout=check_timeout)
        except subprocess.TimeoutExpired as exc:
            if self.spot and not _ssh_identity_failure(exc.stderr):
                self._confirm_loss()
            raise Unavailable("remote check response timed out") from None
        if proc.returncode:
            if self.spot and proc.returncode == 255 and not _ssh_identity_failure(proc.stderr):
                self._confirm_loss()
            raise Unavailable(f"remote check transport failed in {self.zone}")
        return _decode(proc.stdout, request)

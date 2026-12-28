"""Host inputs handed off once and bound to an isolated VM run in Runner state."""
import hashlib
import json
import os
from pathlib import Path
import re

from . import path_remap

ENV = "OMB_VM_RUN_CONTEXT"
FIELDS = {"repo", "head", "profile", "protected_base", "operator_profile",
          "base_refs", "path_map", "repo_aliases", "workspaces", "merge_policy_commit", "merge_profile_digest"}
_SHA = re.compile(r"[a-f0-9]{40}|[a-f0-9]{64}")
_TASK = re.compile(r"task-([a-f0-9]{16})\.[a-zA-Z0-9]{8}")


def _sha(value):
    return isinstance(value, str) and _SHA.fullmatch(value) is not None


def _absolute(value):
    return (isinstance(value, str) and Path(value).is_absolute()
            and ".." not in Path(value).parts and not any(c in value for c in "\0\r\n"))


def encode(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":"))


def digest(data):
    return hashlib.sha256(encode(data).encode()).hexdigest()


def _isolated_checkout(repo, canonical=None):
    match = _TASK.fullmatch(repo.name)
    if not match:
        return False
    mirror = repo.parent / f"omb-{match[1]}"
    if canonical == mirror:
        return True
    from .repo_profile import resolve_canonical_repo_root
    return resolve_canonical_repo_root(repo) == mirror


def validate_merge_profile(data, base_profile):
    """Bind the handed-off profile to the trusted base profile plus path remapping only."""
    if not isinstance(data, dict) or data.get("merge_policy_commit") is None:
        return data
    if not isinstance(base_profile, dict) or digest(base_profile) != data.get("merge_profile_digest"):
        raise ValueError("changed_vm_merge_policy")
    expected = path_remap.remap_profile_paths(base_profile, data.get("path_map") or {})
    if data.get("profile") != expected:
        raise ValueError("changed_vm_merge_policy")
    return data


def validate(data, repo, head, *, base_profile=None):
    """Check the handoff before dispatch and again when Runner receives it."""
    if (not isinstance(data, dict) or data.keys() != FIELDS
            or data["repo"] != str(repo) or data["head"] != head
            or not _sha(head) or not _sha(data["protected_base"])
            or (data["merge_policy_commit"] is not None and (
                not _sha(data["merge_policy_commit"])
                or not isinstance(data["merge_profile_digest"], str)
                or not re.fullmatch(r"[0-9a-f]{64}", data["merge_profile_digest"])))
            or (data["merge_policy_commit"] is None and data["merge_profile_digest"] is not None)
            or (data["profile"] is not None and not isinstance(data["profile"], dict))
            or not isinstance(data["operator_profile"], dict)
            or not isinstance(data["base_refs"], dict)
            or not all(ref.strip() and _sha(sha) for ref, sha in data["base_refs"].items())
            or not _absolute(data["workspaces"])
            or not isinstance(data["path_map"], dict)
            or not all(_absolute(src) and dest in (data["repo"], data["workspaces"])
                       for src, dest in data["path_map"].items())
            or not isinstance(data["repo_aliases"], list) or not data["repo_aliases"]
            or not all(_absolute(alias) and data["path_map"].get(alias) == data["repo"]
                       for alias in data["repo_aliases"])):
        raise ValueError("invalid_vm_run_context")
    if data["merge_policy_commit"] is not None:
        if base_profile is None and Path(repo, ".git").exists():
            from .repo_profile import load_merge_policy_profile
            base_profile = load_merge_policy_profile(Path(repo), data["merge_policy_commit"])
        if base_profile is not None:
            validate_merge_profile(data, base_profile)
    return data


def receive(repo, head):
    """Consume the SSH handoff before launching any worker or verifier."""
    raw = os.environ.pop(ENV, None)
    if raw is None:
        if _isolated_checkout(repo):
            raise ValueError("missing_vm_run_context")
        return {}
    data = validate(json.loads(raw), repo, head)
    return {"vm_inputs": data, "vm_inputs_digest": digest(data)}


def for_run(repo, context, *, canonical=None):
    """Use recorded evidence only, including during timer resume and approval."""
    if "vm_inputs" not in context and "vm_inputs_digest" not in context:
        if _isolated_checkout(repo, canonical):
            raise ValueError("missing_vm_run_context")
        return None
    data = context.get("vm_inputs")
    if (not isinstance(data, dict) or context.get("vm_inputs_digest") != digest(data)):
        raise ValueError("invalid_vm_run_context")
    return validate(data, repo, data.get("head"))


def base_ref(inputs, ref):
    ref = ref.strip()
    if inputs is None:
        return ref
    try:
        return inputs["base_refs"][ref]
    except KeyError as exc:
        raise ValueError(f"unbound_vm_protected_base:{ref}") from exc

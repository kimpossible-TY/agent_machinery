# Optional Linux runner

`bin/omb-runner` runs locally. `bin/omb-vm dispatch -- …` can route work to a
dedicated Google Compute Engine instance. The default is local. Configure an
operator-owned `~/.config/omb-runner/remote.json` (or `OMB_REMOTE_CONFIG`):

```json
{"enabled": true, "project": "example-project", "zone": "asia-northeast3-b",
 "instance": "agent-runner-icn", "user": "operator"}
```

Use a dedicated VM with Python 3.11+, Git, SSH and rsync. Verify the host key
out of band and pin it in `known_hosts` under `instance.zone.project`. The
SSH identity defaults to `~/.ssh/google_compute_engine` (`ssh_key` overrides
it). Provision provider and GitHub logins on the VM. `sync-machinery` copies
runtime files, pricing and initial readiness; it does not provision logins.
Run `scripts/setup-agent-vm.sh` only on a disposable Ubuntu VM after reviewing
the package installs, Docker group and system changes. Set `OMB_INSTALL_TIMERS=1`
only to enable automatic quota resumption and idle shutdown. Verify sandbox
support and Git identity on that host before running tasks.

`start`, `sync-machinery`, `sync-repo`, `run` and remote dispatch can start
the instance and incur charges. `omb-runner deliver` keeps its coordinator,
`pr-ownership` ledger, approval pauses, `git push`, status publication, and
`--auto-merge` strictly on the MacBook host while delegating its compute loop
(`VERIFYING` merge review, `FIX_LOOP -> EXECUTING` repair worker, and
`DELIVER_PREPUSH` checks) to the configured Linux VM via `vm_delivery.py` when
`remote.json` is enabled (`--exec-target auto|vm|local`, `--vm`, `--local`,
`--vm-host`, `--vm-ssh-config`; falls back to local for `gui-*` policies,
macOS-only commands, local filesystem origins, or disabled `remote.json`, and
rejects explicit `--vm` in those cases). Use `--local` for private or
host-specific work. Each repository sync creates a new detached worktree. It transfers local
commits, staged and working changes, and Git-visible untracked files. Review
the inputs first. Ignored files are excluded; unsupported inputs and snapshot
mismatches fail the sync. Inspect remote changes before removing a worktree.
Staged plans and explicit local `--catalog`, `--readiness`, and `--decision-file`
inputs live under `~/.cache/omb-staged` for resumption.

`pull-mirror` copies a private SQLite backup and GUI evidence to
`~/.local/state/omb-vm/mirror` without starting a stopped VM. Protect this
directory like the original state. The mirror is bound to its GCP project, zone,
instance, SSH user, and remote state dir (`remote_machinery_root`). After switching targets, automatic dispatch uses the new mirror
once a snapshot has been pulled successfully. Imports are limited to 2 GiB
of compressed input, 2 GiB of file contents, and 100,000 archive entries.
An automatically routed `status` request reads the same immutable SQLite snapshot used
to find the run, even if a refresh replaces the mirror path during the request.
A failed final mirror refresh preserves the remote Runner exit code.
Inspect and remove obsolete mirrors and staged
files after the associated runs have finished.

Automatic dispatch keeps `start` and `review` local when `--work-item-id` or
the selected plan task links to a work item. The VM has a separate registry.
An explicit VM target requires the item to exist there. A review needs a
base from the command or profile. Explicit stages and policy previews also
require a verification policy. The host checks these inputs before startup.
An SSH readiness probe may time out during boot. The dispatcher retries
within the original deadline.

VM sync compares raw tracked file contents and symlink targets along with
the Git changes and visible untracked inputs. If Git checks out different
bytes on the two hosts, for example because of line-ending conversion,
sync stops before the remote run starts. Use a local run for such a tree.

VM staging remaps absolute plan and verifier paths by directory component.
Verification commands remap literal absolute arguments and option values, including
quoted paths and backslash-escaped spaces. Unquoted filename globs still expand,
and quoted or escaped glob characters keep their literal meaning. Use
repository-relative paths for variable and command substitutions. Task goals
and evidence files are uploaded as supplied. The same remapping applies to CLI `--test-cmd`,
`--gui-build-cmd`, `--gui-launch-cmd` (command remapping) and
`--gui-artifact-path` / `--gui-design-skill` (path remapping), in both
`--flag value` and `--flag=value` forms. The host maps both the requested worktree
and its canonical checkout to the same isolated VM checkout. This applies to
paths and commands in the effective profile, including GUI settings, policy
verifiers, and invariant checks. The initial SSH call hands the mapped profile
and its checkout bindings to Runner, which records them with that run in its
state database outside the checkout. Approval and timer resume use the recorded
inputs. An invalid binding rejects approval or blocks the affected run at
timer resume. Other due runs continue using their own bindings. VM dispatch
leaves the operator's shared `repo-profiles` directory alone.

Before starting the VM, dispatch captures the effective plan and `--verify-spec`
once. Screening, base-ref resolution, and staged uploads use that snapshot.
Single-value inputs use their last occurrence. Repository sync checks that the
checkout still matches the one screened before it sends the captured changes.
Requests that cannot be preserved route locally in auto mode and fail before
startup when VM execution is explicitly requested.

The Runner normalizer validates `--verify-spec`. VM screening checks
`gui-live`/`gui-external`, macOS artifact/build/launch/test entries, and
`copy_ignored_paths` declarations. This includes CLI `--copy-ignored-path`
and policy rules that could match a task's allowed write paths, their
descendants, or existing changes. Git-ignored untracked files are excluded
from repository sync. Acceptance plans, design skills, and existing GUI
artifacts referenced inside the checkout must be tracked or Git-visible
untracked inputs. An explicit `--acceptance-plan` is staged separately.
Design skills are resolved with the same canonical-worktree and
`AGENT_SKILLS_ROOT` lookup as local verifiers. Host-only or canonical-only
skills require local execution.
When `start` omits `--repo`, the plan's `project_root` is validated, screened,
synced, and remapped just like an explicit `--repo`. Repositories with Git
submodules stay local. Every base the run may resolve (`--base`, `--review-base`,
per-spec `review_base`, repo-profile `branch_base_ref`) is resolved to a
local commit before start; those commits are bundled into the VM mirror and
the CLI/spec refs are rewritten to the exact SHAs, while any profile
`branch_base_ref` used for protected specs is bound to the host-resolved commit
for the life of the run. The host also checks the protected policy at the
recorded review base, even when the candidate shadows it or the CLI supplies an
explicit base. When the base has no regular profile blob, only the host's
external operator profile can supply the trusted protected scope. Dispatch
routes locally when these inputs cannot be pinned or the SSH handoff is too
large. Explicit VM dispatch rejects the request before startup. An older VM run
without a recorded handoff needs a new dispatch to establish these bindings.

The installation helper, dispatch, Runner and idle watcher use the same
absolute machinery root. Repeated separators, `/./` and trailing slashes are
normalized before building paths or identifying a VM mirror. The allowed
characters are ASCII letters, digits, underscores, dots, hyphens and slashes.
The root needs at least two components and rejects `..` segments. Apply a
timer update with `setup-agent-vm.sh` to install the shared root validator
with the idle watcher.

Non-interactive transfers (repo sync, staged uploads, machinery rsync,
mirror export, `omb-vm ssh` commands) run under the shared admission lock
on the VM and refuse to start once the idle autostop has fenced the boot;
the autostop also observes the transfer-activity fence instead of powering
off mid-transfer. Read-only mirror polls still hold that shared lock during
the export but do not refresh `transfer.activity`, so periodic mirror
refreshes never extend the idle timer. A freshly provisioned VM with no runs
yet is idle (no admission lock or DB) and can auto-stop once uptime exceeds
the idle window; recently finished or approval-paused runs keep the VM up for
the same window.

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
the instance and incur charges. Use `--local` for private or host-specific
work. Each repository sync creates a new detached worktree. It transfers local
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

VM staging remaps absolute plan and verifier paths by directory component.
Verification commands remap literal absolute arguments and option values, including
quoted paths and backslash-escaped spaces, preserving shell argument boundaries.
Use repository-relative paths for shell expansions. Task goals and evidence files
are uploaded as supplied. The same remapping applies to CLI `--test-cmd`,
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

Before the VM is started, dispatch screens the effective inputs and routes
locally (or fails, when `--vm` was forced): `--verify-spec` files are validated
by the Runner normalizer and rejected when they declare `gui-live`/`gui-external`,
macOS artifact/build/launch/test entries, `copy_ignored_paths`, or
acceptance-plan / design-skill paths outside the synced repo; CLI
`--copy-ignored-path` and repo-profile `verification_policy`
`copy_ignored_paths` likewise stay local because ignored files are never synced.
Design skills are resolved with the same canonical-worktree and
`AGENT_SKILLS_ROOT` lookup as local verifiers, so host-only or canonical-only
skills stay local instead of going missing or resolving differently on the VM.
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

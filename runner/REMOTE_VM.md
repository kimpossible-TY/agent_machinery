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
and instance. After switching targets, automatic dispatch uses the new mirror
once a snapshot has been pulled successfully. Imports are limited to 2 GiB
of compressed input, 2 GiB of file contents, and 100,000 archive entries.
An automatically routed `status` request reads the same immutable SQLite snapshot used
to find the run, even if a refresh replaces the mirror path during the request.
A failed final mirror refresh preserves the remote Runner exit code.
The standalone GUI gate can check external signed results if
`OMB_RUNNER_REMOTE_MIRROR_DIR` is set explicitly. It uses local allowed
signers and the trusted base contract. Runner-origin GUI proofs require the
original local evidence chain. Inspect and remove obsolete mirrors and staged
files after the associated runs have finished.

VM staging remaps absolute plan and verifier paths by directory component.
Verification commands remap literal absolute arguments and option values, including
quoted paths. Use repository-relative paths for shell expansions. Task goals and
evidence files are uploaded as supplied.

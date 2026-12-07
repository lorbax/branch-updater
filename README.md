# Branch Updater

Keep selected local branches rebased onto an upstream branch. The updater
uses Codex or Claude Code to resolve text conflicts.

## Install

Use Linux with Python 3.11 or newer and Git 2.38 or newer. From a checkout of
this project, install the command with pipx.

```sh
pipx install .
```

If pipx uses an older Python, pass `--python /path/to/python` with a Python
3.11 or newer interpreter. From a checkout you can also run `./branch-updater`
directly. The command has no third-party Python runtime dependencies.

## Configure targets

The account running the command needs write access to your local repo, read
access to upstream, and a Git committer name and email. For conflict resolution,
install and authenticate Codex or Claude Code under that account. Create a TOML
file such as `branches.toml`.

```toml
resolver = "codex" # or "claude"
timeout_seconds = 600

[[targets]]
id = "login"
repo = "~/src/PROJECT"
upstream = "https://github.com/UPSTREAM_OWNER/PROJECT.git"
branch = "feature/login"
base = "main"
# check = ["python3", "-m", "pytest", "-q"]
```

Add a `[[targets]]` entry for each local branch. IDs are unique. Set `repo` to
your checkout's path and `base` to the upstream branch, such as `main` or
`master`. Relative repo paths are resolved from the config file. The optional
`check` runs in the rebased checkout. A failure prevents the update. Each
Git command, check, and AI attempt has a 600-second timeout by default.

If your local branch is based on another contributor's branch, the updater
keeps using the configured `base` after that branch is merged. Change `base`
in `branches.toml` to the branch that received the merge, such as `master` or
`main`, before the next run. If upstream deletes the contributor's branch
while it is still configured as the base, the fetch fails.

Use upstream branches that advance by fast-forward. If an upstream branch is
force-pushed, reconcile your local branch manually before the next run. A plain
rebase can replay commits that upstream dropped.

Run a single target first, then run the full list.

```sh
python3 ./branch-updater --config branches.toml run login
python3 ./branch-updater --config branches.toml run
```

## Conflict resolution

The bot rebases in a temporary Git repository. It asks the AI to edit regular UTF-8
files with standard Git conflict markers in a separate copy of the project.
The bot applies those edits and resumes the rebase. Resolve binary and
structural conflicts, conflicts with custom marker widths, and files whose
literal text resembles conflict markers manually.

When the rebase and any configured check succeed, the updater applies the result
to the configured local repo. Git fetches from upstream and transfers updates
through the local filesystem. A Git lease protects newer local commits. The
updater refuses to apply a result during an active rebase or if it would
overwrite an untracked or ignored file. Git also requires a clean working tree
to update a checked-out branch.

## Schedule with cron

After verifying a manual run, install the schedule from your checkout.

```sh
./install-cron.sh
```

The installer uses Bash and your user crontab, which requires a running cron
service and permission for your account to use it. It finds `branches.toml` next
to the program and schedules all targets for 5:00 a.m. local time. Output goes
to `branch-updater.log` in the checkout. Cron creates the log when the first
scheduled run starts.

Run the installer again to update its entry. Use `crontab -l` to inspect it.
If you scheduled the updater by hand earlier, remove those entries with
`crontab -e` before installing.

Each run uses its own temporary repository. Overlapping runs may repeat work.
The command logs each result and exits with status 1 if any target fails.

### Remove the schedule

Open your user crontab.

```sh
crontab -e
```

Delete the line ending in `# branch-updater daily`, then save and close the
editor. Confirm the entry is gone with `crontab -l`.

## Tests

```sh
python3 -m unittest discover -s tests -v
```

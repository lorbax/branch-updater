import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from dataclasses import dataclass
from pathlib import Path


CLAUDE_TOOLS = "Read,Edit,Write,Glob,Grep"
RESOLVERS = {
    "codex": [
        "codex", "--ask-for-approval", "never", "exec", "--sandbox", "workspace-write",
        "--skip-git-repo-check", "--ephemeral",
        "-c", "sandbox_workspace_write.exclude_slash_tmp=true",
        "-c", "sandbox_workspace_write.exclude_tmpdir_env_var=true",
        "-c", "sandbox_workspace_write.network_access=false", "-",
    ],
    "claude": [
        "claude", "--print", "--no-session-persistence", "--permission-mode", "dontAsk",
        "--tools", CLAUDE_TOOLS, "--allowedTools", CLAUDE_TOOLS, "--setting-sources", "user",
        "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
    ],
}
CONFLICT_MARKER = re.compile(r"^(<<<<<<<|\|{7}|>>>>>>>)(?= |\r?$)|^=======(?=\r?$)", re.MULTILINE)


class UpdateError(Exception):
    pass


@dataclass
class Target:
    id: str
    repo: str
    upstream: str
    branch: str
    base: str
    check: list[str] | None = None


def read_config(path):
    path = path.expanduser().resolve()
    config = tomllib.loads(path.read_text(encoding="utf-8"))
    resolver = config["resolver"]
    timeout = config.get("timeout_seconds", 600)
    if resolver not in RESOLVERS:
        raise UpdateError('set resolver to "codex" or "claude"')
    if type(timeout) is not int or timeout < 1:
        raise UpdateError("timeout_seconds must be a positive integer")
    if config.keys() - {"resolver", "timeout_seconds", "targets"}:
        raise UpdateError("unknown top-level config field")

    targets = {}
    for entry in config["targets"]:
        target = Target(**entry)
        fields = (target.id, target.repo, target.upstream, target.branch, target.base)
        if not all(isinstance(field, str) and field for field in fields):
            raise UpdateError("target ID, repository path, upstream URL, and branch names must be nonempty strings")
        target.repo = str((path.parent / Path(target.repo).expanduser()).resolve())
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", target.id) or target.id in targets:
            raise UpdateError(f"invalid or duplicate target ID {target.id!r}")
        if target.check is not None and not (
            isinstance(target.check, list) and target.check
            and all(isinstance(arg, str) for arg in target.check)
        ):
            raise UpdateError(f"{target.id}: check must be an array of command arguments")
        targets[target.id] = target

    if not targets:
        raise UpdateError("add at least one [[targets]] entry")
    if len({(target.repo, target.branch) for target in targets.values()}) != len(targets):
        raise UpdateError("each local branch may appear only once")
    return resolver, timeout, targets


def command(args, *, timeout, cwd=None, env=None, stdin=b"", check=True):
    return subprocess.run(
        args, cwd=cwd, env=env, input=stdin, capture_output=True, timeout=timeout, check=check,
    )


def error_message(error):
    if isinstance(error, subprocess.CalledProcessError):
        detail = (error.stdout + error.stderr)[-2000:].decode(errors="replace").strip()
        return f"{error.cmd[0]} failed (exit {error.returncode})\n{detail}".rstrip()
    if isinstance(error, subprocess.TimeoutExpired):
        return f"{error.cmd[0]} timed out after {error.timeout} seconds"
    return str(error)


def read_text_file(path):
    if not path.is_file() or path.resolve() != path:
        raise UpdateError(f"expected a regular file at {path.name!r}")
    contents = path.read_bytes().decode("utf-8")
    if "\0" in contents:
        raise UpdateError(f"expected UTF-8 text in {path.name!r}")
    return contents


def ignore_checkout_entries(directory, names):
    return [name for name in names if name == ".git" or (Path(directory) / name).is_symlink()]


def resolve_conflicts(repo, files, resolver, timeout, env):
    for name in files:
        text = read_text_file(repo / name)
        markers = {match[0] for match in CONFLICT_MARKER.finditer(text)}
        if not {"<<<<<<<", "=======", ">>>>>>>"} <= markers:
            raise UpdateError(f"unsupported conflict in {name!r}. Resolve it manually.")

    with tempfile.TemporaryDirectory(prefix="resolve-", dir=repo.parent) as directory:
        scratch = Path(directory)
        checkout = scratch / "checkout"
        shutil.copytree(repo, checkout, ignore=ignore_checkout_entries)
        prompt = (
            "Resolve the Git conflicts in the listed files under checkout/. Preserve the intent "
            "of both changes. Save the files in place and leave Git operations to the caller.\n"
            f"Paths relative to checkout/:\n{json.dumps(files)}\n"
        )
        agent_env = env.copy()
        for key in ("SSH_AUTH_SOCK", "GH_TOKEN", "GITHUB_TOKEN", "CLAUDECODE"):
            agent_env.pop(key, None)
        result = command(
            RESOLVERS[resolver], cwd=scratch, env=agent_env, timeout=timeout,
            stdin=prompt.encode(), check=False,
        )
        if result.returncode:
            raise UpdateError(f"{resolver} resolver exited with status {result.returncode}")

        for name in files:
            text = read_text_file(checkout / name)
            if CONFLICT_MARKER.search(text):
                raise UpdateError(f"{resolver} left conflict markers in {name!r}")
            (repo / name).write_bytes(text.encode("utf-8"))


def file_names(output):
    return [name for name in os.fsdecode(output).split("\0") if name]


def protect_worktree(git, local_repo, branch_ref, original, tip):
    branch = b"branch " + os.fsencode(branch_ref)
    records = git("worktree", "list", "--porcelain", "-z", cwd=local_repo).stdout
    for record in records.split(b"\0\0"):
        location, *fields = record.split(b"\0")
        if branch not in fields and b"detached" not in fields:
            continue
        worktree = Path(os.fsdecode(location.removeprefix(b"worktree ")))
        if not worktree.is_dir():
            continue
        git_dir = Path(os.fsdecode(git("rev-parse", "--absolute-git-dir", cwd=worktree).stdout.removesuffix(b"\n")))
        if any((git_dir / state).exists() for state in ("rebase-merge", "rebase-apply")):
            raise UpdateError(f"finish the active rebase in {worktree} first")
        if branch not in fields:
            continue

        changes = git("diff", "--name-only", "-z", "--no-renames", "--diff-filter=AT", original, tip).stdout
        incoming = {Path(name) for name in file_names(changes)}
        if not incoming:
            continue
        parents = {parent for path in incoming for parent in path.parents}
        for name in file_names(git("ls-files", "--others", "-z", cwd=worktree).stdout):
            path = Path(name)
            if path in incoming or path in parents or incoming.intersection(path.parents):
                raise UpdateError(f"the update would overwrite local file {name!r}")


def update_target(target, resolver, timeout, env):
    with tempfile.TemporaryDirectory(prefix="branch-updater-") as directory:
        repo = Path(directory).resolve()
        git_env = dict(env, GIT_EDITOR="true", GIT_LITERAL_PATHSPECS="1", GIT_TERMINAL_PROMPT="0")

        def git(action, *args, cwd=repo, check=True, local_only=False):
            return command(
                ["git", "-c", "core.hooksPath=/dev/null", "-c", "rerere.enabled=false",
                 "-c", "submodule.recurse=false", "-c", "maintenance.auto=false", action, *args],
                cwd=cwd, env=dict(git_env, GIT_ALLOW_PROTOCOL="file") if local_only else git_env,
                timeout=timeout, check=check,
            )

        def commit(ref):
            return git("rev-parse", "--verify", f"{ref}^{{commit}}").stdout.decode().strip()

        def fetch(location, ref, *, local_only=False):
            git("fetch", "--no-tags", "--no-recurse-submodules", "--", location, ref, local_only=local_only)
            return commit("FETCH_HEAD")

        branch_ref = f"refs/heads/{target.branch}"
        base_ref = f"refs/heads/{target.base}"
        for ref in (branch_ref, base_ref):
            git("check-ref-format", ref)
        object_format = git("rev-parse", "--show-object-format", cwd=target.repo).stdout.decode().strip()
        git("init", "--quiet", "--template=", f"--object-format={object_format}")
        original = fetch(target.repo, branch_ref, local_only=True)
        base = fetch(target.upstream, base_ref)
        common = git("merge-base", original, base, check=False)
        if common.returncode == 1:
            raise UpdateError("the local branch and upstream have unrelated histories")
        common.check_returncode()
        if common.stdout.decode().strip() == base:
            print(f"{target.id}: already contains upstream/{target.base}")
            return

        # Older runs may have already prepared this exact rebase.
        saved_ref = f"refs/heads/branch-updater/{target.id}/{original}-{base}"
        saved = git("rev-parse", "--verify", "--quiet", saved_ref, cwd=target.repo, check=False)
        if saved.returncode != 1:
            saved.check_returncode()
            git("checkout", "--quiet", "--detach", fetch(target.repo, saved_ref, local_only=True))
        else:
            git("checkout", "--quiet", "--detach", original)
            result = git(
                "rebase", "--merge", "--no-fork-point", "--no-rebase-merges", "--no-update-refs",
                "--no-autosquash", base, check=False,
            )
            while result.returncode:
                files = file_names(git("diff", "--name-only", "--diff-filter=U", "-z").stdout)
                if not files:
                    result.check_returncode()
                resolve_conflicts(repo, files, resolver, timeout, env)
                git("add", "--", *files)
                result = git("rebase", "--continue", check=False)

        tip = commit("HEAD")
        git("merge-base", "--is-ancestor", base, tip)
        if target.check:
            command(target.check, cwd=repo, env=git_env, timeout=timeout)
            if commit("HEAD") != tip or git("status", "--porcelain", "--untracked-files=no").stdout:
                raise UpdateError("the configured check changed tracked files or the rebased commit")
        protect_worktree(git, target.repo, branch_ref, original, tip)
        git("push", "--porcelain", "--no-follow-tags", "--recurse-submodules=no",
            "--receive-pack=git -c core.hooksPath=/dev/null -c receive.denyCurrentBranch=updateInstead receive-pack",
            f"--force-with-lease={branch_ref}:{original}", "--", target.repo, f"{tip}:{branch_ref}",
            local_only=True)
        print(f"{target.id}: updated local branch {target.branch} to {tip}")


def main():
    parser = argparse.ArgumentParser(prog="branch-updater", description="Keep tracked branches rebased on upstream.")
    parser.add_argument("--config", required=True, type=Path, metavar="PATH")
    commands = parser.add_subparsers(required=True)
    commands.add_parser("run", help="update tracked branches").add_argument("id", nargs="?", metavar="ID")
    args = parser.parse_args()

    try:
        resolver, timeout, targets = read_config(args.config)
        local = command(["git", "rev-parse", "--local-env-vars"], timeout=timeout).stdout.decode().split()
    except (KeyError, TypeError, ValueError, UpdateError, OSError, subprocess.SubprocessError) as error:
        parser.error(error_message(error))
    if args.id is not None and args.id not in targets:
        parser.error(f"unknown target ID {args.id!r}")
    selected = [targets[args.id]] if args.id is not None else list(targets.values())

    env = {key: value for key, value in os.environ.items() if key not in local}

    failed = False
    for target in selected:
        try:
            update_target(target, resolver, timeout, env)
        except (UpdateError, OSError, ValueError, subprocess.SubprocessError) as error:
            print(f"{target.id}: {error_message(error)}", file=sys.stderr)
            failed = True
    return int(failed)

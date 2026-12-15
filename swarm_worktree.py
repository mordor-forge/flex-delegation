"""Opt-in per-member git worktrees, local swarm integration, and deterministic worktree gc.

Pure stdlib plus ``git`` subprocesses (no Hermes runtime imports) so the same
gardener can run from the swarm broker, the ``flex_swarm`` tool, ``/swarm gc``,
and standalone scripts. All mutations stay inside worktrees under
``worktrees_root`` (default ``~/worktrees``, overridable with the
``FLEX_SWARM_WORKTREES_ROOT`` environment variable or an explicit argument):
the user's main working tree, its checked-out branch, and ``main`` are never
mutated, and nothing is ever pushed.

Layouts handled by this module::

    swarm worker:   <root>/<repo>/swarm-<swarm-id>-<member>   branch swarm-member/<swarm-id>/<member>
    swarm staging:  <root>/<repo>/swarm-<swarm-id>-integration  local branch swarm/<swarm-id>
    wave slot:      <worktree_base>/wave-<campaign-id>-<slot> branch wave/<campaign-id>/<slot>

Git's files backend cannot store ``refs/heads/swarm/<id>`` and
``refs/heads/swarm/<id>/<member>`` at the same time (a ref cannot be both a
file and a directory), so worker branches live under the dedicated
``swarm-member/`` namespace. The integration branch keeps the documented
``swarm/<id>`` name and is the single local branch the user reviews and pushes
explicitly. ``integrate_swarm_branches`` merges worker branches sequentially
into that branch inside a temporary staging worktree (never the main working
tree), aborts and reports conflicts without losing work, and prunes clean
merged worker worktrees afterwards. ``gc_worktrees`` previews or removes
finished ``swarm-*`` / ``wave-*`` worktrees while refusing to touch active
swarms, active waves, dirty trees, or unmerged branches unless forced.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

# Swarm statuses whose worktrees must never be garbage collected.
ACTIVE_SWARM_STATUSES = ("active", "paused", "verifying")
# Member statuses that pin a worktree even when the swarm itself is finished.
ACTIVE_MEMBER_STATUSES = ("active", "waiting", "interrupted")
# Wave campaign statuses considered finished (everything else is active work).
FINISHED_WAVE_STATUSES = ("verified", "rejected")

_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_GIT_TIMEOUT_SECONDS = 120
# Marker file written into our temporary integration worktree so a plain-directory
# leftover can be proven ours before any recursive delete.
_STAGING_MARKER = ".swarm-staging"
# Durable ref recording the commit our last integration left on ``swarm/<id>`` so a
# re-run can prove the branch still holds only our merges (never user commits).
_INTEGRATION_REF_PREFIX = "refs/swarm-integration/"


class WorktreeError(ValueError):
    """Actionable error raised by the Flex Swarm worktree manager."""


# --------------------------------------------------------------------------- naming


def _validate_component(raw: Any, label: str) -> str:
    val = str(raw or "").strip()
    if not _ID_RE.match(val) or ".." in val:
        raise WorktreeError(
            f"Invalid {label} {val!r}: use 1-64 chars matching [A-Za-z0-9._-], starting alphanumeric."
        )
    return val


def member_slug(member_name: Any) -> str:
    """Filesystem- and ref-safe slug for a member name (``@alice`` -> ``alice``)."""
    raw = str(member_name or "").strip().lstrip("@")
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", raw)
    slug = slug.replace("..", ".").strip(".-")
    if not slug:
        slug = "member"
    if slug.endswith(".lock"):
        slug += "-wt"
    # Reserve the staging directory name so a member called "integration" cannot
    # collide with the temporary merge worktree.
    if slug == "integration":
        slug = "integration-member"
    return slug[:120]


def worker_branch(swarm_id: str, member_name: Any) -> str:
    """Branch for one swarm worker.

    Kept outside ``swarm/<id>/...`` because git cannot also hold the
    ``swarm/<id>`` integration branch (ref file vs directory conflict).
    """
    return f"swarm-member/{_validate_component(swarm_id, 'swarm_id')}/{member_slug(member_name)}"


def default_worktrees_root() -> Path:
    """Resolve the worktrees root: ``FLEX_SWARM_WORKTREES_ROOT`` or ``~/worktrees``."""
    env = os.environ.get("FLEX_SWARM_WORKTREES_ROOT", "").strip()
    if env:
        return Path(env).expanduser().resolve()
    return (Path.home() / "worktrees").resolve()


def _resolve_root(worktrees_root: Any) -> Path:
    if worktrees_root is not None and str(worktrees_root).strip():
        return Path(str(worktrees_root)).expanduser().resolve()
    return default_worktrees_root()


# --------------------------------------------------------------------------- git plumbing


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(repo),
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise WorktreeError(f"git {' '.join(args)} could not run in {repo}: {exc}") from exc
    if check and proc.returncode != 0:
        detail = " ".join((proc.stderr or proc.stdout or "").split())
        raise WorktreeError(
            f"git {' '.join(args)} failed in {repo} (rc={proc.returncode}): {detail[-400:] or 'unknown error'}"
        )
    return proc


def _git_out(repo: Path, *args: str) -> str:
    proc = _git(repo, *args, check=False)
    return proc.stdout.strip() if proc.returncode == 0 else ""


def _repo_root(repo_path: Any) -> Path:
    repo = Path(str(repo_path or "")).expanduser()
    if not str(repo_path or "").strip() or not repo.is_dir():
        raise WorktreeError(f"repo_path is not an existing directory: {repo_path!r}")
    toplevel = _git_out(repo, "rev-parse", "--show-toplevel")
    if not toplevel:
        raise WorktreeError(f"repo_path is not a git repository: {repo}")
    return Path(toplevel).resolve()


def _resolve_commit(repo: Path, ref: str) -> str:
    want = str(ref or "HEAD").strip() or "HEAD"
    sha = _git_out(repo, "rev-parse", "--verify", f"{want}^{{commit}}")
    if not sha:
        raise WorktreeError(f"Unknown git ref {want!r} in {repo}.")
    return sha


def _branch_exists(repo: Path, branch: str) -> bool:
    return bool(_git_out(repo, "rev-parse", "--verify", f"refs/heads/{branch}"))


def _worktree_info(path: Any) -> Optional[dict[str, str]]:
    """Describe ``path`` when it is a git worktree; ``None`` otherwise."""
    p = Path(str(path or "")).expanduser()
    if not str(path or "").strip() or not p.is_dir():
        return None
    inside = _git_out(p, "rev-parse", "--is-inside-work-tree")
    if inside != "true":
        return None
    top = _git_out(p, "rev-parse", "--show-toplevel")
    common = _git_out(p, "rev-parse", "--git-common-dir")
    if not top or not common:
        return None
    common_path = Path(common)
    if not common_path.is_absolute():
        common_path = (p / common_path).resolve()
    repo_path = str(common_path.parent) if common_path.name == ".git" else ""
    return {
        "path": str(Path(top).resolve()),
        "repo_path": repo_path,
        "branch": _git_out(p, "rev-parse", "--abbrev-ref", "HEAD"),
        "head": _git_out(p, "rev-parse", "HEAD"),
    }


def _remove_worktree(repo: Path, path: Path, *, force: bool) -> bool:
    args = ["worktree", "remove", str(path)]
    if force:
        args.append("--force")
    proc = _git(repo, *args, check=False)
    if proc.returncode == 0:
        return True
    # A crashed worktree may leave stale admin metadata; prune and retry once.
    _git(repo, "worktree", "prune", check=False)
    return _git(repo, *args, check=False).returncode == 0


def _staging_is_ours(repo: Path, path: Path) -> bool:
    """True when ``path`` is provably one of our temporary integration worktrees.

    A path qualifies when it carries our marker file or its ``.git`` gitdir file
    points into ``<repo>/.git/worktrees/``. Anything else must never be deleted.
    """
    if (path / _STAGING_MARKER).is_file():
        return True
    git_file = path / ".git"
    if not git_file.is_file():
        return False
    try:
        text = git_file.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return False
    match = re.match(r"gitdir:\s*(.+)", text)
    if not match:
        return False
    target = Path(match.group(1).strip()).expanduser()
    if not target.is_absolute():
        target = (path / target).resolve()
    try:
        worktrees_dir = (repo / ".git" / "worktrees").resolve()
        return os.path.commonpath([str(target.resolve()), str(worktrees_dir)]) == str(worktrees_dir)
    except ValueError:
        return False


def _mark_staging(path: Path) -> None:
    try:
        (path / _STAGING_MARKER).write_text("flex-swarm integration staging\n", encoding="utf-8")
    except OSError:  # pragma: no cover - a read-only worktree still integrates/removes normally
        pass


def _discard_staging(repo: Path, staging: Path) -> None:
    """Remove a temporary integration worktree (never an arbitrary directory).

    A plain-directory leftover is deleted only when :func:`_staging_is_ours`
    proves it is ours; anything else fails closed with an actionable error.
    """
    info = _worktree_info(staging)
    if info is not None:
        _remove_worktree(repo, staging, force=True)
    elif staging.exists():
        if not _staging_is_ours(repo, staging):
            raise WorktreeError(
                f"Refusing to delete {staging}: it is not a Flex Swarm integration worktree. "
                "Move or remove it yourself, then retry integration."
            )
        shutil.rmtree(staging, ignore_errors=True)
    _git(repo, "worktree", "prune", check=False)


def _set_integration_marker(repo: Path, swarm_id: str, commit: str) -> None:
    """Record the commit our integration left on ``swarm/<id>`` (fail-soft)."""
    marker = str(commit or "").strip()
    if not marker:
        return
    _git(repo, "update-ref", f"{_INTEGRATION_REF_PREFIX}{swarm_id}", marker, check=False)


def _integration_marker(repo: Path, swarm_id: str) -> str:
    return _git_out(repo, "rev-parse", "--verify", f"{_INTEGRATION_REF_PREFIX}{swarm_id}")


def _is_ancestor(repo: Path, commit: str, ref: str) -> bool:
    if not commit or not ref:
        return False
    return _git(repo, "merge-base", "--is-ancestor", commit, ref, check=False).returncode == 0


def _backup_branch_name(swarm_id: str) -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%f")
    return f"swarm-backup/{swarm_id}-{stamp}"


# --------------------------------------------------------------------------- provision


def provision_member_worktree(
    repo_path: Any,
    swarm_id: str,
    member_name: Any,
    base_ref: str = "HEAD",
    worktrees_root: Any = None,
) -> dict[str, str]:
    """Create (or reuse) the isolated worktree + branch for one worker.

    Returns ``{"worktree_path": ..., "branch": ...}``. The main working tree and
    its checked-out branch are never touched. Calls are idempotent: an existing
    worktree on the expected branch is returned as-is, and a stale member branch
    without a worktree is re-attached instead of losing commits.
    """
    repo = _repo_root(repo_path)
    sid = _validate_component(swarm_id, "swarm_id")
    slug = member_slug(member_name)
    root = _resolve_root(worktrees_root)
    worktree_path = root / repo.name / f"swarm-{sid}-{slug}"
    branch = worker_branch(sid, member_name)

    base_commit = _resolve_commit(repo, base_ref)

    existing = _worktree_info(worktree_path)
    if existing is not None:
        if existing["repo_path"] == str(repo) and existing["branch"] == branch:
            return {"worktree_path": str(worktree_path), "branch": branch}
        raise WorktreeError(
            f"Worktree path {worktree_path} already exists for a different repo/branch "
            f"(repo={existing['repo_path']!r}, branch={existing['branch']!r}); "
            "remove it with `git worktree remove` or run /swarm gc first."
        )
    if worktree_path.exists():
        raise WorktreeError(f"Path {worktree_path} exists but is not a git worktree; refusing to overwrite it.")

    worktree_path.parent.mkdir(parents=True, exist_ok=True)
    if _branch_exists(repo, branch):
        # Reuse the existing member branch (retry after a crash) so commits survive.
        _git(repo, "worktree", "add", str(worktree_path), branch)
    else:
        _git(repo, "worktree", "add", "-b", branch, str(worktree_path), base_commit)
    return {"worktree_path": str(worktree_path), "branch": branch}


# --------------------------------------------------------------------------- integration


def _normalize_members(swarm_id: str, members: Any) -> list[dict[str, Any]]:
    if members is None:
        return []
    if isinstance(members, (str, bytes)):
        members = [members]
    out: list[dict[str, Any]] = []
    for item in members:
        if isinstance(item, Mapping):
            name = str(item.get("name") or item.get("member") or "").strip()
            branch = str(item.get("branch") or "").strip()
            worktree_path = str(item.get("worktree_path") or "").strip()
            approved = item.get("approved", True)
        else:
            name = str(item or "").strip()
            branch = ""
            worktree_path = ""
            approved = True
        if not name and branch:
            # Accept provision results ({"worktree_path", "branch"}) directly.
            name = "@" + branch.split("/")[-1]
        if not name:
            raise WorktreeError("Every integration member needs a name (or '@name').")
        if not branch:
            branch = worker_branch(swarm_id, name)
        out.append(
            {
                "member": name,
                "branch": branch,
                "worktree_path": worktree_path,
                "approved": bool(approved),
            }
        )
    return out


def _merge_in_progress(worktree: Path) -> bool:
    git_dir = _git_out(worktree, "rev-parse", "--git-dir")
    if not git_dir:
        return False
    base = Path(git_dir)
    if not base.is_absolute():
        base = worktree / base
    return (base / "MERGE_HEAD").exists()


def _conflict_files(worktree: Path) -> list[str]:
    files = [line.strip() for line in _git_out(worktree, "diff", "--name-only", "--diff-filter=U").splitlines() if line.strip()]
    return sorted(dict.fromkeys(files))


def _prepare_integration_worktree(
    repo: Path,
    staging: Path,
    integration_branch: str,
    base_commit: str,
    *,
    swarm_id: str,
    force_reset: bool = False,
) -> str:
    """Create (or safely reset) the staging worktree; return a backup ref if one was made.

    Re-running integration must never silently discard commits the user added to
    ``swarm/<id>``. The branch may only be reset when its tip is exactly the commit
    our last integration recorded (``refs/swarm-integration/<id>``) or is already
    contained in ``base_commit``. Otherwise the run fails closed unless
    ``force_reset`` first saves the tip under ``swarm-backup/<id>-<ts>``.
    """
    _discard_staging(repo, staging)
    staging.parent.mkdir(parents=True, exist_ok=True)
    backup_ref = ""
    if _branch_exists(repo, integration_branch):
        tip = _git_out(repo, "rev-parse", "--verify", f"refs/heads/{integration_branch}")
        recorded = _integration_marker(repo, swarm_id)
        safe_to_reset = bool(tip) and (tip == recorded or _is_ancestor(repo, tip, base_commit))
        if not safe_to_reset:
            if not force_reset:
                raise WorktreeError(
                    f"Local integration branch {integration_branch!r} already exists at {tip[:12] or '(unknown)'} "
                    "and holds commits that are not a previous Flex Swarm integration, so resetting it would "
                    f"discard them. Inspect `git log {integration_branch}` (or merge/rebase it yourself), then "
                    "re-run integration. To overwrite it deliberately, re-run with force_reset=True: the current "
                    f"tip is saved as refs/heads/swarm-backup/{swarm_id}-<timestamp> first."
                )
            backup_ref = _backup_branch_name(swarm_id)
            _git(repo, "update-ref", f"refs/heads/{backup_ref}", tip)
        # Reset the local integration branch to the chosen base before replaying merges.
        _git(repo, "branch", "-f", integration_branch, base_commit)
        _git(repo, "worktree", "add", str(staging), integration_branch)
    else:
        _git(repo, "worktree", "add", "-b", integration_branch, str(staging), base_commit)
    _set_integration_marker(repo, swarm_id, base_commit)
    _mark_staging(staging)
    return backup_ref


def _prune_merged_worktrees(
    repo: Path,
    merged: Iterable[Mapping[str, Any]],
    integration_branch: str,
    *,
    retained_out: Optional[list[dict[str, str]]] = None,
) -> list[str]:
    cleaned: list[str] = []
    for entry in merged:
        raw_path = str(entry.get("worktree_path") or "").strip()
        if not raw_path:
            continue
        wt = Path(raw_path)
        info = _worktree_info(wt)
        if info is None or info["repo_path"] != str(repo):
            continue
        status = _git(wt, "status", "--porcelain", check=False)
        if status.returncode != 0 or status.stdout.strip():
            if retained_out is not None:
                retained_out.append({"worktree_path": str(wt), "reason": "dirty"})
            continue  # never remove a dirty worktree automatically
        commit = str(entry.get("commit") or info["head"] or "").strip()
        if not commit:
            continue
        if _git(repo, "merge-base", "--is-ancestor", commit, integration_branch, check=False).returncode != 0:
            if retained_out is not None:
                retained_out.append({"worktree_path": str(wt), "reason": "unmerged"})
            continue
        if _remove_worktree(repo, wt, force=False):
            cleaned.append(str(wt))
        elif retained_out is not None:
            retained_out.append({"worktree_path": str(wt), "reason": "remove_failed"})
    if cleaned:
        _git(repo, "worktree", "prune", check=False)
    return cleaned


def _public_merged(merged: Iterable[Mapping[str, Any]]) -> list[dict[str, str]]:
    return [{"member": str(m["member"]), "branch": str(m["branch"]), "commit": str(m["commit"])} for m in merged]


def integrate_swarm_branches(
    repo_path: Any,
    swarm_id: str,
    members: Any = None,
    base_ref: str = "HEAD",
    worktrees_root: Any = None,
    *,
    force_reset: bool = False,
) -> dict[str, Any]:
    """Sequentially merge worker branches into one local ``swarm/<id>`` branch.

    The integration runs entirely inside a temporary staging worktree so the
    user's main working tree and current branch are never checked out, mutated,
    or pushed. On a conflict the merge is aborted, staging is removed, every
    worker branch/worktree stays intact, and a structured conflict report is
    returned. On success the local integration branch is kept and clean merged
    worker worktrees are pruned.

    Re-running integration is idempotent while ``swarm/<id>`` still holds only
    our recorded merges. If the branch contains commits we did not create (for
    example a hand fix the user added), the run fails closed; ``force_reset=True``
    saves the current tip as ``swarm-backup/<id>-<timestamp>`` before resetting.
    """
    repo = _repo_root(repo_path)
    sid = _validate_component(swarm_id, "swarm_id")
    root = _resolve_root(worktrees_root)
    base_commit = _resolve_commit(repo, base_ref)
    integration_branch = f"swarm/{sid}"
    staging = root / repo.name / f"swarm-{sid}-integration"
    entries = _normalize_members(sid, members)

    merged: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []

    backup_ref = _prepare_integration_worktree(
        repo,
        staging,
        integration_branch,
        base_commit,
        swarm_id=sid,
        force_reset=force_reset,
    )

    for entry in entries:
        name = str(entry["member"])
        branch = str(entry["branch"])
        if not entry["approved"]:
            skipped.append({"member": name, "branch": branch, "reason": "not_approved"})
            continue
        if branch == integration_branch:
            skipped.append({"member": name, "branch": branch, "reason": "reserved_branch"})
            continue
        if not _branch_exists(repo, branch):
            skipped.append({"member": name, "branch": branch, "reason": "missing_branch"})
            continue
        try:
            ahead = int(_git_out(repo, "rev-list", "--count", f"{base_commit}..{branch}") or "0")
        except ValueError:
            ahead = 0
        if ahead <= 0:
            skipped.append({"member": name, "branch": branch, "reason": "empty"})
            continue

        proc = _git(staging, "merge", "--no-ff", "--no-edit", branch, check=False)
        if proc.returncode != 0:
            conflict_files = _conflict_files(staging)
            output = " ".join((proc.stdout + "\n" + proc.stderr).split())
            if _merge_in_progress(staging):
                _git(staging, "merge", "--abort", check=False)
            # Whatever this run already merged stays ours: record it before cleanup so
            # an immediate retry is not mistaken for foreign/user commits.
            _set_integration_marker(repo, sid, _git_out(repo, "rev-parse", f"refs/heads/{integration_branch}"))
            _discard_staging(repo, staging)
            if conflict_files or "CONFLICT" in output.upper():
                return {
                    "ok": False,
                    "conflict": True,
                    "conflicting_member": name,
                    "conflicting_branch": branch,
                    "conflicting_files": conflict_files,
                    "merged": _public_merged(merged),
                    "skipped": skipped,
                    "integration_branch": integration_branch,
                    "backup_ref": backup_ref,
                }
            return {
                "ok": False,
                "conflict": False,
                "conflicting_member": name,
                "conflicting_branch": branch,
                "conflicting_files": [],
                "error": output[-600:] or f"git merge {branch} failed with rc={proc.returncode}",
                "merged": _public_merged(merged),
                "skipped": skipped,
                "integration_branch": integration_branch,
                "backup_ref": backup_ref,
            }

        merged.append(
            {
                "member": name,
                "branch": branch,
                # The worker's own tip (what was merged), not the merge commit, so
                # post-merge cleanup can prove the work is contained in the
                # integration branch.
                "commit": _git_out(staging, "rev-parse", branch),
                "worktree_path": str(entry.get("worktree_path") or ""),
            }
        )

    integration_commit = _git_out(repo, "rev-parse", f"refs/heads/{integration_branch}")
    # Record our integration tip so a later re-run can prove the branch is ours.
    _set_integration_marker(repo, sid, integration_commit)
    # The staging tree is clean after the merges; force only protects against
    # stale admin state, never against user data (staging is ours alone).
    if not _remove_worktree(repo, staging, force=True):
        raise WorktreeError(
            f"Integration branch {integration_branch!r} was created, but the temporary staging "
            f"worktree {staging} could not be removed; run `git worktree prune` and retry."
        )
    _git(repo, "worktree", "prune", check=False)

    retained: list[dict[str, str]] = []
    cleaned = _prune_merged_worktrees(repo, merged, integration_branch, retained_out=retained)
    public_merged = _public_merged(merged)
    return {
        "ok": True,
        "integration_branch": integration_branch,
        "integration_commit": integration_commit,
        "base_commit": base_commit,
        "merged": public_merged,
        "skipped": skipped,
        "cleaned_worktrees": cleaned,
        "retained_worktrees": retained,
        "backup_ref": backup_ref,
    }


# --------------------------------------------------------------------------- gc


def _dir_size_bytes(path: Path) -> int:
    total = 0
    stack = [path]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    total += int(info.st_size)
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(Path(entry.path))
        except OSError:
            continue
    return total


def _real(path: Any) -> str:
    return os.path.realpath(os.path.expanduser(str(path)))


def _is_candidate_name(name: str) -> bool:
    return name.startswith("swarm-") or name.startswith("wave-")


def _swarm_protection(board_store: Any) -> tuple[set[str], list[str]]:
    paths: set[str] = set()
    prefixes: list[str] = []
    if board_store is None:
        return paths, prefixes
    try:
        swarms = board_store.list_swarms()
    except Exception:
        return paths, prefixes
    for swarm in swarms:
        sid = str((swarm or {}).get("swarm_id") or "").strip()
        status = str((swarm or {}).get("status") or "").strip().lower()
        if not sid:
            continue
        try:
            members = board_store.list_members(sid)
        except Exception:
            members = []
        active_swarm = status in ACTIVE_SWARM_STATUSES
        if active_swarm:
            prefixes.append(f"swarm-{sid}-")
        for member in members:
            worktree_path = str((member or {}).get("worktree_path") or "").strip()
            member_status = str((member or {}).get("status") or "").strip().lower()
            if worktree_path and (active_swarm or member_status in ACTIVE_MEMBER_STATUSES):
                paths.add(_real(worktree_path))
    return paths, prefixes


def _wave_protection(wave_engine: Any) -> tuple[set[str], list[str]]:
    paths: set[str] = set()
    prefixes: list[str] = []
    if wave_engine is None:
        return paths, prefixes
    try:
        campaigns = wave_engine.list_campaigns()
    except Exception:
        return paths, prefixes
    for campaign in campaigns:
        cid = str((campaign or {}).get("campaign_id") or "").strip()
        status = str((campaign or {}).get("status") or "").strip().lower()
        if not cid or status in FINISHED_WAVE_STATUSES:
            continue
        prefixes.append(f"wave-{cid}-")
        try:
            state = (wave_engine.status(cid) or {}).get("state") or {}
        except Exception:
            continue
        for slot in (state.get("slots") or {}).values():
            worktree_path = str((slot or {}).get("worktree") or "").strip()
            if worktree_path:
                paths.add(_real(worktree_path))
    return paths, prefixes


def _protection_reason(
    name: str,
    path: Path,
    swarm_paths: set[str],
    swarm_prefixes: list[str],
    wave_paths: set[str],
    wave_prefixes: list[str],
) -> str:
    real = _real(path)
    if real in swarm_paths:
        return "active_swarm"
    if name.startswith("swarm-") and any(name.startswith(prefix) for prefix in swarm_prefixes):
        return "active_swarm"
    if real in wave_paths:
        return "active_wave"
    if name.startswith("wave-") and any(name.startswith(prefix) for prefix in wave_prefixes):
        return "active_wave"
    return ""


def _has_unmerged_commits(info: Mapping[str, str]) -> bool:
    """True when the worktree HEAD is not reachable from the repo's default, HEAD, or swarm integration ref."""
    repo_path = str(info.get("repo_path") or "").strip()
    head = str(info.get("head") or "").strip()
    if not repo_path or not head:
        return True
    repo = Path(repo_path)
    refs: set[str] = set()
    repo_head = _git_out(repo, "rev-parse", "HEAD")
    if repo_head:
        refs.add(repo_head)

    default = ""
    remote_head = _git_out(repo, "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD")
    if remote_head and "/" in remote_head:
        default = remote_head.split("/", 1)[1]
    for candidate in (default, "main", "master"):
        if not candidate:
            continue
        sha = _git_out(repo, "rev-parse", "--verify", f"refs/heads/{candidate}")
        if sha:
            refs.add(sha)

    # A worker branch that was merged into the local swarm integration branch is
    # preserved even before main is updated by the user.
    branch = str(info.get("branch") or "")
    parts = branch.split("/")
    integration_id = ""
    if len(parts) >= 2 and parts[0] == "swarm-member":
        integration_id = parts[1]
    elif len(parts) >= 3 and parts[0] == "swarm":
        integration_id = parts[1]
    if integration_id:
        integration = _git_out(repo, "rev-parse", "--verify", f"refs/heads/swarm/{integration_id}")
        if integration:
            refs.add(integration)

    for ref in refs:
        if ref == head:
            return False
        if _git(repo, "merge-base", "--is-ancestor", head, ref, check=False).returncode == 0:
            return False
    return True


def gc_worktrees(
    worktrees_root: Any = None,
    board_store: Any = None,
    wave_engine: Any = None,
    apply: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    """Preview (default) or remove finished ``swarm-*`` / ``wave-*`` worktrees.

    Safety order per candidate: active swarm -> active wave -> dirty -> unmerged.
    ``apply=False`` is a strict read-only dry run. ``apply=True`` removes only
    candidates that passed every check (with ``git worktree remove`` + prune);
    ``force=True`` additionally overrides dirty/unmerged protection but never
    active swarm/wave protection.
    """
    root = _resolve_root(worktrees_root)
    if board_store is None:
        try:
            from .swarm_board import get_board_store

            board_store = get_board_store()
        except Exception:
            board_store = None
    if wave_engine is None:
        try:
            from .wave_engine import get_wave_engine

            wave_engine = get_wave_engine()
        except Exception:
            wave_engine = None

    swarm_paths, swarm_prefixes = _swarm_protection(board_store)
    wave_paths, wave_prefixes = _wave_protection(wave_engine)

    candidates: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []

    if root.is_dir():
        for repo_dir in sorted(p for p in root.iterdir() if p.is_dir()):
            for wt_dir in sorted(p for p in repo_dir.iterdir() if p.is_dir() and _is_candidate_name(p.name)):
                size = _dir_size_bytes(wt_dir)
                info = _worktree_info(wt_dir)
                if info is None or not info["repo_path"]:
                    skipped.append({"path": str(wt_dir), "name": wt_dir.name, "size_bytes": size, "reason": "not_a_worktree"})
                    continue
                entry = {
                    "path": str(wt_dir),
                    "name": wt_dir.name,
                    "kind": "wave" if wt_dir.name.startswith("wave-") else "swarm",
                    "repo_path": info["repo_path"],
                    "branch": info["branch"],
                    "size_bytes": size,
                }
                reason = _protection_reason(
                    wt_dir.name, wt_dir, swarm_paths, swarm_prefixes, wave_paths, wave_prefixes
                )
                if reason:
                    skipped.append({**entry, "reason": reason})
                    continue
                status = _git(wt_dir, "status", "--porcelain", check=False)
                dirty = status.returncode != 0 or bool(status.stdout.strip())
                if dirty and not force:
                    skipped.append({**entry, "reason": "dirty"})
                    continue
                if _has_unmerged_commits(info) and not force:
                    skipped.append({**entry, "reason": "unmerged"})
                    continue
                candidates.append(entry)

    reclaimable = sum(int(entry["size_bytes"]) for entry in candidates)

    if not apply:
        return {
            "dry_run": True,
            "worktrees_root": str(root),
            "candidates": candidates,
            "skipped": skipped,
            "reclaimable_bytes": reclaimable,
            "reclaimed_bytes": 0,
        }

    removed: list[dict[str, Any]] = []
    touched_repos: set[str] = set()
    for entry in candidates:
        repo = Path(str(entry["repo_path"]))
        ok = _remove_worktree(repo, Path(str(entry["path"])), force=bool(force))
        if ok:
            removed.append(entry)
            touched_repos.add(str(repo))
        else:
            skipped.append({**entry, "reason": "remove_failed"})
    for repo_path in sorted(touched_repos):
        _git(Path(repo_path), "worktree", "prune", check=False)

    return {
        "dry_run": False,
        "worktrees_root": str(root),
        "removed": removed,
        "skipped": skipped,
        "reclaimable_bytes": reclaimable,
        "reclaimed_bytes": sum(int(entry["size_bytes"]) for entry in removed),
    }

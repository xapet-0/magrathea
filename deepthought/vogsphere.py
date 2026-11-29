#!/usr/bin/env python3
"""
Local Vogsphere bare Git repository manager for authentic 42 / 1337 ExamShell & Moulinette workflow.
Ensures grading evaluates commits pushed to the bare Vogsphere repository (`vogsphere.git` or
`vogsphere/<section>/<exercise>.git`) and provides authentic Vogsphere pre-receive hooks.
"""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from typing import Any

# Official Vogsphere per-repository disk quota (100 MiB) per vogsphere-doc.en.pdf.
VOGSPHERE_MAX_REPO_BYTES = 100 * 1024 * 1024
_VOGSPHERE_MAX_REPO_KB = VOGSPHERE_MAX_REPO_BYTES // 1024


def _resolve_paths(path_arg: Path) -> tuple[Path, Path]:
    path_arg = Path(path_arg).resolve()
    if (
        path_arg.name in ("vogsphere.git", ".vogsphere.git")
        or path_arg.suffix == ".git"
    ):
        return path_arg.parent, path_arg
    if (path_arg / ".vogsphere.git").exists():
        return path_arg, path_arg / ".vogsphere.git"
    return path_arg, path_arg / "vogsphere.git"


# Enforce the 100 MB repository disk quota on every receive before printing the
# transaction banner so oversized pushes fail fast with an authentic server message.
_VOGSPHERE_HOOK_SH = """\
#!/bin/sh
set -eu

QUOTA_KB="${VOGSPHERE_QUOTA_KB:-102400}"
REPO_KB="$(du -sk . 2>/dev/null | awk 'NR==1 {print $1}')"
case "${REPO_KB:-0}" in
    ''|*[!0-9]*) REPO_KB=0 ;;
    *) ;;
esac
OBJ_DIR="${GIT_OBJECT_DIRECTORY:-}"
if [ -n "$OBJ_DIR" ] && [ -d "$OBJ_DIR" ]; then
    OBJ_KB="$(du -sk "$OBJ_DIR" 2>/dev/null | awk 'NR==1 {print $1}')"
    case "${OBJ_KB:-0}" in
        ''|*[!0-9]*) OBJ_KB=0 ;;
        *) ;;
    esac
    case "$OBJ_DIR" in
        /*)
            REPO_ABS="$(pwd -P)"
            case "$OBJ_DIR" in
                "$REPO_ABS"/*) ;;
                *) REPO_KB=$((REPO_KB + OBJ_KB)) ;;
            esac
            ;;
        *) ;;
    esac
fi

if [ "$REPO_KB" -gt "$QUOTA_KB" ]; then
    printf 'vogsphere: (ERROR) Repository quota exceeded (%s KB > %s KB).\\n' \\
        "$REPO_KB" "$QUOTA_KB" >&2
    exit 1
fi

UUID="$(cat /proc/sys/kernel/random/uuid 2>/dev/null || true)"
if [ -z "$UUID" ] && command -v uuidgen >/dev/null 2>&1; then
    UUID="$(uuidgen 2>/dev/null || true)"
fi
if [ -z "$UUID" ]; then
    UUID="$(od -x /dev/urandom | awk 'NR==1 {print $2$3"-"$4"-"$5; exit}')"
fi
NOW="$(date '+%Y-%m-%d %H:%M:%S')"
printf 'vogsphere: (INFO) Transaction ID : %s\\n' "$UUID"
printf 'vogsphere: (INFO) Please mention this ID in any ticket you create '
printf 'concerning this transaction\\n'
printf 'vogsphere: (INFO) This transaction has been started at %s, ' "$NOW"
printf 'server time.\\n'
printf 'vogsphere: (INFO) Rights will be determined using this time, '
printf 'so do NOT cut the connection.\\n'
printf 'vogsphere: (INFO) You have read and write rights on this repository\\n'
"""


def _install_vogsphere_hook(bare_repo: Path) -> None:
    """Install the authentic Vogsphere pre-receive hook into bare_repo/hooks/."""
    hooks_dir = bare_repo / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    pre_receive = hooks_dir / "pre-receive"
    pre_receive.write_text(_VOGSPHERE_HOOK_SH, encoding="utf-8")
    pre_receive.chmod(0o755)


def _is_temp_or_protected_host_home(target_path: Path, home_dir: Path) -> bool:
    """Return True if symlink creation in home_dir should be skipped to protect host $HOME or temporary workspaces."""
    if os.environ.get("DT_SKIP_HOME_SYMLINKS") == "1":
        return True
    try:
        target_res = target_path.resolve()
        home_res = home_dir.resolve()
    except OSError:
        return True
    if target_res == home_res or home_res in target_res.parents:
        try:
            rel_parts = target_res.relative_to(home_res).parts
        except ValueError:
            rel_parts = target_res.parts
        return "build" in rel_parts
    temp_roots = [Path(p) for p in ("/tmp", "/var/tmp", "/private/tmp")]
    try:
        temp_roots.append(Path(tempfile.gettempdir()).resolve())
    except OSError:
        pass
    for root in temp_roots:
        try:
            root_res = root.resolve()
        except OSError:
            continue
        if target_res == root_res or root_res in target_res.parents:
            return True
    return "build" in target_res.parts


def _ensure_rendu_symlink(rendu_dir: Path) -> None:
    """Create ~/rendu -> rendu_dir symlink only for non-temporary workspaces and isolated/production homes."""
    home_dir = Path.home()
    if _is_temp_or_protected_host_home(rendu_dir, home_dir):
        return
    home_rendu = home_dir / "rendu"
    try:
        if home_rendu.is_symlink():
            if home_rendu.resolve() != rendu_dir.resolve():
                home_rendu.unlink()
                home_rendu.symlink_to(rendu_dir)
        elif not home_rendu.exists():
            home_rendu.symlink_to(rendu_dir)
    except OSError:
        pass


def init_vogsphere(path_arg: Path, clean: bool = False) -> dict[str, str]:
    """Initialize a bare Vogsphere repository and clone it into rendu/."""
    workspace_root, bare_repo = _resolve_paths(path_arg)
    rendu_dir = workspace_root / "rendu"

    if clean:
        if bare_repo.exists():
            shutil.rmtree(bare_repo)
        if rendu_dir.exists():
            shutil.rmtree(rendu_dir)
    elif (
        bare_repo.exists()
        and (bare_repo / "HEAD").exists()
        and (rendu_dir / ".git").exists()
    ):
        subprocess.run(
            ["git", "config", "user.name", "Exam 42"], cwd=str(rendu_dir), check=False
        )
        subprocess.run(
            ["git", "config", "user.email", "exam-no-reply@42.fr"],
            cwd=str(rendu_dir),
            check=False,
        )
        subprocess.run(
            ["git", "config", "push.default", "current"],
            cwd=str(rendu_dir),
            check=False,
        )
        subprocess.run(
            ["git", "config", "push.autoSetupRemote", "true"],
            cwd=str(rendu_dir),
            check=False,
        )
        _install_vogsphere_hook(bare_repo)
        _ensure_rendu_symlink(rendu_dir)
        return {"bare_repo": str(bare_repo), "rendu_dir": str(rendu_dir)}

    bare_repo.parent.mkdir(parents=True, exist_ok=True)
    if not (bare_repo.exists() and (bare_repo / "HEAD").exists()):
        subprocess.run(
            ["git", "init", "--bare", str(bare_repo)],
            check=True,
            capture_output=True,
        )
    if not (rendu_dir.exists() and (rendu_dir / ".git").exists()):
        if rendu_dir.exists():
            shutil.rmtree(rendu_dir)
        subprocess.run(
            ["git", "clone", str(bare_repo), str(rendu_dir)],
            check=True,
            capture_output=True,
        )
    subprocess.run(
        ["git", "config", "user.name", "Exam 42"], cwd=str(rendu_dir), check=True
    )
    subprocess.run(
        ["git", "config", "user.email", "exam-no-reply@42.fr"],
        cwd=str(rendu_dir),
        check=True,
    )
    subprocess.run(
        ["git", "config", "push.default", "current"], cwd=str(rendu_dir), check=False
    )
    subprocess.run(
        ["git", "config", "push.autoSetupRemote", "true"],
        cwd=str(rendu_dir),
        check=False,
    )

    _install_vogsphere_hook(bare_repo)
    _ensure_rendu_symlink(rendu_dir)
    return {"bare_repo": str(bare_repo), "rendu_dir": str(rendu_dir)}


def ensure_home_workspace_symlinks(kit_root: Path) -> None:
    """Create ~/piscine -> kit_root/workspace/piscine and ~/exams -> kit_root/workspace/exams
    symlinks in $HOME so students on WSL (/mnt/c/...) always have short, clean ~/piscine/<mod>/<ex>
    paths that never wrap across terminal lines, while also pre-creating exercise directories
    with subject.en.txt inside each folder for direct command-line reading (`cd` + `cat subject.en.txt`).
    """
    ws_piscine = (kit_root / "workspace" / "piscine").resolve()
    ws_exams = (kit_root / "workspace" / "exams").resolve()
    ws_piscine.mkdir(parents=True, exist_ok=True)
    ws_exams.mkdir(parents=True, exist_ok=True)
    home_dir = Path.home()
    if _is_temp_or_protected_host_home(kit_root, home_dir):
        return
    for link_name, target_dir in (("piscine", ws_piscine), ("exams", ws_exams)):
        home_link = home_dir / link_name
        try:
            if home_link.is_symlink():
                if home_link.resolve() != target_dir:
                    home_link.unlink()
                    home_link.symlink_to(target_dir)
            elif not home_link.exists():
                home_link.symlink_to(target_dir)
        except OSError:
            pass


def init_exercise_vogsphere_repo(
    kit_root: Path,
    rel_subj: str,
    work_dir: Path,
    login: str = "student",
) -> dict[str, str]:
    """Initialize a per-exercise bare Vogsphere Git repository at `vogsphere/<rel_subj>.git`
    and connect `work_dir` (`workspace/<rel_subj>`) as a Git working tree with `origin` pointing
    to the bare Vogsphere repository. Ensures `work_dir` always exists on disk so `cd` never fails.
    """
    clean_rel = rel_subj.strip("/")
    bare_repo = (kit_root / "vogsphere" / f"{clean_rel}.git").resolve()
    work_dir = work_dir.resolve()
    bare_repo.parent.mkdir(parents=True, exist_ok=True)
    work_dir.mkdir(parents=True, exist_ok=True)

    if not (bare_repo / "HEAD").exists():
        subprocess.run(
            ["git", "init", "--bare", str(bare_repo)],
            check=False,
            capture_output=True,
        )
    _install_vogsphere_hook(bare_repo)

    if not (work_dir / ".git").exists():
        subprocess.run(
            ["git", "init"],
            cwd=str(work_dir),
            check=False,
            capture_output=True,
        )
    # Configure remote origin -> bare_repo
    rem_res = subprocess.run(
        ["git", "remote", "get-url", "origin"],
        cwd=str(work_dir),
        capture_output=True,
        text=True,
    )
    if rem_res.returncode != 0:
        subprocess.run(
            ["git", "remote", "add", "origin", str(bare_repo)],
            cwd=str(work_dir),
            check=False,
            capture_output=True,
        )
    elif rem_res.stdout.strip() != str(bare_repo):
        subprocess.run(
            ["git", "remote", "set-url", "origin", str(bare_repo)],
            cwd=str(work_dir),
            check=False,
            capture_output=True,
        )
    subprocess.run(
        ["git", "config", "user.name", login], cwd=str(work_dir), check=False
    )
    subprocess.run(
        ["git", "config", "user.email", f"{login}@student.1337.ma"],
        cwd=str(work_dir),
        check=False,
    )
    subprocess.run(
        ["git", "config", "push.default", "current"], cwd=str(work_dir), check=False
    )
    subprocess.run(
        ["git", "config", "push.autoSetupRemote", "true"],
        cwd=str(work_dir),
        check=False,
    )
    return {"bare_repo": str(bare_repo), "work_dir": str(work_dir)}


_ACTIVE_VOGSPHERE_PULL_DIRS: list[Path] = []


def cleanup_vogsphere_temp() -> int:
    """Remove temporary vogsphere_pull_* checkout directories created in this session."""
    removed = 0
    while _ACTIVE_VOGSPHERE_PULL_DIRS:
        p = _ACTIVE_VOGSPHERE_PULL_DIRS.pop()
        if p.exists():
            shutil.rmtree(p, ignore_errors=True)
            removed += 1
    return removed


def check_vogsphere_quota(
    path_arg: Path, max_bytes: int | None = None
) -> tuple[bool, int]:
    """Check whether bare Vogsphere repository disk usage is within the 100 MB quota."""
    effective_max = VOGSPHERE_MAX_REPO_BYTES if max_bytes is None else max_bytes
    _, bare_repo = _resolve_paths(path_arg)
    if not bare_repo.exists():
        return True, 0
    total_bytes = 0
    # Traverse the bare repository in a single linear pass without following symlinks
    # so disk usage accounts for packed/loose objects without risking symlink loops.
    for root, _, filenames in os.walk(bare_repo, followlinks=False):
        for fname in filenames:
            fpath = Path(root) / fname
            try:
                if not fpath.is_symlink():
                    total_bytes += fpath.stat().st_size
            except OSError:
                continue
    return total_bytes <= effective_max, total_bytes


def vogsphere_status_summary(
    path_arg: Path, work_dir: Path | None = None
) -> dict[str, Any]:
    """Inspect pushed refs, local unpushed changes, and Vogsphere 100 MB quota status."""
    workspace_root, bare_repo = _resolve_paths(path_arg)
    local_tree = Path(work_dir).resolve() if work_dir else (workspace_root / "rendu")
    quota_ok, repo_bytes = check_vogsphere_quota(bare_repo)
    summary: dict[str, Any] = {
        "bare_repo": str(bare_repo),
        "work_dir": str(local_tree),
        "has_commits": False,
        "branch": "",
        "head_short": "",
        "dirty_files": [],
        "unpushed_commits": 0,
        "quota_ok": quota_ok,
        "repo_bytes": repo_bytes,
        "max_bytes": VOGSPHERE_MAX_REPO_BYTES,
    }
    if bare_repo.exists():
        refs_res = subprocess.run(
            [
                "git",
                "--git-dir",
                str(bare_repo),
                "for-each-ref",
                "--sort=-committerdate",
                "--format=%(refname:short) %(objectname:short)",
                "refs/heads/",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        ref_lines = [ln.strip() for ln in refs_res.stdout.splitlines() if ln.strip()]
        if ref_lines:
            summary["has_commits"] = True
            parts = ref_lines[0].split(None, 1)
            summary["branch"] = parts[0]
            summary["head_short"] = parts[1] if len(parts) > 1 else ""

    if (local_tree / ".git").exists():
        st_res = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(local_tree),
            capture_output=True,
            text=True,
            check=False,
        )
        summary["dirty_files"] = [
            ln.strip() for ln in st_res.stdout.splitlines() if ln.strip()
        ]
        # Compare local HEAD against remote tracking refs to catch forgotten `git push`
        # before the student triggers a penalized `grademe` attempt.
        ahead_res = subprocess.run(
            ["git", "rev-list", "--count", "HEAD", "--not", "--remotes"],
            cwd=str(local_tree),
            capture_output=True,
            text=True,
            check=False,
        )
        if ahead_res.returncode == 0 and ahead_res.stdout.strip().isdigit():
            summary["unpushed_commits"] = int(ahead_res.stdout.strip())
    return summary


def has_commits(bare_repo: Path) -> bool:
    """Return True if the Vogsphere bare repository contains at least one commit."""
    _, bare_repo = _resolve_paths(bare_repo)
    if not bare_repo.exists():
        return False
    res = subprocess.run(
        ["git", "--git-dir", str(bare_repo), "rev-parse", "--verify", "HEAD"],
        capture_output=True,
        text=True,
    )
    if res.returncode == 0:
        return True
    res_all = subprocess.run(
        ["git", "--git-dir", str(bare_repo), "rev-list", "-n", "1", "--all"],
        capture_output=True,
        text=True,
    )
    if res_all.returncode == 0 and bool(res_all.stdout.strip()):
        return True
    res_refs = subprocess.run(
        ["git", "--git-dir", str(bare_repo), "for-each-ref", "refs/heads/"],
        capture_output=True,
        text=True,
    )
    return bool(res_refs.stdout.strip())


def collect_pushed_files(path_arg: Path, slug: str | None = None) -> tuple[bool, Path]:
    """
    Clone ONLY from the bare Vogsphere repository into a clean staging directory.
    Never reads uncommitted or unpushed files from local working trees.
    Supports custom branch names, enforces the 100 MB quota, rejects symlinks (SIM-F04),
    and tracks temp dirs for cleanup.
    Returns (has_push: bool, checkout_dir: Path).
    """
    _, bare_repo = _resolve_paths(path_arg)
    if not has_commits(bare_repo):
        return False, bare_repo.parent / "__empty_vogsphere__"
    quota_ok, _ = check_vogsphere_quota(bare_repo)
    if not quota_ok:
        return False, bare_repo.parent / "__quota_exceeded_vogsphere__"
    cleanup_vogsphere_temp()
    tmp_checkout = Path(tempfile.mkdtemp(prefix="vogsphere_pull_"))
    _ACTIVE_VOGSPHERE_PULL_DIRS.append(tmp_checkout)

    res = subprocess.run(
        [
            "git",
            "-c",
            "core.symlinks=false",
            "clone",
            "--no-local",
            str(bare_repo),
            str(tmp_checkout / "repo"),
        ],
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        shutil.rmtree(tmp_checkout, ignore_errors=True)
        return False, bare_repo.parent / "__empty_vogsphere__"

    repo_root = (tmp_checkout / "repo").resolve()
    if not any(f for f in repo_root.iterdir() if f.name != ".git"):
        refs_res = subprocess.run(
            [
                "git",
                "--git-dir",
                str(bare_repo),
                "for-each-ref",
                "--sort=-committerdate",
                "--format=%(refname:short)",
                "refs/heads/",
            ],
            capture_output=True,
            text=True,
        )
        candidate_branches = [
            b.strip() for b in refs_res.stdout.splitlines() if b.strip()
        ]
        for br in (*candidate_branches, "main", "master"):
            subprocess.run(
                ["git", "checkout", "-q", br],
                cwd=str(repo_root),
                capture_output=True,
                check=False,
            )
            if any(f for f in repo_root.iterdir() if f.name != ".git"):
                break

    # Security gate (SIM-F04): purge both git-index symlinks (mode 120000 under core.symlinks=false) and OS symlinks
    ls_res = subprocess.run(
        ["git", "ls-files", "-s"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=False,
    )
    for line in ls_res.stdout.splitlines():
        parts = line.split(None, 3)
        if len(parts) == 4 and parts[0] == "120000":
            (repo_root / parts[3]).unlink(missing_ok=True)

    for p in list(repo_root.rglob("*")):
        if ".git" in p.parts:
            continue
        if p.is_symlink():
            p.unlink(missing_ok=True)

    if slug is None:
        files = [
            p
            for p in repo_root.rglob("*")
            if p.is_file() and not p.is_symlink() and ".git" not in p.parts
        ]
        if not files:
            shutil.rmtree(tmp_checkout, ignore_errors=True)
            return False, bare_repo.parent / "__empty_vogsphere__"
        return True, repo_root

    try:
        resolved_target = (repo_root / slug).resolve()
        if not resolved_target.is_relative_to(repo_root):
            shutil.rmtree(tmp_checkout, ignore_errors=True)
            return False, bare_repo.parent / "__empty_vogsphere__"
    except (ValueError, RuntimeError):
        shutil.rmtree(tmp_checkout, ignore_errors=True)
        return False, bare_repo.parent / "__empty_vogsphere__"

    target = repo_root / slug
    if not target.exists():
        shutil.rmtree(tmp_checkout, ignore_errors=True)
        return False, bare_repo.parent / "__empty_vogsphere__"

    files = [
        p
        for p in target.rglob("*")
        if p.is_file() and not p.is_symlink() and ".git" not in p.parts
    ]
    if not files:
        shutil.rmtree(tmp_checkout, ignore_errors=True)
        return False, bare_repo.parent / "__empty_vogsphere__"
    return True, target


def get_git_history_log(path_arg: Path) -> str:
    """Return authentic `git log` history from the bare vogsphere repository across all branches."""
    _, bare_repo = _resolve_paths(path_arg)
    if not has_commits(bare_repo):
        return "No commits pushed to Vogsphere."
    res = subprocess.run(
        [
            "git",
            "--git-dir",
            str(bare_repo),
            "log",
            "--all",
            "-n",
            "5",
            "--stat",
            "--format=commit %H%nAuthor: %an <%ae>%nDate:   %ad%n%n    %s",
        ],
        capture_output=True,
        text=True,
    )
    return res.stdout.strip()


def register_ssh_key(
    path_arg: Path, pubkey_text: str, login: str = "kaouzal"
) -> dict[str, str]:
    """Validate and register an SSH public key in the Vogsphere repository."""
    import base64
    import hashlib
    import uuid

    _, bare_repo = _resolve_paths(path_arg)
    bare_repo.mkdir(parents=True, exist_ok=True)
    clean_key = pubkey_text.strip()
    if not clean_key.startswith(("ssh-rsa ", "ssh-ed25519 ", "ecdsa-sha2-")):
        raise ValueError(
            "Invalid SSH public key format (expected ssh-rsa or ssh-ed25519)"
        )

    parts = clean_key.split()
    key_type = parts[0]
    raw_b64 = parts[1] if len(parts) > 1 else ""
    comment = parts[2] if len(parts) > 2 else f"{login}@c2r6p4.1337.ma"
    digest = hashlib.sha256(raw_b64.encode("utf-8")).digest()
    fp_sha256 = "SHA256:" + base64.b64encode(digest).decode("ascii").rstrip("=")

    auth_file = bare_repo / "authorized_keys"
    existing = (
        auth_file.read_text(encoding="utf-8").splitlines() if auth_file.exists() else []
    )
    if clean_key not in existing:
        existing.append(clean_key)
        auth_file.write_text("\n".join(existing) + "\n", encoding="utf-8")

    tx_id = str(uuid.uuid4())
    return {
        "login": login,
        "key_type": key_type,
        "fingerprint": fp_sha256,
        "comment": comment,
        "authorized_keys_path": str(auth_file),
        "vogsphere_uri": f"vogsphere@vogsphere.1337.ma:intra-uuid-0895be2e-{login}",
        "transaction_id": tx_id,
    }


def get_registered_ssh_keys(path_arg: Path) -> list[str]:
    """Return registered SSH public keys from Vogsphere authorized_keys."""
    _, bare_repo = _resolve_paths(path_arg)
    auth_file = bare_repo / "authorized_keys"
    if not auth_file.exists():
        return []
    return [
        line.strip()
        for line in auth_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


init_vogsphere_repo = init_vogsphere

"""
deepthought.grader
Unified 42/1337 Deepthought & Moulinette Grading Engine (v2.1.0 Verified).
Handles:
- ExamPoolRevanced `profile.yml` + `generator.py` dynamic differential testing
- C Function exercises (`c_function`) with `nm -u` symbol whitelist, `norminette`, `-ftrapv` overflow checks, and `--strict` C sandbox
- C Program exercises (`c_program`) with `diff -U 3`, exit-code enforcement, and process-group isolation
- C Header exercises (`c_header` in C 08) with double-inclusion guard & prototype/macro verification (`ft.h`, `ft_abs.h`, `ft_point.h`, `ft_boolean.h`)
- C++ exercises (`cpp` in Exam Rank 05: `cpp_module00`, `cpp_module01`, `cpp_module02`)
- Makefile & static library exercises (`makefile`, `shell_lib` in C 09/C 10/C 11)
- Shell exercises (`shell` in Shell 00-13 & Shell Exam) via `shell_evaluator.py` and `sh_norminette.py`
- Python exercises (`python` in Rank 03 & Rank 04)
- Strict Zero-Empty-Test Gate (`DEF-013` / `GRD-003`): refuses to pass any exercise if 0 tests or empty oracles were executed.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
import contextlib
import copy
from dataclasses import dataclass, field
import difflib
import errno
import fnmatch
import functools
import hashlib
import importlib.util
import json
import os
import pathlib
from pathlib import Path
import platform
import re
import selectors
import shlex
import shutil
import signal
import stat as stat_mod
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any

import yaml

from .compiler_and_symbols import (
    _ASM_KEYWORD_RE,
    _FORBIDDEN_ATTR_RE,
    FLAGS_COMPILE_SAFE,
    FLAGS_DEFAULT,
    MAX_SOURCE_FILE_BYTES,
    check_forbidden_c_includes,
    extract_user_preprocessed_code,
    has_main_definition,
    strip_c_comments_and_strings,
    verify_binary_symbols,
    verify_symbol_whitelist,
)
from .makefile_and_repo import audit_makefile
from .shell_evaluator import evaluate_shell_exercise, is_junk_dotfile

_EXEC_TEMP_ROOT_CACHE: dict[str, Path] = {}


def get_executable_temp_root(kit_root: Path | None = None) -> Path:
    """Return a verified directory where compiled binaries can be executed via execve(2).

    Probes candidate directories by creating a mode-0700 temporary directory and executing
    a minimal #!/bin/sh probe script via subprocess.run (exercising kernel execve(2) rather
    than relying on os.access(X_OK), which can return True on noexec mounts on some kernels).
    Prevents symlink attacks by rejecting symlinked candidate roots and enforcing 0700 permissions.
    """
    base_kit = (kit_root or Path(__file__).resolve().parent.parent).resolve()
    cache_key = f"{os.environ.get('TMPDIR', '')}:{base_kit}"
    cached = _EXEC_TEMP_ROOT_CACHE.get(cache_key)
    if cached is not None and cached.is_dir() and not cached.is_symlink():
        return cached

    candidates: list[Path] = []
    env_exec = os.environ.get("MAGRATHEA_EXEC_TMPDIR")
    if env_exec:
        candidates.append(Path(env_exec))
    candidates.append(Path(tempfile.gettempdir()))
    candidates.append(Path("/var/tmp"))
    candidates.append(base_kit / "workspace" / ".tmp_exec")
    candidates.append(Path.home() / ".cache" / "magrathea_exec_tmp")

    for cand in candidates:
        try:
            if cand.exists() and cand.is_symlink():
                continue
            cand.mkdir(parents=True, exist_ok=True)
            cand_resolved = cand.resolve()
            with tempfile.TemporaryDirectory(
                prefix=".dt_exec_probe_", dir=str(cand_resolved)
            ) as probe_td:
                probe_dir = Path(probe_td)
                os.chmod(probe_dir, 0o700)
                probe_bin = probe_dir / "probe.sh"
                probe_bin.write_bytes(b"#!/bin/sh\nexit 0\n")
                os.chmod(probe_bin, 0o700)
                res = subprocess.run(
                    [str(probe_bin)],
                    cwd=str(probe_dir),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=1.5,
                )
                if res.returncode == 0:
                    _EXEC_TEMP_ROOT_CACHE[cache_key] = cand_resolved
                    return cand_resolved
        except (OSError, subprocess.SubprocessError):
            continue

    fallback = (base_kit / "workspace" / ".tmp_exec").resolve()
    fallback.mkdir(parents=True, exist_ok=True)
    _EXEC_TEMP_ROOT_CACHE[cache_key] = fallback
    return fallback


MAX_YAML_FILE_BYTES = 512 * 1024
MAX_YAML_NESTING_DEPTH = 32
_YAML_CONTENT_CACHE: dict[tuple[str, str], dict[str, Any]] = {}


def _check_yaml_nesting_depth(obj: Any, depth: int = 0) -> bool:
    if depth > MAX_YAML_NESTING_DEPTH:
        return False
    if isinstance(obj, dict):
        return all(_check_yaml_nesting_depth(v, depth + 1) for v in obj.values())
    if isinstance(obj, list):
        return all(_check_yaml_nesting_depth(v, depth + 1) for v in obj)
    return True


def _safe_load_yaml(path: Path) -> dict[str, Any]:
    """Load YAML safely with file-size, alias-expansion, and nesting-depth guards plus SHA-256 content-validated caching (FIX-SP-005, OPT-SP-002)."""
    try:
        st = path.stat()
    except OSError:
        return {}
    if st.st_size > MAX_YAML_FILE_BYTES:
        return {
            "__yaml_error__": f"YAML file exceeds maximum permitted size ({st.st_size} > {MAX_YAML_FILE_BYTES} bytes)"
        }
    try:
        raw_bytes = path.read_bytes()
    except OSError:
        return {}
    content_sha = hashlib.sha256(raw_bytes).hexdigest()
    cache_key = (str(path.resolve()), content_sha)
    cached = _YAML_CONTENT_CACHE.get(cache_key)
    if cached is not None:
        return copy.deepcopy(cached)
    try:
        raw_txt = raw_bytes.decode("utf-8", errors="replace")
        if (
            re.search(r"(?:\s|^)&[A-Za-z0-9_\-]+", raw_txt)
            and len(re.findall(r"(?:\s|^)\*[A-Za-z0-9_\-]+", raw_txt)) > 64
        ):
            return {
                "__yaml_error__": "YAML alias expansion limit exceeded (>64 alias references)"
            }
        data = yaml.safe_load(raw_txt)
        if not _check_yaml_nesting_depth(data):
            return {
                "__yaml_error__": f"YAML nesting depth exceeds maximum permitted depth ({MAX_YAML_NESTING_DEPTH})"
            }
        res = data if isinstance(data, dict) else {}
        if len(_YAML_CONTENT_CACHE) > 2048:
            _YAML_CONTENT_CACHE.clear()
        _YAML_CONTENT_CACHE[cache_key] = res
        return copy.deepcopy(res)
    except yaml.YAMLError as exc:
        return {"__yaml_error__": str(exc)}


def _kill_isolated_tree(pid: int, *, use_subreaper: bool = False) -> None:
    """Terminate an isolated process subtree cleanly, sweeping detached Linux descendants first."""
    if use_subreaper:
        # Ask dt_subreaper via SIGUSR1 to kill and reap setsid() grandchildren before closing pipes.
        try:
            os.kill(pid, signal.SIGUSR1)
        except (ProcessLookupError, PermissionError):
            pass
        for _ in range(6):
            try:
                wpid, _ = os.waitpid(pid, os.WNOHANG)
                if wpid == pid:
                    break
            except ChildProcessError:
                break
            time.sleep(0.005)
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def _communicate_bounded(
    proc: subprocess.Popen[str],
    input_data: str | None = None,
    timeout: float = 2.0,
    max_bytes: int = 270336,
    *,
    use_subreaper: bool = False,
) -> tuple[str, str]:
    """Read process output with bounded memory buffer and hard timeout to prevent pipe flood OOM."""
    sel = selectors.DefaultSelector()
    if proc.stdout:
        os.set_blocking(proc.stdout.fileno(), False)
        sel.register(proc.stdout, selectors.EVENT_READ, data="stdout")
    if proc.stderr:
        os.set_blocking(proc.stderr.fileno(), False)
        sel.register(proc.stderr, selectors.EVENT_READ, data="stderr")

    in_bytes = input_data.encode("utf-8") if input_data else b""
    in_offset = 0
    if proc.stdin and in_bytes:
        os.set_blocking(proc.stdin.fileno(), False)
        sel.register(proc.stdin, selectors.EVENT_WRITE, data="stdin")
    elif proc.stdin:
        proc.stdin.close()

    stdout_chunks: list[bytes] = []
    stderr_chunks: list[bytes] = []
    tot_bytes = 0
    deadline = time.time() + timeout

    while sel.get_map():
        rem = deadline - time.time()
        if rem <= 0:
            _kill_isolated_tree(proc.pid, use_subreaper=use_subreaper)
            sel.close()
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream:
                    try:
                        stream.close()
                    except Exception:
                        pass
            try:
                proc.wait(timeout=1.0)
            except Exception:
                pass
            raise subprocess.TimeoutExpired(proc.args, timeout)

        events = sel.select(timeout=min(rem, 0.05))
        for key, mask in events:
            if key.data == "stdin" and (mask & selectors.EVENT_WRITE):
                try:
                    written = os.write(key.fd, in_bytes[in_offset : in_offset + 4096])
                    in_offset += written
                    if in_offset >= len(in_bytes):
                        sel.unregister(key.fileobj)
                        proc.stdin.close()
                except (BrokenPipeError, OSError):
                    sel.unregister(key.fileobj)
                    proc.stdin.close()
            elif key.data in ("stdout", "stderr") and (mask & selectors.EVENT_READ):
                try:
                    chunk = os.read(key.fd, 8192)
                except OSError:
                    chunk = b""
                if not chunk:
                    sel.unregister(key.fileobj)
                else:
                    tot_bytes += len(chunk)
                    if key.data == "stdout":
                        stdout_chunks.append(chunk)
                    else:
                        stderr_chunks.append(chunk)
                    if tot_bytes > max_bytes:
                        _kill_isolated_tree(proc.pid, use_subreaper=use_subreaper)
                        for k in list(sel.get_map().values()):
                            sel.unregister(k.fileobj)
                        break

    sel.close()
    if proc.stdout:
        proc.stdout.close()
    if proc.stderr:
        proc.stderr.close()
    # EOF on both pipes does not mean the process is gone: it may have closed stdout/stderr and
    # kept running (close(1); close(2); for(;;);). Keep honouring the deadline instead of blocking.
    try:
        proc.wait(timeout=max(0.0, deadline - time.time()))
    except subprocess.TimeoutExpired:
        _kill_isolated_tree(proc.pid, use_subreaper=use_subreaper)
        if proc.stdin:
            try:
                proc.stdin.close()
            except Exception:
                pass
        try:
            proc.wait(timeout=1.0)
        except Exception:
            pass
        raise subprocess.TimeoutExpired(proc.args, timeout)
    out = b"".join(stdout_chunks).decode("utf-8", errors="replace")
    err = b"".join(stderr_chunks).decode("utf-8", errors="replace")
    return out, err


def probe_unshare_isolation() -> tuple[bool, str]:
    """Probe whether unprivileged Linux user/mount/PID namespace isolation succeeds."""
    if not sys.platform.startswith("linux"):
        return (
            False,
            f"Host OS ({sys.platform}) uses rlimit + process-group sandbox (no Linux namespaces)",
        )
    probe_src = (
        "import ctypes, os, sys\n"
        "libc = ctypes.CDLL('libc.so.6', use_errno=True)\n"
        "uid, gid = os.getuid(), os.getgid()\n"
        "has_pid = False\n"
        "if libc.unshare(0x10000000 | 0x00020000 | 0x08000000 | 0x20000000) == 0:\n"
        "    has_pid = True\n"
        "elif libc.unshare(0x10000000 | 0x00020000 | 0x08000000) != 0:\n"
        "    sys.exit(10 + ctypes.get_errno())\n"
        "try:\n"
        "    with open('/proc/self/setgroups', 'wb') as fh:\n"
        "        fh.write(b'deny\\n')\n"
        "except OSError:\n"
        "    pass\n"
        "with open('/proc/self/uid_map', 'wb') as fh:\n"
        "    fh.write(f'{uid} {uid} 1\\n'.encode('ascii'))\n"
        "with open('/proc/self/gid_map', 'wb') as fh:\n"
        "    fh.write(f'{gid} {gid} 1\\n'.encode('ascii'))\n"
        "if libc.mount(None, b'/', None, (1 << 14) | (1 << 18), None) != 0:\n"
        "    sys.exit(2)\n"
        "sys.stdout.write('PIDNS' if has_pid else 'USERNS')\n"
    )
    try:
        res = subprocess.run(
            [sys.executable, "-S", "-c", probe_src],
            capture_output=True,
            text=True,
            timeout=3,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"Linux namespace isolation probe failed: {exc}"
    if res.returncode == 0:
        if "PIDNS" in (res.stdout or ""):
            return (
                True,
                "Linux namespace sandbox: CLONE_NEWUSER|NEWNS|NEWPID + subreaper",
            )
        return (
            True,
            "Linux namespace sandbox: CLONE_NEWUSER|NEWNS (tmpfs active)",
        )
    err_msg = (
        os.strerror(res.returncode - 10) if res.returncode > 10 else "kernel/AppArmor"
    )
    return (
        False,
        f"Userns restricted ({err_msg[:28]}); rlimit fallback",
    )


def _build_sandbox_preexec(
    cwd: Path, env: dict[str, str] | None = None, *, use_pid_ns: bool = False
) -> Callable[[], None]:
    """Build a child preexec_fn that enforces Linux mount/user/ipc/pid namespace isolation and POSIX rlimits.

    1. Enters unprivileged user + mount + IPC (+ optional PID) namespaces, keeping loopback
       (127.0.0.1) intact for Rank 06 socket exercises and offline HTTP fixtures.
    2. Sets mount propagation to MS_REC | MS_PRIVATE so mounts never leak to the host.
    3. Mounts an unreadable mode-000 tmpfs over KIT_ROOT/corrections, KIT_ROOT/subjects, and KIT_ROOT/pools
       so student binaries cannot read reference solutions or test oracles via direct paths, relative paths,
       symlinks, or /proc/self/root traversal.
    4. Applies clamped POSIX resource limits (RLIMIT_CORE=0, RLIMIT_FSIZE=16MB, RLIMIT_AS=512MB on non-Darwin,
       RLIMIT_NOFILE=1024, RLIMIT_NPROC=256, RLIMIT_CPU=30s).
    """
    kit_root = Path(__file__).resolve().parent.parent
    protected_candidates = [
        kit_root / "corrections",
        kit_root / "subjects",
        kit_root / "pools",
        Path.home() / "exam-basedir",
    ]
    env_exam_basedir = os.environ.get("FT_EXAM_BASEDIR", "").strip()
    if env_exam_basedir:
        protected_candidates.append(Path(env_exam_basedir).expanduser())
    protected_dirs: list[str] = []
    for p_cand in protected_candidates:
        try:
            p_res = str(p_cand.resolve())
        except OSError:
            continue
        if p_res not in protected_dirs:
            protected_dirs.append(p_res)
    cwd_resolved = str(cwd.resolve())
    uid = os.getuid()
    gid = os.getgid()
    env_src = env if env is not None else os.environ
    require_ns = env_src.get("DT_REQUIRE_NAMESPACE_SANDBOX", "0") == "1"

    def _apply_limit(res_const: int, soft: int, hard: int) -> None:
        """Apply one rlimit while clamping to the host hard ceiling so strict hosts work."""
        import resource

        cur_soft, cur_hard = resource.getrlimit(res_const)
        if cur_hard != resource.RLIM_INFINITY:
            hard = min(hard, cur_hard)
            soft = min(soft, hard)
        else:
            soft = min(soft, hard)
        resource.setrlimit(res_const, (soft, hard))

    def _preexec() -> None:
        os.setsid()
        if sys.platform.startswith("linux"):
            try:
                import ctypes

                libc = ctypes.CDLL("libc.so.6", use_errno=True)
                clone_newns = 0x00020000
                clone_newipc = 0x08000000
                clone_newuser = 0x10000000
                clone_newpid = 0x20000000
                ms_rdonly = 1
                ms_nosuid = 2
                ms_nodev = 4
                ms_noexec = 8
                ms_rec = 1 << 14
                ms_private = 1 << 18
                base_ns_flags = clone_newuser | clone_newns | clone_newipc
                # Isolate mount/user/IPC (and PID when supervised) while preserving loopback.
                unshared = (
                    use_pid_ns and libc.unshare(base_ns_flags | clone_newpid) == 0
                ) or (libc.unshare(base_ns_flags) == 0)
                if unshared:
                    try:
                        Path("/proc/self/setgroups").write_bytes(b"deny\n")
                    except OSError:
                        pass
                    Path("/proc/self/uid_map").write_bytes(
                        f"{uid} {uid} 1\n".encode("ascii")
                    )
                    Path("/proc/self/gid_map").write_bytes(
                        f"{gid} {gid} 1\n".encode("ascii")
                    )
                    libc.mount(None, b"/", None, ms_rec | ms_private, None)
                    for pdir in protected_dirs:
                        in_pdir = cwd_resolved == pdir or cwd_resolved.startswith(
                            pdir + os.sep
                        )
                        if not in_pdir and os.path.isdir(pdir):
                            rc_m = libc.mount(
                                b"tmpfs",
                                pdir.encode("utf-8"),
                                b"tmpfs",
                                ms_rdonly | ms_nosuid | ms_nodev | ms_noexec,
                                b"size=4k,mode=000",
                            )
                            if rc_m != 0 and require_ns:
                                raise OSError(
                                    ctypes.get_errno(),
                                    f"Failed to mask protected directory {pdir}",
                                )
                    import struct

                    pr_set_no_new_privs = 38
                    pr_capbset_drop = 24
                    linux_cap_version_3 = 0x20080522
                    libc.prctl(pr_set_no_new_privs, 1, 0, 0, 0)
                    for _cap in range(41):
                        libc.prctl(pr_capbset_drop, _cap, 0, 0, 0)
                    _cap_hdr = struct.pack("II", linux_cap_version_3, 0)
                    _cap_data = struct.pack("IIIIII", 0, 0, 0, 0, 0, 0)
                    if libc.capset(_cap_hdr, _cap_data) != 0 and require_ns:
                        raise OSError(
                            ctypes.get_errno(),
                            "Sandbox capability drop (capset) failed",
                        )
                elif require_ns:
                    raise OSError(
                        ctypes.get_errno(),
                        "Sandbox namespace isolation (unshare) failed",
                    )
            except Exception:
                if require_ns:
                    raise
        elif require_ns:
            raise OSError(
                f"Linux namespace sandbox is required on unsupported OS ({sys.platform})"
            )

        try:
            import resource

            _apply_limit(resource.RLIMIT_CORE, 0, 0)
            _apply_limit(resource.RLIMIT_FSIZE, 16 * 1024 * 1024, 16 * 1024 * 1024)
            # Darwin dyld shared cache requires >512 MB virtual address space on arm64.
            if not sys.platform.startswith("darwin"):
                try:
                    _apply_limit(
                        resource.RLIMIT_AS, 512 * 1024 * 1024, 512 * 1024 * 1024
                    )
                except (ValueError, OSError):
                    pass
            _apply_limit(resource.RLIMIT_NOFILE, 1024, 1024)
            if hasattr(resource, "RLIMIT_NPROC"):
                try:
                    _apply_limit(resource.RLIMIT_NPROC, 256, 256)
                except (ValueError, OSError):
                    pass
            if hasattr(resource, "RLIMIT_CPU"):
                try:
                    _apply_limit(resource.RLIMIT_CPU, 30, 30)
                except (ValueError, OSError):
                    pass
        except Exception:
            pass

    return _preexec


_SANITIZED_ENV_STRIP_KEYS = (
    "PWD",
    "OLDPWD",
    "PYTHONPATH",
    "FT_EXAM_BASEDIR",
    "KIT_ROOT",
    "MAGRATHEA_ROOT",
)


_MACHO_MAGICS = (
    b"\xcf\xfa\xed\xfe",
    b"\xfe\xed\xfa\xcf",
    b"\xce\xfa\xed\xfe",
    b"\xfe\xed\xfa\xce",
    b"\xca\xfe\xba\xbe",
    b"\xbe\xba\xfe\xca",
    b"\xca\xfe\xba\xbf",
    b"\xbf\xba\xfe\xca",
)
_DARWIN_SIP_PREFIXES = (
    "/bin/",
    "/sbin/",
    "/usr/bin/",
    "/usr/sbin/",
    "/System/",
    "/Library/",
)


def _is_darwin_student_macho(
    cmd: Sequence[str] | str | None, cwd: Path, *, shell: bool = False
) -> bool:
    """Return True only when executing a local compiled Mach-O student binary directly."""
    if shell or not cmd or isinstance(cmd, (str, bytes)):
        return False
    prog = str(cmd[0]).strip()
    if (
        "/" not in prog
        or prog == sys.executable
        or prog.startswith(_DARWIN_SIP_PREFIXES)
    ):
        return False
    try:
        cwd_res = cwd.resolve()
        cand = (
            (cwd_res / prog).resolve()
            if not os.path.isabs(prog)
            else Path(prog).resolve()
        )
        if not cand.is_file() or not cand.is_relative_to(cwd_res):
            return False
        with cand.open("rb") as fh:
            return fh.read(4) in _MACHO_MAGICS
    except OSError:
        return False


def _sanitize_child_env(
    env: dict[str, str],
    cwd: Path,
    *,
    cmd: Sequence[str] | str | None = None,
    shell: bool = False,
) -> dict[str, str]:
    """Strip host evaluator path variables and inject Darwin interposition only for student Mach-O binaries."""
    cleaned = dict(env)
    for k in _SANITIZED_ENV_STRIP_KEYS:
        cleaned.pop(k, None)
    cleaned["PWD"] = str(cwd)
    if sys.platform.startswith("darwin"):
        cleaned["COPYFILE_DISABLE"] = "1"
        # Strip inherited harness dylibs so SIP system tools and host compilers stay clean,
        # then attach interposition only when directly executing a student Mach-O executable.
        raw_dyld = cleaned.get("DYLD_INSERT_LIBRARIES", "").strip()
        kept_dyld = [
            p
            for p in raw_dyld.split(":")
            if p and "libsandbox_harness_" not in os.path.basename(p)
        ]
        if kept_dyld:
            cleaned["DYLD_INSERT_LIBRARIES"] = ":".join(kept_dyld)
        else:
            cleaned.pop("DYLD_INSERT_LIBRARIES", None)
        if _is_darwin_student_macho(cmd, cwd, shell=shell) and any(
            cleaned.get(k)
            for k in ("DT_CHECK_LEAKS", "DT_FAIL_MALLOC_AT", "DT_CHUNK_READ")
        ):
            dylib = _ensure_darwin_sandbox_dylib(Path(__file__).resolve().parent.parent)
            if dylib is not None and dylib.is_file():
                cleaned["DYLD_INSERT_LIBRARIES"] = (
                    f"{dylib}:{cleaned['DYLD_INSERT_LIBRARIES']}"
                    if kept_dyld
                    else str(dylib)
                )
    return cleaned


def _run_isolated(
    cmd: Sequence[str] | str,
    *,
    cwd: Path,
    env: dict[str, str] | None = None,
    input_data: str | None = None,
    timeout: float = 2.0,
    shell: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Execute a command in an isolated namespace and process group (`preexec_fn=_build_sandbox_preexec`),
    killing all child/daemon processes on timeout or exit (`GRD-001`, `MUT-C07`, `MUT-C08`).
    Uses bounded stream reading to prevent pipe flood memory exhaustion (OOM).
    """
    if sys.platform == "win32":
        raise RuntimeError(
            "Native Windows is not supported; run Magrathea inside WSL2, Linux, or macOS."
        )
    kit_root = Path(__file__).resolve().parent.parent
    cwd_res = Path(cwd).resolve()
    corr_dir = (kit_root / "corrections").resolve()
    if corr_dir.exists() and cwd_res.is_relative_to(corr_dir):
        raise PermissionError(
            f"Refusing to run isolated child directly inside protected directory: {corr_dir}"
        )
    run_env = _sanitize_child_env(
        dict(env if env is not None else os.environ), cwd_res, cmd=cmd, shell=shell
    )
    run_env.setdefault("DT_ARENA_STATS_FILE", str(cwd_res / "__dt_arena_stats.jsonl"))

    subreaper_bin = (
        _ensure_linux_subreaper(kit_root) if sys.platform.startswith("linux") else None
    )
    if subreaper_bin is not None:
        leak_r, leak_w = os.pipe()
        os.set_inheritable(leak_w, True)
        run_env["DT_SUBREAPER_FD"] = str(leak_w)
        if shell:
            cmd_str = cmd if isinstance(cmd, str) else " ".join(str(x) for x in cmd)
            popen_cmd: Sequence[str] | str = [
                str(subreaper_bin),
                "--",
                "/bin/sh",
                "-c",
                cmd_str,
            ]
        else:
            cmd_list = [cmd] if isinstance(cmd, str) else [str(x) for x in cmd]
            popen_cmd = [str(subreaper_bin), "--", *cmd_list]
        try:
            try:
                proc = subprocess.Popen(
                    popen_cmd,
                    cwd=str(cwd_res),
                    env=run_env,
                    stdin=subprocess.PIPE
                    if input_data is not None
                    else subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    errors="replace",
                    shell=False,
                    pass_fds=(leak_w,),
                    preexec_fn=_build_sandbox_preexec(
                        cwd_res, run_env, use_pid_ns=True
                    ),
                )
            finally:
                os.close(leak_w)
        except Exception:
            os.close(leak_r)
            raise
        try:
            stdout, stderr = _communicate_bounded(
                proc, input_data=input_data, timeout=timeout, use_subreaper=True
            )
        except subprocess.TimeoutExpired:
            _kill_isolated_tree(proc.pid, use_subreaper=True)
            os.close(leak_r)
            raise
        try:
            ctl_data = os.read(leak_r, 64)
        except OSError:
            ctl_data = b""
        finally:
            os.close(leak_r)

        if ctl_data.startswith(b"E:"):
            try:
                err_no = int(ctl_data[2:].split(b"\n", 1)[0])
            except ValueError:
                err_no = errno.ENOENT
            prog_name = str(cmd[0]) if not isinstance(cmd, str) and cmd else str(cmd)
            raise OSError(err_no, os.strerror(err_no), prog_name)

        leaked_bg = b"L" in ctl_data
        try:
            os.killpg(proc.pid, signal.SIGKILL)
            leaked_bg = True
        except ProcessLookupError:
            pass
        except PermissionError:
            leaked_bg = True
        if leaked_bg:
            raise subprocess.TimeoutExpired(cmd, timeout, output=stdout, stderr=stderr)
        return subprocess.CompletedProcess(cmd, proc.returncode or 0, stdout, stderr)

    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd_res),
        env=run_env,
        stdin=subprocess.PIPE if input_data is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
        shell=shell,
        preexec_fn=_build_sandbox_preexec(cwd_res, run_env),
    )
    try:
        stdout, stderr = _communicate_bounded(
            proc, input_data=input_data, timeout=timeout
        )
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        raise

    # Detect and kill any background child/daemon process left in the process group (MUT-C08)
    leaked_bg = False
    try:
        os.killpg(proc.pid, signal.SIGKILL)
        leaked_bg = True
    except ProcessLookupError:
        pass
    except PermissionError:
        leaked_bg = True

    if leaked_bg:
        raise subprocess.TimeoutExpired(cmd, timeout, output=stdout, stderr=stderr)

    return subprocess.CompletedProcess(cmd, proc.returncode or 0, stdout, stderr)


# Precompute a single-pass O(N) translation table mirroring `cat -vE` control-char notation
# while preserving tabs (`\t`) and printable UTF-8 so invisible `\r`/`\x00` bytes are obvious.
_CAT_VE_MAP: dict[int, str] = {0: "^@", 0x7F: "^?"}
for _cp in range(1, 32):
    if _cp not in (9, 10):
        _CAT_VE_MAP[_cp] = f"^{chr(_cp + 64)}"
_CAT_VE_TABLE = str.maketrans(_CAT_VE_MAP)


def render_cat_ve_lines(text: str) -> list[str]:
    r"""Split strictly on '\n' and escape control characters (`\r` -> `^M`, etc.) with trailing '$'."""
    if not text:
        return []
    raw_lines = text[:-1].split("\n") if text.endswith("\n") else text.split("\n")
    return [line.translate(_CAT_VE_TABLE) + "$\n" for line in raw_lines]


def _format_mismatch_char(ch: str) -> str:
    """Format a single diverging character or byte clearly in <= 14 columns."""
    escapes = {"\n": r"\n", "\r": r"\r", "\t": r"\t", "\0": r"\x00"}
    if ch in escapes:
        return f"'{escapes[ch]}' (0x{ord(ch):02x})"
    if ord(ch) < 32 or ord(ch) == 127:
        return (
            f"'^?' (0x{ord(ch):02x})"
            if ord(ch) == 127
            else f"'^{chr(ord(ch) + 64)}' (0x{ord(ch):02x})"
        )
    return repr(ch)


def describe_first_mismatch(expected: str, actual: str) -> str:
    """Scan expected vs actual in O(N) to pinpoint the exact first mismatch line and column."""
    if expected == actual:
        return ""
    line_no = 1
    col_no = 1
    limit = min(len(expected), len(actual))
    # Advance strictly character-by-character so `\r` and `\t` preserve true 1-based positions.
    for idx in range(limit):
        if actual[idx] != expected[idx]:
            msg = (
                f"Mismatch at line {line_no}, col {col_no}: "
                f"got {_format_mismatch_char(actual[idx])}, "
                f"expected {_format_mismatch_char(expected[idx])}"
            )
            return msg[:79]
        if actual[idx] == "\n":
            line_no += 1
            col_no = 1
        else:
            col_no += 1
    if len(actual) < len(expected):
        msg = (
            f"Mismatch at line {line_no}, col {col_no}: "
            f"got EOF, expected {_format_mismatch_char(expected[limit])}"
        )
    else:
        msg = (
            f"Mismatch at line {line_no}, col {col_no}: "
            f"got {_format_mismatch_char(actual[limit])}, expected EOF"
        )
    return msg[:79]


def _to_cat_e(text: str) -> str:
    """Render text with `$` at line endings and caret notation for control bytes."""
    if not text:
        return ""
    ends_nl = text.endswith("\n")
    raw_lines = text[:-1].split("\n") if ends_nl else text.split("\n")
    last_idx = len(raw_lines) - 1
    return "".join(
        ln.translate(_CAT_VE_TABLE) + ("$\n" if (ends_nl or idx < last_idx) else "")
        for idx, ln in enumerate(raw_lines)
    )


@dataclass
class GradeError:
    """Unified structured grading error separating student vs. infrastructure failures."""

    kind: str
    category: str  # "student" | "infrastructure"
    context: str
    suggested_fix: str

    def to_dict(self) -> dict[str, str]:
        """Serialize the structured grade error to a JSON-compatible dictionary."""
        return {
            "kind": self.kind,
            "category": self.category,
            "context": self.context,
            "suggested_fix": self.suggested_fix,
        }


def classify_process_exit_status(
    returncode: int, stderr_text: str = "", timed_out: bool = False
) -> tuple[str, str, bool]:
    """Classify subprocess termination status using trusted_harness/dt_diagnostics.c (via libdt_core.so when built)
    with exact parity fallback. Strictly preserves negative signal numbers (e.g. SIGABRT -6, SIGSEGV -11, SIGBUS -7)
    versus positive normal exit codes (e.g. Exit 6, Exit 11, Exit 7) and memory KO exit codes (42, 43, 44, 45, 46).
    Returns (status_label, reason_detail, is_memory_or_signal_fatal).
    """
    if timed_out:
        return "Timeout", "Command killed by timeout", True
    if returncode == 0:
        return "OK :)", "OK :)", False

    err_s = stderr_text or ""
    if returncode < 0:
        sig = -returncode
        if sig == 6:
            if "[DOUBLE FREE KO]" in err_s:
                return (
                    "Double/Invalid Free KO (abort)",
                    "Double free detected by memory harness",
                    True,
                )
            return (
                "Abort (Signal -6)",
                "Process terminated by SIGABRT (Signal -6)",
                True,
            )
        if sig == 11:
            return (
                "Segmentation fault (Signal -11)",
                "Process terminated by SIGSEGV (Signal -11)",
                True,
            )
        if sig == 7:
            return (
                "Bus error (Signal -7)",
                "Process terminated by SIGBUS (Signal -7)",
                True,
            )
        if sig == 8:
            return (
                "Floating point exception (Signal -8)",
                "Process terminated by SIGFPE (Signal -8)",
                True,
            )
        return f"Signal -{sig}", f"Process terminated by Signal -{sig}", True

    # Positive exit codes (1..255): never misclassify positive exit codes 6, 7, 8, 11 as signals!
    if returncode == 42:
        return (
            "Leak KO (memory leak detected)",
            "Unfreed heap memory blocks detected at exit",
            True,
        )
    if returncode == 43:
        return (
            "Redzone KO (heap buffer overflow / off-by-one)",
            "Heap redzone canary corruption detected",
            True,
        )
    if returncode == 44:
        if "[ARENA OWNERSHIP KO]" in err_s:
            return (
                "Invalid Free KO (arena ownership violation)",
                "Student attempted to free/realloc harness arena pointer",
                True,
            )
        return (
            "Invalid Free KO (untracked or misaligned pointer)",
            "Attempted to free untracked or misaligned pointer",
            True,
        )
    if returncode == 45:
        return (
            "Allocation Tracking Exhausted KO",
            "Allocation tracking capacity exceeded",
            True,
        )
    if returncode == 46 or (returncode == 6 and "[DOUBLE FREE KO]" in err_s):
        return (
            "Double/Invalid Free KO (abort)",
            "Double free detected by memory harness",
            True,
        )

    return f"Exit {returncode}", f"Non-zero exit code {returncode}", False


def classify_grade_error(
    subject_id: str, ok: bool, status: str, reason: str, last_cmd: str = ""
) -> GradeError | None:
    """Classify a failed grading outcome into student or infrastructure error metadata."""
    if ok:
        return None
    s_low = (status or "").lower()
    r_low = (reason or "").lower()
    combined = f"{s_low} | {r_low}"

    # 1. Infrastructure / configuration failures (never blamed on student code)
    if (
        "configuration error" in combined
        or "malformed" in combined
        or "no test cases executed" in combined
        or "empty test oracle" in combined
    ):
        if "meta.yml" in combined:
            kind = "malformed_meta_yaml"
            fix = f"Fix YAML syntax in subjects/{subject_id}/meta.yml."
        elif "tests.yml" in combined:
            kind = "malformed_tests_yaml"
            fix = f"Fix YAML syntax in subjects/{subject_id}/tests.yml."
        elif "nm" in combined or "compiler" in combined:
            kind = "missing_toolchain_binary"
            fix = "Ensure `cc`, `c++`, and `nm` (binutils) are installed and on PATH."
        else:
            kind = "empty_test_oracle"
            fix = f"Ensure subjects/{subject_id}/tests.yml defines at least one valid test case."
        return GradeError(
            kind=kind,
            category="infrastructure",
            context=f"{subject_id}: {status} ({reason})",
            suggested_fix=fix,
        )

    # 2. Student failures (actionable feedback without leaking solutions)
    if "quota exceeded" in combined or "disk quota" in combined:
        return GradeError(
            kind="vogsphere_quota_exceeded",
            category="student",
            context=f"{subject_id}: {reason}",
            suggested_fix="Remove binaries, object files, or large assets from git history and keep Vogsphere <= 100 MB.",
        )
    if "nothing turned in" in combined or "missing" in combined:
        return GradeError(
            kind="nothing_turned_in",
            category="student",
            context=f"{subject_id}: {reason}",
            suggested_fix=f"Place the required turn-in file(s) in rendu/{subject_id}/ and push to Vogsphere.",
        )
    if "main()" in combined:
        return GradeError(
            kind="forbidden_main",
            category="student",
            context=f"{subject_id}: {reason}",
            suggested_fix="Remove or guard your test `main()` function before submitting a function-only exercise.",
        )
    if "-42" in combined or "cheating" in combined or "forbidden" in combined:
        return GradeError(
            kind="forbidden_symbol_or_header",
            category="student",
            context=f"{subject_id}: {reason}",
            suggested_fix="Remove forbidden functions, headers, or inline assembly and restrict calls to "
            " the subject's Allowed functions list.",
        )
    if "norme" in combined or "sh-norm" in combined:
        return GradeError(
            kind="norm_error",
            category="student",
            context=f"{subject_id}: {reason}",
            suggested_fix="Run `norminette` (or `shnorm` for shell scripts) and fix formatting/style violations.",
        )
    if (
        "does not compile" in combined
        or "compilation" in combined
        or "must_not_compile" in combined
    ):
        return GradeError(
            kind="compile_error",
            category="student",
            context=f"{subject_id}: {reason}",
            suggested_fix="Compile locally with `-Wall -Wextra -Werror` and match the exact prototype and header requirements.",
        )
    if "makefile" in combined or "relink" in combined or "wildcard" in combined:
        return GradeError(
            kind="makefile_error",
            category="student",
            context=f"{subject_id}: {reason}",
            suggested_fix="Ensure your Makefile defines $(NAME), all, clean, fclean, re, uses explicit source lists, and does not relink.",
        )
    if "timeout" in combined or "timed out" in combined:
        return GradeError(
            kind="timeout",
            category="student",
            context=f"{subject_id}: {reason}"
            + (f" while running `{last_cmd}`" if last_cmd else ""),
            suggested_fix="Check loop termination conditions, pointer increments, and blocking read() calls.",
        )
    if any(
        k in combined
        for k in (
            "segfault",
            "sigsegv",
            "sigabrt",
            "bus error",
            "sigbus",
            "fpe",
            "sigfpe",
            "signal",
            "crash",
            "asan",
            "ubsan",
            "overflow",
        )
    ):
        return GradeError(
            kind="runtime_crash_or_sanitizer",
            category="student",
            context=f"{subject_id}: {status} ({reason})",
            suggested_fix="Check null-pointer dereferences, out-of-bounds array indexing, signed integer overflow, and unallocated memory access.",
        )
    if (
        "leak" in combined
        or "free" in combined
        or "heap" in combined
        or "memory" in combined
    ):
        return GradeError(
            kind="memory_error",
            category="student",
            context=f"{subject_id}: {reason}",
            suggested_fix="Ensure every heap allocation is freed on all return paths and handle `malloc() == NULL` gracefully.",
        )
    if "output limit" in combined or "truncated" in combined:
        return GradeError(
            kind="output_limit_exceeded",
            category="student",
            context=f"{subject_id}: {reason}",
            suggested_fix="Prevent unbounded output loops; output exceeded the 64 KB stream cap.",
        )
    if "exit" in combined or "return code" in combined:
        return GradeError(
            kind="unexpected_exit_code",
            category="student",
            context=f"{subject_id}: {reason}",
            suggested_fix="Verify main() return value or exit status on both valid and error inputs.",
        )
    return GradeError(
        kind="diff_mismatch",
        category="student",
        context=f"{subject_id}: {status}" + (f" on `{last_cmd}`" if last_cmd else ""),
        suggested_fix="Compare expected vs. actual `cat -e` output in the trace (check trailing spaces and newlines).",
    )


@contextlib.contextmanager
def _tracked_eval_tempdir(exec_tmp_root: Path, stats_sink: list[dict[str, int] | None]):
    with tempfile.TemporaryDirectory(prefix="dt_c_", dir=str(exec_tmp_root)) as tmp:
        try:
            yield tmp
        finally:
            stats_sink[0] = _collect_arena_stats(Path(tmp))


def _collect_arena_stats(work: Path) -> dict[str, int] | None:
    """Aggregate real measured Arena & Student Heap telemetry from __dt_arena_stats.jsonl."""
    stats_file = work / "__dt_arena_stats.jsonl"
    if not stats_file.is_file():
        return None
    agg = {
        "sandbox_runs": 0,
        "regions_allocated": 0,
        "active_regions_max": 0,
        "reserved_bytes_max": 0,
        "used_bytes_max": 0,
        "peak_reserved_bytes": 0,
        "peak_used_bytes": 0,
        "total_allocations": 0,
        "reused_regions": 0,
        "allocation_failures": 0,
        "reset_count": 0,
        "rewind_count": 0,
        "trim_count": 0,
        "student_malloc_calls": 0,
        "student_free_calls": 0,
        "student_leaked_blocks": 0,
        "student_leaked_bytes": 0,
    }
    parsed_any = False
    for raw_line in stats_file.read_text(
        encoding="utf-8", errors="ignore"
    ).splitlines():
        raw_line = raw_line.strip()
        if not raw_line:
            continue
        try:
            row = json.loads(raw_line)
        except Exception:
            continue
        if not isinstance(row, dict):
            continue
        parsed_any = True
        agg["sandbox_runs"] += 1
        agg["regions_allocated"] += int(row.get("regions_allocated", 0))
        agg["active_regions_max"] = max(
            agg["active_regions_max"], int(row.get("active_regions", 0))
        )
        agg["reserved_bytes_max"] = max(
            agg["reserved_bytes_max"], int(row.get("reserved_bytes", 0))
        )
        agg["used_bytes_max"] = max(
            agg["used_bytes_max"], int(row.get("used_bytes", 0))
        )
        agg["peak_reserved_bytes"] = max(
            agg["peak_reserved_bytes"], int(row.get("peak_reserved_bytes", 0))
        )
        agg["peak_used_bytes"] = max(
            agg["peak_used_bytes"], int(row.get("peak_used_bytes", 0))
        )
        agg["total_allocations"] += int(row.get("total_allocations", 0))
        agg["reused_regions"] += int(row.get("reused_regions", 0))
        agg["allocation_failures"] += int(row.get("allocation_failures", 0))
        agg["reset_count"] += int(row.get("reset_count", 0))
        agg["rewind_count"] += int(row.get("rewind_count", 0))
        agg["trim_count"] += int(row.get("trim_count", 0))
        agg["student_malloc_calls"] += int(row.get("student_malloc_calls", 0))
        agg["student_free_calls"] += int(row.get("student_free_calls", 0))
        agg["student_leaked_blocks"] += int(row.get("student_leaked_blocks", 0))
        agg["student_leaked_bytes"] += int(row.get("student_leaked_bytes", 0))
    return agg if parsed_any else None


@dataclass
class GradeReport:
    """Structured result of grading a 42/1337 exercise submission."""

    subject_id: str
    ok: bool
    status: str
    reason: str
    trace_text: str
    trap_diagnostic: str = ""
    golden_oracle: dict[str, str] = field(default_factory=dict)
    last_cmd: str = ""
    expected_cat_e: str = ""
    actual_cat_e: str = ""
    error_info: dict[str, str] | None = None
    arena_stats: dict[str, int] | None = None

    def __post_init__(self) -> None:
        if not self.ok and self.error_info is None:
            err = classify_grade_error(
                self.subject_id, self.ok, self.status, self.reason, self.last_cmd
            )
            if err is not None:
                self.error_info = err.to_dict()

    @property
    def is_infrastructure_error(self) -> bool:
        """Return True if the failure originated in grader infrastructure."""
        return bool(
            self.error_info and self.error_info.get("category") == "infrastructure"
        )

    @property
    def passed(self) -> bool:
        """Return True when the submission passed grading."""
        return self.ok

    @property
    def grade(self) -> int:
        """Return numeric 42 grade (100, 0, or -42)."""
        return 100 if self.ok else (-42 if "-42" in self.status else 0)

    @property
    def trace(self) -> str:
        """Return the raw Deepthought trace text."""
        return self.trace_text

    def format_exam_trace_summary(self, *, include_coaching: bool = False) -> str:
        """Format the 42/1337 ExamShell TRACE block for failed submissions."""
        if self.ok:
            return ">>>>>>>>>> SUCCESS <<<<<<<<<<"
        if self.is_infrastructure_error and self.error_info:
            return (
                "==================== INFRASTRUCTURE ERROR ====================\n"
                f"Kind   : {self.error_info['kind']}\n"
                f"Context: {self.error_info['context']}\n"
                f"Action : {self.error_info['suggested_fix']}\n"
                "==============================================================\n"
                ">>>>>>>>>> ERROR: Grader configuration/infrastructure issue <<<<<<<<<<"
            )
        if "-42" in self.status or "Cheating" in self.status:
            return (
                "==================== TRACE ====================\n"
                f"Reason : {self.reason}\n"
                "===============================================\n"
                ">>>>>>>>>> FAILURE: Cheat detected (forbidden function) <<<<<<<<<<"
            )
        coaching_suffix = ""
        if include_coaching and self.error_info:
            coaching_suffix = f"\n[Suggested Fix]: {self.error_info['suggested_fix']}"
            if self.trap_diagnostic:
                coaching_suffix += f"\n[Coaching Hint]: {self.trap_diagnostic}"
        if self.expected_cat_e or self.actual_cat_e:
            exp_s = self.expected_cat_e.rstrip("\n")
            act_s = self.actual_cat_e.rstrip("\n")
            return (
                "==================== TRACE ====================\n"
                f"Command: {self.last_cmd or f'./{self.subject_id} | cat -e'}\n"
                "--- Expected Output (cat -e) ---\n"
                f"{exp_s}\n"
                "--- Your Output (cat -e) ---\n"
                f"{act_s}\n"
                "===============================================\n"
                ">>>>>>>>>> FAILURE <<<<<<<<<<" + coaching_suffix
            )
        cmd_line = f"Command: {self.last_cmd}\n" if self.last_cmd else ""
        return (
            "==================== TRACE ====================\n"
            f"{cmd_line}"
            f"Status : {self.status}\n"
            f"Detail : {self.reason}\n"
            "===============================================\n"
            ">>>>>>>>>> FAILURE <<<<<<<<<<" + coaching_suffix
        )


TRACE_MODES = ("real", "helpful")


def add_trace_mode_arguments(parser: Any, *, default: str | None = "real") -> None:
    """Register shared --trace-mode and --helpful CLI options (defaulting to Real-42 hidden traces)."""
    parser.add_argument(
        "--trace-mode",
        choices=TRACE_MODES,
        default=default,
        help="Trace detail mode: 'real' (42 hidden c_function inputs/diffs, default) or 'helpful' (show unified diffs)",
    )
    parser.add_argument(
        "--helpful",
        action="store_true",
        help="Shortcut for --trace-mode helpful (reveal c_function test expressions and unified diffs)",
    )


def resolve_trace_mode(args: Any, override: str | None = None) -> str:
    """Resolve normalized trace mode ('real' or 'helpful') safely from args or SimpleNamespace."""
    if override in TRACE_MODES:
        return str(override)
    if getattr(args, "helpful", False) or getattr(args, "reveal_tests", False):
        return "helpful"
    mode = str(getattr(args, "trace_mode", "real") or "real").strip().lower()
    return mode if mode in TRACE_MODES else "real"


def parse_trace_mode_arg(arg: str) -> tuple[str | None, str | None]:
    """Parse an interactive trace-mode command argument into (new_mode, error_msg)."""
    toks = str(arg or "").strip().lower().split()
    if toks and toks[0] == "mode":
        toks = toks[1:]
    if not toks:
        return None, None
    if len(toks) == 1 and toks[0] in TRACE_MODES:
        return toks[0], None
    return None, "Usage: trace-mode [real|helpful]"


MAX_OUTPUT_BYTES = 65536
MAX_DIFF_PREVIEW_BYTES = 8192


def _truncate_stream(text: str, limit: int = MAX_OUTPUT_BYTES) -> tuple[str, bool]:
    """Truncate oversized stdout/stderr stream to prevent OOM or trace bloat (`MAJ-02`)."""
    if len(text) <= limit:
        return text, False
    return (
        text[:limit]
        + f"\n...[Output truncated at {limit // 1024} KB — Output limit exceeded]...\n",
        True,
    )


def _find_first_mismatch_index(expected: str, actual: str) -> int:
    """Locate the exact first differing index in O(N) time and O(1) extra space."""
    limit = min(len(expected), len(actual))
    chunk_sz = 4096
    pos = 0
    while pos + chunk_sz <= limit:
        if expected[pos : pos + chunk_sz] != actual[pos : pos + chunk_sz]:
            break
        pos += chunk_sz
    while pos < limit and expected[pos] == actual[pos]:
        pos += 1
    return pos


_HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(,\d+)? \+(\d+)(,\d+)? @@(.*)$")


def format_unified_diff(
    expected: str,
    actual: str,
    label_exp: str = "test.output",
    label_got: str = "user_output",
) -> str:
    """Format a bounded cat -vE unified diff anchored at the true first mismatch."""
    if expected == actual:
        return ""

    # Compute the exact mismatch coordinate on full streams before slicing preview windows
    # so discrepancies past MAX_DIFF_PREVIEW_BYTES never collapse into an empty diff.
    mismatch_note = describe_first_mismatch(expected, actual)

    if expected + "\n" == actual or actual + "\n" == expected:
        exp_has_nl = expected.endswith("\n")
        got_has_nl = actual.endswith("\n")
        base_text = actual[:-1] if (got_has_nl and not exp_has_nl) else expected[:-1]
        line_no = base_text.count("\n") + 1
        last_nl = base_text.rfind("\n")
        tail_seg = base_text[last_nl + 1 :]
        if len(tail_seg) > 512:
            tail_seg = "..." + tail_seg[-509:]
        last_line = tail_seg.translate(_CAT_VE_TABLE)
        out = [
            f"--- {label_got}$\n",
            f"+++ {label_exp}$\n",
            f"@@ -{line_no} +{line_no} @@$\n",
            f"-{last_line}$\n",
        ]
        if not got_has_nl:
            out.append("\\ No newline at end of file$\n")
        out.append(f"+{last_line}$\n")
        if not exp_has_nl:
            out.append("\\ No newline at end of file$\n")
        if mismatch_note:
            out.append(f"{mismatch_note}\n")
        return "".join(out).rstrip("\n")

    if (
        len(expected) <= MAX_DIFF_PREVIEW_BYTES
        and len(actual) <= MAX_DIFF_PREVIEW_BYTES
    ):
        exp_win = expected
        act_win = actual
        base_line = 0
        got_reaches_eof = True
    else:
        mm_idx = _find_first_mismatch_index(expected, actual)
        half = MAX_DIFF_PREVIEW_BYTES // 2
        search_floor = max(0, mm_idx - half)
        win_start = search_floor
        # Step back up to 3 lines before the mismatch line so unified context remains readable.
        nl_pos = mm_idx
        lines_back = 0
        while lines_back < 4:
            found = expected.rfind("\n", search_floor, nl_pos)
            if found == -1:
                break
            win_start = found + 1
            nl_pos = found
            lines_back += 1
        else:
            win_start = nl_pos + 1
        if win_start == search_floor and search_floor > 0:
            # Avoid slicing mid-line right after an earlier offset when a single line is huge;
            # keep a compact lookbehind when no newline sits in the lookback window.
            prev_nl = expected.rfind("\n", 0, search_floor)
            if prev_nl == -1 or (mm_idx - prev_nl) > half:
                win_start = max(0, mm_idx - 128)
        base_line = expected.count("\n", 0, win_start)
        win_end = mm_idx + half
        exp_win = expected[win_start:win_end]
        act_win = actual[win_start:win_end]
        got_reaches_eof = win_end >= len(actual)

    exp_lines = render_cat_ve_lines(exp_win)
    got_lines = render_cat_ve_lines(act_win)
    diff = list(
        difflib.unified_diff(
            got_lines,
            exp_lines,
            fromfile=label_got,
            tofile=label_exp,
            n=3,
        )
    )
    if diff and base_line > 0:
        adjusted: list[str] = []
        for dline in diff:
            hm = _HUNK_HEADER_RE.match(dline)
            if hm:
                s_old = int(hm.group(1)) + base_line
                c_old = hm.group(2) or ""
                s_new = int(hm.group(3)) + base_line
                c_new = hm.group(4) or ""
                adjusted.append(f"@@ -{s_old}{c_old} +{s_new}{c_new} @@{hm.group(5)}\n")
            else:
                adjusted.append(dline)
        diff = adjusted

    got_has_nl = actual.endswith("\n")
    if diff and got_reaches_eof and not got_has_nl and actual:
        last_minus_idx = max(
            (
                i
                for i, line in enumerate(diff)
                if line.startswith("-") and not line.startswith("---")
            ),
            default=-1,
        )
        if last_minus_idx != -1:
            diff.insert(last_minus_idx + 1, "\\ No newline at end of file$\n")
    body = "".join(diff).rstrip("\n")
    if mismatch_note:
        return f"{body}\n{mismatch_note}" if body else mismatch_note
    return body


@functools.lru_cache(maxsize=1)
def _cached_host_and_compiler_info() -> tuple[str, str, str, str]:
    host = platform.node() or "deepthought-worker"
    u = platform.uname()
    uname_s = f"{u.system} {u.release} {u.machine}"
    gcc_v = (
        subprocess.run(
            ["gcc", "--version"], capture_output=True, text=True
        ).stdout.splitlines()[0]
        if shutil.which("gcc")
        else "gcc (Debian) 12.2.0"
    )
    clang_v = (
        subprocess.run(
            ["clang", "--version"], capture_output=True, text=True
        ).stdout.splitlines()[0]
        if shutil.which("clang")
        else "clang: not installed (dual-compiler check skipped)"
    )
    return host, uname_s, gcc_v, clang_v


def build_deepthought_header(
    subject_id: str,
    rendu_dir=None,
    expected_files=None,
    git_repo=None,
    git_log_text: str | None = None,
    **kwargs,
) -> str:
    """Build the canonical Deepthought trace header block for a grading run."""
    host, uname, gcc_v, clang_v = _cached_host_and_compiler_info()
    dt = time.strftime("%a %b %d %H:%M:%S %Z %Y")
    lines = [
        "= Host-specific information ====================================================",
        "$> hostname; uname -msr",
        host,
        uname,
        "$> date",
        dt,
        "$> gcc --version",
        gcc_v,
        "$> clang --version",
        clang_v,
        "",
        "= User files collection ========================================================",
        "Collecting user files from Vogsphere",
        f"Repository URL: vogsphere@vogsphere.1337.ma:exam-session/{subject_id}",
        "",
        "= Git history ==================================================================",
        '$> git -C user_repo log -n 5 --pretty=format:"%H - %an, %ad : %s"',
    ]
    if git_log_text:
        lines.append(git_log_text.strip())
    elif git_repo and pathlib.Path(git_repo).exists():
        r = subprocess.run(
            [
                "git",
                "-C",
                str(git_repo),
                "log",
                "-n",
                "5",
                "--pretty=format:%H - %an, %ad : %s",
            ],
            capture_output=True,
            text=True,
        )
        lines.append(
            r.stdout.strip()
            if r.returncode == 0 and r.stdout.strip()
            else "No commits found in bare repository"
        )
    elif (
        rendu_dir
        and pathlib.Path(rendu_dir).exists()
        and (pathlib.Path(rendu_dir) / ".git").exists()
    ):
        r = subprocess.run(
            [
                "git",
                "-C",
                str(rendu_dir),
                "log",
                "-n",
                "5",
                "--pretty=format:%H - %an, %ad : %s",
            ],
            capture_output=True,
            text=True,
        )
        lines.append(
            r.stdout.strip()
            if r.returncode == 0 and r.stdout.strip()
            else "Local working tree evaluation"
        )
    else:
        lines.append("Local working tree evaluation")
    if rendu_dir and pathlib.Path(rendu_dir).exists():
        r_path = pathlib.Path(rendu_dir)
        ls_lines = [f"{r_path}:"]
        try:
            entries = sorted(r_path.iterdir(), key=lambda p: p.name)
            ls_lines.append(f"total {len(entries) * 4}")
            for ent in entries:
                if ent.name == ".git":
                    continue
                st = ent.lstat()
                mode_s = stat_mod.filemode(st.st_mode)
                mtime_s = time.strftime("%b %e %H:%M", time.localtime(st.st_mtime))
                ls_lines.append(
                    f"{mode_s} 1 user group {st.st_size:6d} {mtime_s} {ent.name}"
                )
        except OSError:
            pass
        lines.extend(
            [
                "",
                "= Collected files ==============================================================",
                "$> ls -lAR /var/tmp/deepthought/user_repo",
                "\n".join(ls_lines),
            ]
        )
    lines.append("")
    return "\n".join(lines)


_LINTER_MODULE_CACHE: dict[tuple[str, str], Any] = {}


def _load_linter_module(script_path: Path, mod_name: str) -> Any:
    try:
        sha = hashlib.sha256(script_path.read_bytes()).hexdigest()[:16]
    except OSError:
        return None
    key = (f"{mod_name}:{script_path.resolve()}", sha)
    mod = _LINTER_MODULE_CACHE.get(key)
    if mod is not None:
        return mod
    from importlib.machinery import SourceFileLoader

    loader = SourceFileLoader(mod_name, str(script_path))
    spec = importlib.util.spec_from_loader(mod_name, loader)
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    _LINTER_MODULE_CACHE[key] = mod
    return mod


NORMINETTE_RULES = ("CheckForbiddenSourceHeader", "CheckDefine")


def norminette_rule_for(meta: dict) -> str:
    """The -R rule the subject asks for (meta.yml 'norminette_rule'), e.g. CheckDefine for C 08 ft_abs.h."""
    rule = str(meta.get("norminette_rule") or NORMINETTE_RULES[0])
    return rule if rule in NORMINETTE_RULES else NORMINETTE_RULES[0]


def run_norminette_check(
    kit_root: Path,
    files: list[Path],
    *,
    is_shell: bool = False,
    rule: str = NORMINETTE_RULES[0],
) -> tuple[bool, str]:
    """Run norminette or bin/shnorm across expected submission files."""
    if is_shell:
        shnorm = kit_root / "bin/shnorm"
        if not shnorm.exists():
            return True, "shnorm skipped"
        sh_files = [f for f in files if f.suffix == ".sh"]
        if not sh_files:
            return True, "OK"
        mod = _load_linter_module(shnorm, "_dt_shnorm_mod")
        if mod is not None and hasattr(mod, "ShNormLinter"):
            linter = mod.ShNormLinter(oneliner_mode=True)
            out_lines: list[str] = []
            any_err = False
            for sp in sh_files:
                errs = linter.check_file(sp)
                if not errs:
                    out_lines.append(f"{sp}: OK!")
                else:
                    any_err = True
                    out_lines.append(f"{sp}: Error!")
                    for e in errs:
                        out_lines.append(e.format_42(color=False))
            out = "\n".join(out_lines)
            return (
                not any_err
            ), f"$> shnorm -1 {' '.join(f.name for f in files)}\n{out}"
        proc = subprocess.run(
            [sys.executable, str(shnorm), "-1", *[str(f) for f in sh_files]],
            capture_output=True,
            text=True,
            errors="replace",
        )
        out = (proc.stdout + proc.stderr).strip()
        return (
            proc.returncode == 0,
            f"$> shnorm -1 {' '.join(f.name for f in files)}\n{out}",
        )

    local_norm = kit_root / "bin/norminette"
    c_files = [f for f in files if f.suffix in {".c", ".h"}]
    if not c_files:
        return True, "OK"
    # Only the official 42 norminette gives a verdict. When it cannot run, that is an environment
    # problem (reported by the caller), never a silent pass or an imitation's verdict.
    mod = (
        _load_linter_module(local_norm, "_dt_norminette_mod")
        if local_norm.exists()
        else None
    )
    if mod is None or not hasattr(mod, "run_official"):
        raise FileNotFoundError(
            2, "official 42 norminette not found; run ./install.sh", "bin/norminette"
        )
    parents = {f.parent for f in c_files}
    one_dir = parents.pop() if len(parents) == 1 else None
    shown = [f.name if one_dir else str(f) for f in c_files]
    official = mod.run_official([Path(n) for n in shown], cwd=one_dir, rule=rule)
    if official is None:
        why_not = (
            mod.official_command()[1]
            if hasattr(mod, "official_command")
            else "not available"
        )
        raise FileNotFoundError(
            2,
            f"official 42 norminette cannot run ({why_not}); run ./install.sh",
            "norminette",
        )
    ok_official, out_official = official
    return (
        ok_official,
        f"$> norminette -R {rule} {' '.join(f.name for f in c_files)}\n{out_official}",
    )


def evaluate_c_header(
    subject_id: str, submit_dir: Path, meta: dict, trace: list[str]
) -> tuple[bool, str]:
    """Compile a real C program including the header twice to verify #ifndef include guards, macros, and prototypes."""
    exp = (meta.get("expected_files") or [f"{subject_id}"])[0]
    hfile = submit_dir / exp
    if not hfile.exists():
        return False, "Nothing turned in"

    inc_viol = check_forbidden_c_includes([hfile], allowed_root=submit_dir)
    if inc_viol:
        trace.extend(inc_viol)
        return False, f"Cheating (-42): {inc_viol[0]}"
    txt = hfile.read_text(encoding="utf-8", errors="ignore")
    if not (
        re.search(r"#\s*ifndef\b", txt)
        and re.search(r"#\s*define\b", txt)
        and re.search(r"#\s*endif\b", txt)
    ):
        trace.append("Header error: Missing #ifndef / #define / #endif include guard!")
        return False, "Does not compile (missing include guard)"

    with tempfile.TemporaryDirectory(
        prefix="dt_hdr_", dir=str(get_executable_temp_root())
    ) as td:
        work = Path(td)
        shutil.copy2(hfile, work / hfile.name)
        if subject_id == "ft_abs.h" or hfile.name == "ft_abs.h":
            test_c = (
                f'#include "{hfile.name}"\n#include "{hfile.name}"\n#include <stdio.h>\n'
                "int main(void) {\n"
                "    if (ABS(-5) != 5 || ABS(5) != 5 || ABS(-10 + 3) != 7 || ABS(0) != 0) return 1;\n"
                "    if (ABS(-1) != 1 || ABS(1) != 1 || ABS(-1337) != 1337) return 1;\n"
                "    if (ABS(2147483647) != 2147483647 || ABS(-ABS(-99)) != 99 || (ABS(-5) * 2) != 10) return 1;\n"
                "    return 0;\n"
                "}\n"
            )
        elif subject_id == "ft_point.h" or hfile.name == "ft_point.h":
            test_c = (
                f'#include "{hfile.name}"\n#include "{hfile.name}"\n'
                "void set_point(t_point *point) { point->x = 42; point->y = 21; }\n"
                "int main(void) { t_point p; set_point(&p); return (p.x == 42 && p.y == 21) ? 0 : 1; }\n"
            )
        elif subject_id == "ft_boolean.h" or hfile.name == "ft_boolean.h":
            test_c = (
                f'#include "{hfile.name}"\n#include "{hfile.name}"\n'
                "#include <string.h>\n"
                "void\tft_putstr(char *str) { while (*str) write(1, str++, 1); }\n"
                "t_bool ft_is_even(int nbr) { return ((EVEN(nbr)) ? TRUE : FALSE); }\n"
                "int main(void) {\n"
                "    if (ft_is_even(4) != TRUE || ft_is_even(3) != FALSE) return 1;\n"
                "    if (ft_is_even(0) != TRUE || ft_is_even(-2) != TRUE || ft_is_even(-1) != FALSE) return 1;\n"
                '    if (strcmp(EVEN_MSG, "I have an even number of arguments.\\n") != 0) return 1;\n'
                '    if (strcmp(ODD_MSG, "I have an odd number of arguments.\\n") != 0) return 1;\n'
                "    if (0) ft_putstr(EVEN_MSG);\n"
                "    return (SUCCESS);\n"
                "}\n"
            )
        elif subject_id == "ft.h" or hfile.name == "ft.h":
            # Verify all 5 required prototypes in ft.h BEFORE dummy definitions (GRD-016)
            test_c = (
                f'#include "{hfile.name}"\n#include "{hfile.name}"\n'
                "int main(void) {\n"
                "    void (*p1)(char) = ft_putchar;\n"
                "    void (*p2)(int *, int *) = ft_swap;\n"
                "    void (*p3)(char *) = ft_putstr;\n"
                "    int (*p4)(char *) = ft_strlen;\n"
                "    int (*p5)(char *, char *) = ft_strcmp;\n"
                "    if (!p1 || !p2 || !p3 || !p4 || !p5) return 1;\n"
                "    return 0;\n"
                "}\n"
                "void ft_putchar(char c) { (void)c; }\n"
                "void ft_swap(int *a, int *b) { (void)a; (void)b; }\n"
                "void ft_putstr(char *str) { (void)str; }\n"
                "int ft_strlen(char *str) { (void)str; return 0; }\n"
                "int ft_strcmp(char *s1, char *s2) { (void)s1; (void)s2; return 0; }\n"
            )
        else:
            test_c = f'#include "{hfile.name}"\n#include "{hfile.name}"\nint main(void) {{ return 0; }}\n'

        (work / "test_hdr.c").write_text(test_c, encoding="utf-8")
        cmd = ["cc", *FLAGS_COMPILE_SAFE, "test_hdr.c", "-o", "test_hdr"]
        trace.append(
            "$> " + " ".join(["cc", *FLAGS_DEFAULT, "test_hdr.c", "-o", "test_hdr"])
        )
        proc = _run_isolated(cmd, cwd=work, timeout=5.0)
        if proc.returncode != 0:
            trace.append(proc.stderr.strip())
            return False, "Does not compile"
        rproc = _run_isolated([str(work / "test_hdr")], cwd=work, timeout=2.0)
        if rproc.returncode != 0:
            trace.append("Macro / struct evaluation failed!")
            return False, "Diff KO :("
    trace.append("Header compilation & double-inclusion guard check: OK :D")
    return True, "OK :)"


def _validate_turnin_tree(
    kit_root: Path,
    subject_id: str,
    submit_dir: Path,
    expected_files: Sequence[str],
    trace: list[str],
    oracle_info: dict,
) -> GradeReport | None:
    """Reject symlinks and oversized (>1 MB) source files before copying submissions."""
    protected_roots = [
        (kit_root / sub).resolve() for sub in ("corrections", "subjects", "pools")
    ]
    if submit_dir.is_symlink():
        try:
            resolved_submit = submit_dir.resolve()
        except OSError:
            resolved_submit = None
        if resolved_submit is None or any(
            resolved_submit == root or resolved_submit.is_relative_to(root)
            for root in protected_roots
        ):
            trace.append(
                "Cheating (-42): Symbolic link to protected kit directory in submission\nGrade: 0"
            )
            return GradeReport(
                subject_id,
                False,
                "Cheating (-42)",
                "Symbolic links are forbidden in submission directory",
                "\n".join(trace),
                "",
                oracle_info,
            )

    candidates: list[Path] = [
        submit_dir / str(exp) for exp in expected_files if "*" not in str(exp)
    ]
    try:
        candidates.extend(submit_dir.rglob("*"))
    except OSError:
        pass

    src_suffixes = {".c", ".h", ".cpp", ".hpp", ".cc", ".cxx", ".inc", ".py"}
    seen: set[Path] = set()
    for entry in candidates:
        if entry in seen:
            continue
        seen.add(entry)
        try:
            rel_parts = entry.relative_to(submit_dir).parts
        except ValueError:
            rel_parts = ()
        if ".git" in rel_parts:
            continue
        if entry.is_symlink():
            trace.append(
                f"Cheating (-42): Symbolic link detected in submission directory: {entry.name}\nGrade: 0"
            )
            return GradeReport(
                subject_id,
                False,
                "Cheating (-42)",
                f"Symbolic links are forbidden in turn-in directory: {entry.name}",
                "\n".join(trace),
                "",
                oracle_info,
            )
        if (
            not any(part.startswith(".") for part in rel_parts)
            and entry.is_file()
            and entry.suffix.lower() in src_suffixes
        ):
            try:
                fsize = entry.stat().st_size
            except OSError:
                fsize = 0
            if fsize > MAX_SOURCE_FILE_BYTES:
                trace.append(
                    f"Does not compile: '{entry.name}' exceeds maximum source size limit (1 MB)\nGrade: 0"
                )
                return GradeReport(
                    subject_id,
                    False,
                    "Does not compile",
                    f"File '{entry.name}' exceeds 1 MB limit",
                    "\n".join(trace),
                    "",
                    oracle_info,
                )
    return None


_CPP_FORBIDDEN_CALL_RE = re.compile(
    r"\b(?:system|popen|fork|execl|execle|execlp|execv|execve|execvp|dlopen|dlsym)\s*\("
)
_CPP_MEM_SHIM_CODE = (
    "#include <cstdlib>\n"
    "#include <new>\n"
    "void *operator new(std::size_t sz) throw(std::bad_alloc) {\n"
    "    void *p = std::malloc(sz ? sz : 1);\n"
    "    if (!p) throw std::bad_alloc();\n"
    "    return p;\n"
    "}\n"
    "void *operator new[](std::size_t sz) throw(std::bad_alloc) {\n"
    "    return ::operator new(sz);\n"
    "}\n"
    "void operator delete(void *p) throw() { std::free(p); }\n"
    "void operator delete[](void *p) throw() { std::free(p); }\n"
    "#if __cplusplus >= 201402L\n"
    "void operator delete(void *p, std::size_t) throw() { std::free(p); }\n"
    "void operator delete[](void *p, std::size_t) throw() { std::free(p); }\n"
    "#endif\n"
)


def _append_fatal_mem_stderr(trace: list[str], stderr_text: str) -> None:
    """Append harness memory/redzone diagnostic lines from stderr when present."""
    err_detail = (stderr_text or "").strip()
    if err_detail and any(
        k in err_detail
        for k in (
            "[REDZONE KO]",
            "[LEAK KO]",
            "[DOUBLE FREE KO]",
            "[INVALID FREE KO]",
            "[ARENA OWNERSHIP KO]",
            "[TRACKING EXHAUSTED KO]",
        )
    ):
        trace.append(err_detail)


def evaluate_cpp_exercise(
    subj_dir: Path,
    subject_id: str,
    submit_dir: Path,
    meta: dict,
    trace: list[str],
    oracle_info: dict,
) -> GradeReport:
    """Evaluate a C++ exercise submission against compiled test fixtures."""
    kit_root = Path(__file__).resolve().parent.parent
    expected_files = meta.get("expected_files") or []
    tree_err = _validate_turnin_tree(
        kit_root,
        subject_id,
        submit_dir,
        [str(e) for e in expected_files],
        trace,
        oracle_info,
    )
    if tree_err is not None:
        return tree_err

    for exp in expected_files:
        if not (submit_dir / exp).is_file():
            trace.append(
                f"Missing expected turn-in file: '{exp}'\nNothing turned in\nGrade: 0"
            )
            return GradeReport(
                subject_id,
                False,
                "Nothing turned in",
                f"Missing {exp}",
                "\n".join(trace),
                "",
                oracle_info,
            )
    if expected_files and not any("*" in str(exp) for exp in expected_files):
        extras = _find_extraneous_files(
            submit_dir, subj_dir, [str(e) for e in expected_files]
        )
        if extras:
            return _extraneous_files_report(subject_id, extras, trace, oracle_info)

    cpp_and_hdr_files = [
        submit_dir / exp for exp in expected_files if (submit_dir / exp).is_file()
    ]
    inc_viol = check_forbidden_c_includes(cpp_and_hdr_files, allowed_root=submit_dir)
    if inc_viol:
        trace.extend(inc_viol)
        return GradeReport(
            subject_id,
            False,
            "Cheating (-42)",
            f"Cheating (-42): {inc_viol[0]}",
            "\n".join(trace),
            "",
            oracle_info,
        )

    cxx = shutil.which("c++") or shutil.which("g++") or shutil.which("clang++")
    for exp in expected_files:
        raw_txt = (submit_dir / exp).read_text(encoding="utf-8", errors="replace")
        clean_txt = strip_c_comments_and_strings(raw_txt)
        user_pp = ""
        if cxx and ("##" in clean_txt or "#define" in clean_txt):
            try:
                pp = _run_isolated(
                    [
                        cxx,
                        "-E",
                        "-std=c++98",
                        "-x",
                        "c++",
                        "-I",
                        str(submit_dir),
                        str(submit_dir / exp),
                    ],
                    cwd=submit_dir,
                    timeout=5.0,
                )
                if pp.returncode == 0:
                    user_pp = strip_c_comments_and_strings(
                        extract_user_preprocessed_code(pp.stdout)
                    )
            except (OSError, subprocess.SubprocessError):
                pass
        scan_blob = f"{clean_txt}\n{user_pp}"
        for pattern, msg in (
            (_ASM_KEYWORD_RE, "Inline assembly is strictly forbidden"),
            (
                _FORBIDDEN_ATTR_RE,
                "Constructor/destructor attributes or custom init sections are strictly forbidden",
            ),
            (_CPP_FORBIDDEN_CALL_RE, "Forbidden process/dynamic-loading call detected"),
            (
                re.compile(r"\bswitch\s*\("),
                f"switch statement is forbidden in {subject_id}!",
            ),
        ):
            if pattern.search(scan_blob):
                trace.append(f"{exp}: Cheating (-42): {msg}")
                return GradeReport(
                    subject_id,
                    False,
                    "Cheating (-42)",
                    f"Cheating (-42): {msg}",
                    "\n".join(trace),
                    "",
                    oracle_info,
                )

    if not cxx:
        return GradeReport(
            subject_id,
            False,
            "Configuration Error: No C++ compiler",
            "No C++ compiler",
            "\n".join(trace),
            "",
            oracle_info,
        )

    tests_cfg = _safe_load_yaml(subj_dir / "tests.yml")
    if "__yaml_error__" in tests_cfg:
        return GradeReport(
            subject_id,
            False,
            "Configuration Error: Malformed tests.yml",
            tests_cfg["__yaml_error__"],
            "\n".join(trace),
            "",
            oracle_info,
        )

    with tempfile.TemporaryDirectory(
        prefix="dt_cpp_", dir=str(get_executable_temp_root())
    ) as td:
        work = Path(td)
        for exp in expected_files:
            shutil.copy2(submit_dir / exp, work / exp)
        main_cpp = work / "__dt_main.cpp"
        main_cpp.write_text(
            str(tests_cfg.get("main_cpp") or tests_cfg.get("main_code") or ""),
            encoding="utf-8",
        )
        # Skip sandbox_harness.o and C++ new/delete interposition for signal-driven python_harness daemons to avoid spinlock deadlocks during async termination.
        has_py_harness = any(
            "python_harness" in ft for ft in (tests_cfg.get("fixed_tests") or [])
        )
        cpp_strict_flags = (
            [] if has_py_harness else _get_strict_sandbox_flags(kit_root, work)
        )
        use_cpp_mem = (not has_py_harness) and (
            bool(cpp_strict_flags) or sys.platform.startswith("darwin")
        )
        cpp_mem_inputs: list[str] = []
        if use_cpp_mem:
            (work / "__dt_cpp_mem.cpp").write_text(_CPP_MEM_SHIM_CODE, encoding="utf-8")
            cpp_mem_inputs = ["__dt_cpp_mem.cpp"]
        cpp_srcs = [exp for exp in expected_files if str(exp).endswith(".cpp")] + [
            *cpp_mem_inputs,
            "__dt_main.cpp",
        ]
        cproc = _run_isolated(
            [
                cxx,
                "-Wall",
                "-Wextra",
                "-Werror",
                "-std=c++98",
                *cpp_srcs,
                *cpp_strict_flags,
                "-o",
                "user_exe",
            ],
            cwd=work,
            timeout=10.0,
        )
        if cproc.returncode != 0:
            trace.append(cproc.stderr.strip())
            return GradeReport(
                subject_id,
                False,
                "Does not compile",
                "Does not compile",
                "\n".join(trace),
                "",
                oracle_info,
            )
        (work / "__dt_main.cpp").unlink(missing_ok=True)
        (work / "__dt_cpp_mem.cpp").unlink(missing_ok=True)
        for obj_f in work.glob("*.o"):
            if obj_f.name != "sandbox_harness.o":
                obj_f.unlink(missing_ok=True)
        cpp_leak_env = {
            **os.environ,
            **(
                {"DT_CHECK_LEAKS": "1"}
                if (not has_py_harness and meta.get("check_leaks") is not False)
                else {}
            ),
        }
        if not tests_cfg.get("main_cpp") and tests_cfg.get("fixed_tests"):
            for idx, ft in enumerate(tests_cfg["fixed_tests"], start=1):
                exp_out = (
                    ft.get("stdout")
                    if ft.get("stdout") is not None
                    else (
                        ft.get("expected")
                        if ft.get("expected") is not None
                        else ft.get("expected_stdout")
                    )
                )
                exp_err = (
                    ft.get("stderr")
                    if ft.get("stderr") is not None
                    else ft.get("expected_stderr")
                )
                exp_rc = ft.get("expected_returncode")
                if "python_harness" in ft:
                    h_py = work / f"__dt_harness_{idx}.py"
                    h_py.write_text(str(ft["python_harness"]), encoding="utf-8")
                    hproc = _run_isolated(
                        [sys.executable, str(h_py), str(work / "user_exe")],
                        cwd=work,
                        timeout=5.0,
                    )
                    exp_h = str(ft.get("expected", "OK\n"))
                    if hproc.returncode != 0 or hproc.stdout != exp_h:
                        trace.append(f"Harness failed:\n{hproc.stdout}\n{hproc.stderr}")
                        return GradeReport(
                            subject_id,
                            False,
                            "Diff KO :(",
                            f"Harness failed on Test {idx}",
                            "\n".join(trace),
                            "",
                            oracle_info,
                        )
                    continue
                cmd_args = [str(a) for a in (ft.get("args") or [])]
                try:
                    rproc = _run_isolated(
                        [str(work / "user_exe"), *cmd_args],
                        cwd=work,
                        env=cpp_leak_env,
                        input_data=ft.get("stdin"),
                        timeout=2.0,
                    )
                except subprocess.TimeoutExpired:
                    return GradeReport(
                        subject_id,
                        False,
                        "Timeout",
                        f"Timeout on Test {idx}",
                        "\n".join(trace),
                        "",
                        oracle_info,
                    )
                if rproc.returncode != 0:
                    sig_name, sig_reason, is_fatal = classify_process_exit_status(
                        rproc.returncode, rproc.stderr
                    )
                    if is_fatal:
                        _append_fatal_mem_stderr(trace, rproc.stderr)
                        trace.append(f"Command got killed by a {sig_name}\nGrade: 0")
                        return GradeReport(
                            subject_id,
                            False,
                            sig_name,
                            sig_reason,
                            "\n".join(trace),
                            "",
                            oracle_info,
                        )
                if exp_rc is not None and rproc.returncode != exp_rc:
                    return GradeReport(
                        subject_id,
                        False,
                        f"Non-zero exit code {rproc.returncode}",
                        f"Exit {rproc.returncode}",
                        "\n".join(trace),
                        "",
                        oracle_info,
                    )
                if exp_err is not None and rproc.stderr != exp_err:
                    return GradeReport(
                        subject_id,
                        False,
                        "Diff KO :(",
                        f"Stderr mismatch on Test {idx}",
                        "\n".join(trace),
                        "",
                        oracle_info,
                    )
                if exp_out is not None and rproc.stdout != exp_out:
                    return GradeReport(
                        subject_id,
                        False,
                        "Diff KO :(",
                        f"Stdout mismatch on Test {idx}",
                        "\n".join(trace),
                        "",
                        oracle_info,
                    )
            trace.append(
                "Diff OK :D\n\n= Final grade: 100 ============================================================="
            )
            return GradeReport(
                subject_id, True, "OK :)", "OK :)", "\n".join(trace), "", oracle_info
            )

        try:
            rproc = _run_isolated(
                [str(work / "user_exe")], cwd=work, env=cpp_leak_env, timeout=2.0
            )
        except subprocess.TimeoutExpired:
            return GradeReport(
                subject_id,
                False,
                "Timeout",
                "Timeout",
                "\n".join(trace),
                "",
                oracle_info,
            )
        if len(rproc.stdout) > MAX_OUTPUT_BYTES or len(rproc.stderr) > MAX_OUTPUT_BYTES:
            trunc_out, _ = _truncate_stream(rproc.stdout)
            trace.append(trunc_out)
            trace.append("Output limit exceeded (>64 KB)\nGrade: 0")
            return GradeReport(
                subject_id,
                False,
                "Output limit exceeded (>64 KB)",
                "Output limit exceeded",
                "\n".join(trace),
                "",
                oracle_info,
            )
        exp_out = str(
            tests_cfg.get("expected_stdout")
            if tests_cfg.get("expected_stdout") is not None
            else tests_cfg.get("expected", "")
        )
        if rproc.returncode != 0 or rproc.stdout != exp_out:
            if rproc.returncode != 0:
                sig_name, sig_reason, is_fatal = classify_process_exit_status(
                    rproc.returncode, rproc.stderr
                )
                if is_fatal:
                    _append_fatal_mem_stderr(trace, rproc.stderr)
                    trace.append(f"Command got killed by a {sig_name}\nGrade: 0")
                    return GradeReport(
                        subject_id,
                        False,
                        sig_name,
                        sig_reason,
                        "\n".join(trace),
                        "",
                        oracle_info,
                    )
            trace.append(format_unified_diff(exp_out, rproc.stdout))
            return GradeReport(
                subject_id,
                False,
                "Diff KO :(",
                "Diff KO :(",
                "\n".join(trace),
                "",
                oracle_info,
            )
        user_cpp_srcs = [exp for exp in expected_files if str(exp).endswith(".cpp")]
        for ec_idx, ec in enumerate(tests_cfg.get("extra_cpp_tests") or [], start=1):
            ec_name = str(ec.get("name") or f"extra_{ec_idx}")
            ec_cpp = f"__dt_extra_{ec_idx}.cpp"
            ec_exe = f"user_extra_{ec_idx}"
            (work / ec_cpp).write_text(str(ec.get("main_cpp") or ""), encoding="utf-8")
            ec_mem_inputs: list[str] = []
            if use_cpp_mem:
                (work / "__dt_cpp_mem.cpp").write_text(
                    _CPP_MEM_SHIM_CODE, encoding="utf-8"
                )
                ec_mem_inputs = ["__dt_cpp_mem.cpp"]
            ec_cproc = _run_isolated(
                [
                    cxx,
                    "-Wall",
                    "-Wextra",
                    "-Werror",
                    "-std=c++98",
                    *user_cpp_srcs,
                    *ec_mem_inputs,
                    ec_cpp,
                    *cpp_strict_flags,
                    "-o",
                    ec_exe,
                ],
                cwd=work,
                timeout=10.0,
            )
            if ec_cproc.returncode != 0:
                trace.append(
                    f"[{ec_name}] compilation failed:\n{ec_cproc.stderr.strip()}"
                )
                return GradeReport(
                    subject_id,
                    False,
                    "Does not compile",
                    f"Failed to compile {ec_name}",
                    "\n".join(trace),
                    "",
                    oracle_info,
                )
            (work / ec_cpp).unlink(missing_ok=True)
            (work / "__dt_cpp_mem.cpp").unlink(missing_ok=True)
            for obj_f in work.glob("*.o"):
                if obj_f.name != "sandbox_harness.o":
                    obj_f.unlink(missing_ok=True)
            try:
                ec_rproc = _run_isolated(
                    [str(work / ec_exe)], cwd=work, env=cpp_leak_env, timeout=2.0
                )
            except subprocess.TimeoutExpired:
                return GradeReport(
                    subject_id,
                    False,
                    "Timeout",
                    f"Timeout on {ec_name}",
                    "\n".join(trace),
                    "",
                    oracle_info,
                )
            ec_exp = str(
                ec.get("expected_stdout")
                if ec.get("expected_stdout") is not None
                else ec.get("expected", "")
            )
            if ec_rproc.returncode != 0 or ec_rproc.stdout != ec_exp:
                if ec_rproc.returncode != 0:
                    sig_name, sig_reason, is_fatal = classify_process_exit_status(
                        ec_rproc.returncode, ec_rproc.stderr
                    )
                    if is_fatal:
                        _append_fatal_mem_stderr(trace, ec_rproc.stderr)
                        trace.append(
                            f"[{ec_name}] Command got killed by a {sig_name}\nGrade: 0"
                        )
                        return GradeReport(
                            subject_id,
                            False,
                            sig_name,
                            sig_reason,
                            "\n".join(trace),
                            "",
                            oracle_info,
                        )
                trace.append(
                    f"[{ec_name}]\n" + format_unified_diff(ec_exp, ec_rproc.stdout)
                )
                return GradeReport(
                    subject_id,
                    False,
                    "Diff KO :(",
                    f"Failed on {ec_name}",
                    "\n".join(trace),
                    "",
                    oracle_info,
                )
        for neg_src in tests_cfg.get("must_not_compile") or []:
            (work / "__dt_neg.cpp").write_text(str(neg_src), encoding="utf-8")
            try:
                nproc = subprocess.run(
                    [
                        cxx,
                        "-Wall",
                        "-Wextra",
                        "-Werror",
                        "-std=c++98",
                        "-c",
                        "__dt_neg.cpp",
                        "-o",
                        "__dt_neg.o",
                    ],
                    cwd=work,
                    capture_output=True,
                    text=True,
                    errors="replace",
                    timeout=10.0,
                )
            except subprocess.TimeoutExpired:
                trace.append("Compilation timed out during Coplien check\nGrade: 0")
                return GradeReport(
                    subject_id,
                    False,
                    "Timeout",
                    "Timeout during Coplien check",
                    "\n".join(trace),
                    "",
                    oracle_info,
                )
            if nproc.returncode == 0:
                trace.append(
                    "Coplien / non-copyable check KO: forbidden copy/default construction compiled!"
                )
                return GradeReport(
                    subject_id,
                    False,
                    "Diff KO :(",
                    "Coplien constraint violated",
                    "\n".join(trace),
                    "",
                    oracle_info,
                )
    trace.append(
        "Diff OK :D\n\n= Final grade: 100 ============================================================="
    )
    return GradeReport(
        subject_id, True, "OK :)", "OK :)", "\n".join(trace), "", oracle_info
    )


def evaluate_python_exercise(
    subj_dir: Path,
    subject_id: str,
    submit_dir: Path,
    meta: dict,
    trace: list[str],
    oracle_info: dict,
) -> GradeReport:
    """Evaluate a Python exercise submission against script fixtures."""
    kit_root = Path(__file__).resolve().parent.parent
    expected_files = meta.get("expected_files") or [f"{subject_id}.py"]
    tree_err = _validate_turnin_tree(
        kit_root,
        subject_id,
        submit_dir,
        [str(e) for e in expected_files],
        trace,
        oracle_info,
    )
    if tree_err is not None:
        return tree_err

    for exp in expected_files:
        p = submit_dir / str(exp)
        if not p.is_file():
            trace.append(
                f"Missing expected turn-in file: '{exp}'\nNothing turned in\nGrade: 0"
            )
            return GradeReport(
                subject_id,
                False,
                "Nothing turned in",
                f"Missing {exp}",
                "\n".join(trace),
                "",
                oracle_info,
            )
        if not p.read_text(encoding="utf-8", errors="ignore").strip():
            trace.append(
                f"Empty Python file turned in: '{exp}'\nNothing turned in\nGrade: 0"
            )
            return GradeReport(
                subject_id,
                False,
                "Nothing turned in",
                "Empty Python file",
                "\n".join(trace),
                "",
                oracle_info,
            )

    if expected_files and not any("*" in str(exp) for exp in expected_files):
        extras = _find_extraneous_files(
            submit_dir, subj_dir, [str(e) for e in expected_files]
        )
        if extras:
            return _extraneous_files_report(subject_id, extras, trace, oracle_info)

    py_file = submit_dir / expected_files[0]

    tests_yml_path = subj_dir / "tests.yml"
    tests_cfg = _safe_load_yaml(tests_yml_path) if tests_yml_path.exists() else {}
    if "__yaml_error__" in tests_cfg:
        return GradeReport(
            subject_id,
            False,
            "Configuration Error: Malformed tests.yml",
            tests_cfg["__yaml_error__"],
            "\n".join(trace),
            "",
            oracle_info,
        )
    fixed_tests = (tests_cfg or {}).get("fixed_tests") or []
    if not fixed_tests:
        trace.append(
            "Configuration Error: No test suite defined for Python exercise\nGrade: 0"
        )
        return GradeReport(
            subject_id,
            False,
            "Configuration Error: No test suite defined",
            "No tests defined",
            "\n".join(trace),
            "",
            oracle_info,
        )

    with tempfile.TemporaryDirectory(
        prefix="dt_py_", dir=str(get_executable_temp_root())
    ) as td:
        work = Path(td)
        for exp in expected_files:
            src_py = submit_dir / str(exp)
            if src_py.is_file():
                shutil.copy2(src_py, work / str(exp))
        for idx, ft in enumerate(fixed_tests, start=1):
            trace.append(
                f"\n= Test {idx} ==================================================================="
            )
            if "expr" in ft:
                if not py_file.stem.isidentifier():
                    return GradeReport(
                        subject_id,
                        False,
                        "Runtime error",
                        "Invalid Python module identifier",
                        "\n".join(trace),
                        "",
                        oracle_info,
                    )
                runner = f"import sys\nsys.path.insert(0, '.')\nimport {py_file.stem} as m\nfrom {py_file.stem} import *\nprint({ft['expr']})\n"
                (work / "__dt_run.py").write_text(runner, encoding="utf-8")
                cmd = [sys.executable, "-I", "-B", "__dt_run.py"]
                exp_out = str(
                    ft.get("stdout")
                    if ft.get("stdout") is not None
                    else f"{ft.get('expected', ft.get('return', ''))}\n"
                )
            else:
                args = [str(a) for a in (ft.get("args") or [])]
                cmd = [sys.executable, "-I", "-B", py_file.name, *args]
                exp_out = str(
                    ft.get("stdout")
                    if ft.get("stdout") is not None
                    else ft.get("expected", "")
                )
            try:
                rproc = _run_isolated(
                    cmd, cwd=work, input_data=ft.get("stdin"), timeout=2.0
                )
            except subprocess.TimeoutExpired:
                trace.append(
                    "Command got killed by a Timeout (elapsed > 2.0s)\nGrade: 0"
                )
                return GradeReport(
                    subject_id,
                    False,
                    "Timeout",
                    "Timeout",
                    "\n".join(trace),
                    "",
                    oracle_info,
                )
            if (
                len(rproc.stdout) > MAX_OUTPUT_BYTES
                or len(rproc.stderr) > MAX_OUTPUT_BYTES
            ):
                trunc_out, _ = _truncate_stream(rproc.stdout)
                trace.append(trunc_out)
                trace.append("Output limit exceeded (>64 KB)\nGrade: 0")
                return GradeReport(
                    subject_id,
                    False,
                    "Output limit exceeded (>64 KB)",
                    "Output limit exceeded",
                    "\n".join(trace),
                    "",
                    oracle_info,
                )
            if rproc.returncode != 0:
                trunc_err, _ = _truncate_stream(rproc.stderr.strip())
                trace.append(f"Runtime error:\n{trunc_err}\nGrade: 0")
                return GradeReport(
                    subject_id,
                    False,
                    "Runtime error",
                    "Runtime error",
                    "\n".join(trace),
                    "",
                    oracle_info,
                )
            if rproc.stdout != exp_out:
                trace.append(
                    format_unified_diff(
                        exp_out,
                        rproc.stdout,
                        f"test{idx}.output",
                        f"user_output_test{idx}",
                    )
                )
                trace.append("\nDiff KO :(\nGrade: 0")
                return GradeReport(
                    subject_id,
                    False,
                    "Diff KO :(",
                    "Diff KO :(",
                    "\n".join(trace),
                    "",
                    oracle_info,
                )
            trace.append("Diff OK :D")

    trace.append(
        "\n= Final grade: 100 ============================================================="
    )
    return GradeReport(
        subject_id, True, "OK :)", "OK :)", "\n".join(trace), "", oracle_info
    )


_SUBJECT_RESOLVE_CACHE: dict[tuple[str, str, bool], tuple[Path, str]] = {}
_PISCINE_SLUG_INDEX: dict[str, dict[str, tuple[Path, str]]] = {}
_META_ID_INDEX: dict[str, dict[str, tuple[Path, str]]] = {}


def _is_within_subjects_root(cand: Path, subjects_root: Path) -> bool:
    try:
        if not cand.exists():
            return False
        cand_res = cand.resolve()
        root_res = subjects_root.resolve()
        return str(cand_res).startswith(str(root_res) + os.sep)
    except OSError:
        return False


def _populate_subject_indices(
    kit_root: Path,
) -> tuple[dict[str, tuple[Path, str]], dict[str, tuple[Path, str]]]:
    subjects_root = kit_root / "subjects"
    piscine_idx: dict[str, tuple[Path, str]] = {}
    piscine_root = subjects_root / "piscine"
    if piscine_root.is_dir():
        for mod_d in sorted(piscine_root.iterdir()):
            if not mod_d.is_dir():
                continue
            for ex_d in sorted(mod_d.iterdir()):
                if not ex_d.is_dir() or not _is_within_subjects_root(
                    ex_d, subjects_root
                ):
                    continue
                piscine_idx.setdefault(ex_d.name, (ex_d, ex_d.name))
                if "_" in ex_d.name:
                    piscine_idx.setdefault(
                        ex_d.name.split("_", 1)[1], (ex_d, ex_d.name)
                    )
                if ex_d.name.endswith(".sh"):
                    piscine_idx.setdefault(ex_d.name[:-3], (ex_d, ex_d.name))
    id_idx: dict[str, tuple[Path, str]] = {}
    for sub_root in (subjects_root / "exams", subjects_root / "piscine"):
        if not sub_root.exists():
            continue
        for mp in sub_root.rglob("meta.yml"):
            if not _is_within_subjects_root(mp.parent, subjects_root):
                continue
            mdata = _safe_load_yaml(mp)
            for k_field in ("id", "exercise_name"):
                val = mdata.get(k_field)
                if isinstance(val, str) and val and val not in id_idx:
                    id_idx[val] = (mp.parent, mp.parent.name)
    root_key = str(kit_root.resolve())
    _PISCINE_SLUG_INDEX[root_key] = piscine_idx
    _META_ID_INDEX[root_key] = id_idx
    return piscine_idx, id_idx


def resolve_subject_dir(
    kit_root: Path, subject_id: str, *, is_exam: bool = False
) -> tuple[Path, str]:
    """Resolve plain or pool-namespaced subject IDs safely inside kit_root/subjects with dynamic cache invalidation (FIX-SP-004, OPT-SP-004)."""
    if "\x00" in subject_id or len(subject_id) > 128:
        raise FileNotFoundError(f"Invalid subject identifier: {subject_id[:64]!r}")
    norm_id = subject_id.strip().strip("/")
    if ":" in norm_id:
        norm_id = norm_id.replace(":", "/")
    raw_parts = [p for p in re.split(r"[/\\]+", norm_id) if p]
    if ".." in raw_parts or "." in raw_parts:
        raise FileNotFoundError(
            f"Path traversal forbidden in subject identifier: {subject_id!r}"
        )

    subjects_root = kit_root / "subjects"
    root_key = str(kit_root.resolve())
    cache_key = (root_key, norm_id, is_exam)
    cached = _SUBJECT_RESOLVE_CACHE.get(cache_key)
    if cached is not None:
        if _is_within_subjects_root(cached[0], subjects_root):
            return cached
        _SUBJECT_RESOLVE_CACHE.pop(cache_key, None)

    if "/" in norm_id:
        parts = raw_parts
        candidates = []
        if len(parts) == 2:
            if parts[0] == "exams":
                candidates.append(subjects_root / "exams" / parts[1])
            else:
                candidates.append(subjects_root / "piscine" / parts[0] / parts[1])
                candidates.append(
                    subjects_root / "piscine" / parts[0] / f"{parts[0]}_{parts[1]}"
                )
                candidates.append(
                    subjects_root / "piscine" / parts[0] / f"{parts[1]}.sh"
                )
        elif len(parts) >= 3 and parts[0] in ("piscine", "exams"):
            candidates.append(subjects_root / Path(*parts))
        candidates.append(subjects_root / Path(*parts))
        for c in candidates:
            if _is_within_subjects_root(c, subjects_root):
                _SUBJECT_RESOLVE_CACHE[cache_key] = (c, c.name)
                return c, c.name
        norm_id = parts[-1]

    subj_dir = subjects_root / "exams" / norm_id
    if is_exam and _is_within_subjects_root(subj_dir, subjects_root):
        _SUBJECT_RESOLVE_CACHE[cache_key] = (subj_dir, subj_dir.name)
        return subj_dir, subj_dir.name

    piscine_idx = _PISCINE_SLUG_INDEX.get(root_key)
    id_idx = _META_ID_INDEX.get(root_key)
    if piscine_idx is None or id_idx is None:
        piscine_idx, id_idx = _populate_subject_indices(kit_root)

    match_pair = piscine_idx.get(norm_id)
    if match_pair and not _is_within_subjects_root(match_pair[0], subjects_root):
        piscine_idx, id_idx = _populate_subject_indices(kit_root)
        match_pair = piscine_idx.get(norm_id)

    if match_pair and not is_exam:
        _SUBJECT_RESOLVE_CACHE[cache_key] = match_pair
        return match_pair
    if _is_within_subjects_root(subj_dir, subjects_root):
        _SUBJECT_RESOLVE_CACHE[cache_key] = (subj_dir, subj_dir.name)
        return subj_dir, subj_dir.name
    if match_pair:
        _SUBJECT_RESOLVE_CACHE[cache_key] = match_pair
        return match_pair

    if norm_id in id_idx and _is_within_subjects_root(
        id_idx[norm_id][0], subjects_root
    ):
        _SUBJECT_RESOLVE_CACHE[cache_key] = id_idx[norm_id]
        return id_idx[norm_id]

    # Check if a new directory was added dynamically under subjects/exams or subjects/piscine
    if any((subjects_root / "piscine").glob(f"*{norm_id}*")):
        piscine_idx, id_idx = _populate_subject_indices(kit_root)
        if norm_id in piscine_idx:
            _SUBJECT_RESOLVE_CACHE[cache_key] = piscine_idx[norm_id]
            return piscine_idx[norm_id]
        if norm_id in id_idx:
            _SUBJECT_RESOLVE_CACHE[cache_key] = id_idx[norm_id]
            return id_idx[norm_id]

    raise FileNotFoundError(f"Unknown subject: {subject_id}")


_SANDBOX_HARNESS_OBJ_CACHE: dict[str, tuple[Path, str]] = {}
_WRAP_LINK_FLAGS = (
    "-Wl,--wrap=malloc",
    "-Wl,--wrap=calloc",
    "-Wl,--wrap=realloc",
    "-Wl,--wrap=reallocarray",
    "-Wl,--wrap=strdup",
    "-Wl,--wrap=strndup",
    "-Wl,--wrap=free",
    "-Wl,--wrap=read",
    "-Wl,--wrap=exit",
    "-Wl,--wrap=_exit",
    "-Wl,--wrap=_Exit",
)


_HARNESS_OBJ_CACHE_LOCK = threading.Lock()
_HARNESS_CACHE_LOCK = _HARNESS_OBJ_CACHE_LOCK
_DARWIN_HARNESS_DYLIB_CACHE: dict[str, tuple[Path, str]] = {}
_LINUX_SUBREAPER_CACHE: dict[str, tuple[Path, str]] = {}
_GRADER_TLS = threading.local()


def _ensure_linux_subreaper(kit_root: Path) -> Path | None:
    """Compile and cache the Linux PID-namespace/subreaper supervisor binary."""
    if not sys.platform.startswith("linux"):
        return None
    sub_src = kit_root / "deepthought/dt_subreaper.c"
    if not sub_src.exists():
        return None
    _, uname_s, gcc_v, _ = _cached_host_and_compiler_info()
    h = hashlib.sha256(sub_src.read_bytes())
    h.update(f"linux-subreaper|{uname_s}|{gcc_v}".encode())
    digest = h.hexdigest()[:20]

    cache_dir = get_executable_temp_root(kit_root) / ".dt_harness_obj_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    cached_bin = cache_dir / f"dt_subreaper_{digest}"
    entry = _LINUX_SUBREAPER_CACHE.get(digest)
    if (
        entry is None
        or not cached_bin.is_file()
        or hashlib.sha256(cached_bin.read_bytes()).hexdigest() != entry[1]
    ):
        with _HARNESS_OBJ_CACHE_LOCK:
            entry = _LINUX_SUBREAPER_CACHE.get(digest)
            if (
                entry is None
                or not cached_bin.is_file()
                or hashlib.sha256(cached_bin.read_bytes()).hexdigest() != entry[1]
            ):
                tmp_bin = (
                    cache_dir
                    / f"dt_subreaper_{digest}_{os.getpid()}_{threading.get_ident()}"
                )
                c_cmd = [
                    "cc",
                    "-Wall",
                    "-Wextra",
                    "-Werror",
                    "-O2",
                    str(sub_src),
                    "-o",
                    str(tmp_bin),
                ]
                res = subprocess.run(c_cmd, capture_output=True, text=True)
                if res.returncode == 0 and tmp_bin.is_file():
                    os.chmod(tmp_bin, 0o755)
                    sha = hashlib.sha256(tmp_bin.read_bytes()).hexdigest()
                    tmp_bin.replace(cached_bin)
                    _LINUX_SUBREAPER_CACHE[digest] = (cached_bin, sha)
                elif tmp_bin.is_file():
                    tmp_bin.unlink(missing_ok=True)
    return cached_bin if cached_bin.is_file() else None


def _ensure_darwin_sandbox_dylib(kit_root: Path) -> Path | None:
    """Compile and cache the Mach-O DYLD_INSERT_LIBRARIES interpose harness on macOS."""
    if not sys.platform.startswith("darwin"):
        return None
    harness_src = kit_root / "deepthought/sandbox_harness.c"
    if not harness_src.exists():
        return None
    dep_files = [
        harness_src,
        kit_root / "trusted_harness/dt_arena.c",
        kit_root / "trusted_harness/dt_arena.h",
        kit_root / "third_party/tsoding_arena/arena.h",
    ]
    h = hashlib.sha256()
    for df in dep_files:
        if df.is_file():
            h.update(df.read_bytes())
    _, uname_s, gcc_v, _ = _cached_host_and_compiler_info()
    h.update(
        f"darwin|{uname_s}|{gcc_v}|-DDT_WRAP_MALLOC|-DDT_DARWIN_INTERPOSE".encode()
    )
    digest = h.hexdigest()[:20]

    cache_dir = get_executable_temp_root(kit_root) / ".dt_harness_obj_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    cached_dylib = cache_dir / f"libsandbox_harness_{digest}.dylib"
    entry = _DARWIN_HARNESS_DYLIB_CACHE.get(digest)
    if (
        entry is None
        or not cached_dylib.is_file()
        or hashlib.sha256(cached_dylib.read_bytes()).hexdigest() != entry[1]
    ):
        with _HARNESS_OBJ_CACHE_LOCK:
            entry = _DARWIN_HARNESS_DYLIB_CACHE.get(digest)
            if (
                entry is None
                or not cached_dylib.is_file()
                or hashlib.sha256(cached_dylib.read_bytes()).hexdigest() != entry[1]
            ):
                tmp_dylib = (
                    cache_dir
                    / f"libsandbox_harness_{digest}_{os.getpid()}_{threading.get_ident()}.dylib"
                )
                c_cmd = [
                    "cc",
                    "-dynamiclib",
                    "-O2",
                    f"-I{kit_root / 'trusted_harness'}",
                    f"-I{kit_root / 'third_party/tsoding_arena'}",
                    "-DDT_WRAP_MALLOC",
                    "-DDT_DARWIN_INTERPOSE",
                    str(harness_src),
                    "-o",
                    str(tmp_dylib),
                ]
                res = subprocess.run(c_cmd, capture_output=True, text=True)
                if res.returncode == 0 and tmp_dylib.is_file():
                    sha = hashlib.sha256(tmp_dylib.read_bytes()).hexdigest()
                    tmp_dylib.replace(cached_dylib)
                    _DARWIN_HARNESS_DYLIB_CACHE[digest] = (cached_dylib, sha)
                elif tmp_dylib.is_file():
                    tmp_dylib.unlink(missing_ok=True)
    return cached_dylib if cached_dylib.is_file() else None


def _get_strict_sandbox_flags(kit_root: Path, work: Path) -> list[str]:
    """Return linker/compiler flags for strict mode, using a content-addressed precompiled sandbox_harness.o cache keyed by source, headers, compiler version, arch, and flags (OPT-SP-001)."""
    # Apple's ld64 does not support GNU ld's --wrap=symbol flags.
    if sys.platform.startswith("darwin"):
        return []
    harness_src = kit_root / "deepthought/sandbox_harness.c"
    if not harness_src.exists():
        return []
    dep_files = [
        harness_src,
        kit_root / "trusted_harness/dt_arena.c",
        kit_root / "trusted_harness/dt_arena.h",
        kit_root / "third_party/tsoding_arena/arena.h",
    ]
    h = hashlib.sha256()
    for df in dep_files:
        if df.is_file():
            h.update(df.read_bytes())
    _, uname_s, gcc_v, _ = _cached_host_and_compiler_info()
    h.update(
        f"{uname_s}|{gcc_v}|{' '.join(FLAGS_COMPILE_SAFE)}|{' '.join(_WRAP_LINK_FLAGS)}|-DDT_WRAP_MALLOC".encode()
    )
    digest = h.hexdigest()[:20]

    cache_dir = get_executable_temp_root(kit_root) / ".dt_harness_obj_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    cached_obj = cache_dir / f"sandbox_harness_{digest}.o"

    entry = _SANDBOX_HARNESS_OBJ_CACHE.get(digest)
    if (
        entry is None
        or not cached_obj.is_file()
        or hashlib.sha256(cached_obj.read_bytes()).hexdigest() != entry[1]
    ):
        with _HARNESS_OBJ_CACHE_LOCK:
            entry = _SANDBOX_HARNESS_OBJ_CACHE.get(digest)
            if (
                entry is None
                or not cached_obj.is_file()
                or hashlib.sha256(cached_obj.read_bytes()).hexdigest() != entry[1]
            ):
                tmp_obj = (
                    cache_dir
                    / f"sandbox_harness_{digest}_{os.getpid()}_{threading.get_ident()}_{time.time_ns()}.o"
                )
                c_cmd = [
                    "cc",
                    *FLAGS_COMPILE_SAFE,
                    f"-I{kit_root / 'trusted_harness'}",
                    f"-I{kit_root / 'third_party/tsoding_arena'}",
                    "-DDT_WRAP_MALLOC",
                    "-c",
                    str(harness_src),
                    "-o",
                    str(tmp_obj),
                ]
                res = subprocess.run(c_cmd, capture_output=True, text=True)
                if res.returncode == 0 and tmp_obj.is_file():
                    obj_sha = hashlib.sha256(tmp_obj.read_bytes()).hexdigest()
                    tmp_obj.replace(cached_obj)
                    _SANDBOX_HARNESS_OBJ_CACHE[digest] = (cached_obj, obj_sha)
                elif tmp_obj.is_file():
                    tmp_obj.unlink(missing_ok=True)

    if cached_obj.is_file():
        shutil.copy2(cached_obj, work / "sandbox_harness.o")
        harness_input = "sandbox_harness.o"
    else:
        shutil.copy2(harness_src, work / "sandbox_harness.c")
        harness_input = "sandbox_harness.c"

    return [
        harness_input,
        f"-I{kit_root / 'trusted_harness'}",
        f"-I{kit_root / 'third_party/tsoding_arena'}",
        "-DDT_WRAP_MALLOC",
        *_WRAP_LINK_FLAGS,
    ]


_RUSH00_VARIANTS: dict[str, tuple[str, str, str, str, str, str, str, str, str]] = {
    "rush00": ("o", "-", "o", "|", " ", "|", "o", "-", "o"),
    "rush01": ("/", "*", "\\", "*", " ", "*", "\\", "*", "/"),
    "rush02": ("A", "B", "A", "B", " ", "B", "C", "B", "C"),
    "rush03": ("A", "B", "C", "B", " ", "B", "A", "B", "C"),
    "rush04": ("A", "B", "C", "B", " ", "B", "C", "B", "A"),
}


def render_rush00_expected(variant: str, x: int, y: int) -> str:
    """Render expected Rush 00 output for rush00..rush04 in O(x * y) time."""
    if x <= 0 or y <= 0:
        return ""
    tl, tm, tr, ml, mm, mr, bl, bm, br = _RUSH00_VARIANTS.get(
        variant, _RUSH00_VARIANTS["rush00"]
    )
    lines: list[str] = []
    for row in range(y):
        if row == 0:
            lch, mch, rch = tl, tm, tr
        elif row == y - 1:
            lch, mch, rch = bl, bm, br
        else:
            lch, mch, rch = ml, mm, mr
        if x == 1:
            lines.append(lch)
        else:
            lines.append(f"{lch}{mch * (x - 2)}{rch}")
    return "\n".join(lines) + "\n"


def _detect_rush00_variant(submit_dir: Path) -> str:
    """Determine which Rush 00 variant (rush00..rush04) a submission implements."""
    forced = os.environ.get("DT_RUSH00_VARIANT", "").strip().lower()
    if forced in _RUSH00_VARIANTS:
        return forced
    if submit_dir.exists():
        for v in ("rush04", "rush03", "rush02", "rush01", "rush00"):
            if (submit_dir / f"{v}.c").is_file():
                return v
    return "rush00"


def _find_extraneous_files(
    submit_dir: Path,
    subj_dir: Path,
    expected_files: list[str],
) -> list[str]:
    """Return sorted relative paths of disallowed leftover files in an explicit turn-in dir."""
    exact_rels = {
        str(Path(exp))
        for exp in expected_files
        if not any(ch in str(exp) for ch in "*?[")
    }
    glob_pats = [
        str(Path(exp)) for exp in expected_files if any(ch in str(exp) for ch in "*?[")
    ]
    subj_hdrs = {hf.name for hf in subj_dir.glob("*.h")}
    extras: list[str] = []
    for p in sorted(submit_dir.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(submit_dir)
        if ".git" in rel.parts:
            continue
        if any(part.startswith(".") for part in rel.parts) and not is_junk_dotfile(
            p.name
        ):
            continue
        if p.suffix == ".o":
            continue
        rel_str = str(rel)
        if rel_str in exact_rels or p.name in subj_hdrs:
            continue
        if any(
            fnmatch.fnmatch(rel_str, pat) or fnmatch.fnmatch(p.name, pat)
            for pat in glob_pats
        ):
            continue
        extras.append(rel_str)
    return extras


def _extraneous_files_report(
    subject_id: str,
    extras: list[str],
    trace: list[str],
    oracle_info: dict,
) -> GradeReport:
    """Build a uniform Moulinette GradeReport for leftover/extraneous turn-in files."""
    trace.append(
        f"Extraneous file(s) detected in turn-in directory: {', '.join(extras)}"
    )
    trace.append("Nothing extra allowed in turn-in directory\nGrade: 0")
    return GradeReport(
        subject_id,
        False,
        "Extraneous file(s) in turn-in directory",
        f"Extraneous file(s): {', '.join(extras)}",
        "\n".join(trace),
        "Remove leftover main.c, test scripts, or compiled binaries before pushing.",
        oracle_info,
    )


def _append_c_func_case_header(
    trace: list[str],
    idx: int,
    helpful_label: str,
    hidden_cmd: str,
    *,
    reveal_tests: bool,
) -> None:
    """Append a C-function test header matching either Real-42 hidden or helpful trace mode."""
    if reveal_tests:
        trace.append(f"\n= {helpful_label} " + "=" * max(5, 76 - len(helpful_label)))
    else:
        trace.append(f"\n= Test {idx} " + "=" * max(5, 72 - len(str(idx))))
        trace.append(f"$> {hidden_cmd}")


def _c_func_diff_ko_report(
    subject_id: str,
    idx: int,
    reason: str,
    exp_out: str,
    got_out: str,
    exp_name: str,
    user_name: str,
    last_cmd_helpful: str,
    trace: list[str],
    oracle_info: dict,
    *,
    reveal_tests: bool,
    why: str = "",
) -> GradeReport:
    """Emit a C-function Diff KO report, hiding unified diff and expectations unless reveal_tests."""
    if reveal_tests:
        trace.append(format_unified_diff(exp_out, got_out, exp_name, user_name))
        trace.append("\nDiff KO :(\nGrade: 0")
        return GradeReport(
            subject_id,
            False,
            "Diff KO :(",
            reason,
            "\n".join(trace),
            why,
            oracle_info,
            last_cmd=last_cmd_helpful,
            expected_cat_e=_to_cat_e(exp_out),
            actual_cat_e=_to_cat_e(got_out),
        )
    trace.append("\nDiff KO :(\nGrade: 0")
    return GradeReport(
        subject_id,
        False,
        "Diff KO :(",
        f"Failed on Test {idx}",
        "\n".join(trace),
        why,
        oracle_info,
        last_cmd="",
        expected_cat_e="",
        actual_cat_e="",
    )


def _grade_subject_inner(
    kit_root: Path,
    subject_id: str,
    submit_dir: Path,
    *,
    is_exam: bool = False,
    strict: bool = False,
    enforce_norm: bool | None = None,
    subj_dir_override: Path | None = None,
    git_log_text: str = "",
    reveal_tests: bool = False,
) -> GradeReport:
    kit_root = Path(kit_root).resolve()
    submit_dir = Path(submit_dir).resolve()
    if subj_dir_override is not None and subj_dir_override.exists():
        subj_dir = subj_dir_override.resolve()
        subject_id = subj_dir.name
    else:
        subj_dir, subject_id = resolve_subject_dir(
            kit_root, subject_id, is_exam=is_exam
        )

    meta_path = subj_dir / "meta.yml"
    if meta_path.exists():
        meta = _safe_load_yaml(meta_path)
        if "__yaml_error__" in meta:
            return GradeReport(
                subject_id,
                False,
                "Configuration Error: Malformed meta.yml",
                meta["__yaml_error__"],
                f"Configuration Error: Malformed meta.yml:\n{meta['__yaml_error__']}",
            )
    else:
        meta = {
            "id": subject_id,
            "type": "c_program",
            "expected_files": [f"{subject_id}.c"],
            "allowed_functions": ["write", "malloc", "free"],
            "norminette": not is_exam,
        }
    oracle_info = meta.get("golden_oracle", {}) or {}
    if isinstance(oracle_info, str):
        oracle_info = {"golden_code": oracle_info}
    expected_files = meta.get("expected_files", [f"{subject_id}.c"])

    if "__quota_exceeded_vogsphere__" in submit_dir.parts:
        trace = [
            build_deepthought_header(
                subject_id,
                submit_dir,
                expected_files,
                git_repo=None,
                git_log_text=git_log_text,
            )
        ]
        trace.append("FATAL: Vogsphere repository exceeds the 100 MB disk quota limit!")
        trace.append("Repository exceeds 100 MB Vogsphere disk quota\nGrade: 0")
        return GradeReport(
            subject_id,
            False,
            "Vogsphere quota exceeded (>100 MB)",
            "Repository exceeds 100 MB Vogsphere disk quota",
            "\n".join(trace),
            "",
            oracle_info,
        )

    if not submit_dir.exists():
        trace = [
            build_deepthought_header(
                subject_id,
                submit_dir,
                expected_files,
                git_repo=None,
                git_log_text=git_log_text,
            )
        ]
        trace.append(f"$> ls -la {subject_id}")
        trace.append(f"ls: {subject_id}: No such file or directory")
        trace.append("Nothing turned in\nGrade: 0")
        return GradeReport(
            subject_id,
            False,
            "Nothing turned in",
            "Nothing turned in",
            "\n".join(trace),
            "",
            oracle_info,
        )

    collected = sorted(
        p.name for p in submit_dir.iterdir() if not p.name.startswith(".")
    )
    trace = [
        build_deepthought_header(
            subject_id,
            submit_dir,
            expected_files,
            git_repo=None,
            git_log_text=git_log_text,
        )
    ]
    if not collected:
        trace.append(f"$> ls -la {subject_id}")
        trace.append(f"ls: {subject_id}: No such file or directory")
        trace.append("Nothing turned in\nGrade: 0")
        return GradeReport(
            subject_id,
            False,
            "Nothing turned in",
            "Nothing turned in",
            "\n".join(trace),
            "",
            oracle_info,
        )

    stype = str(meta.get("type", "c_program")).lower()

    # --- Route 1: Shell Exercises ---
    # Official 42 Moulinette executes Piscine shell scripts directly with /bin/sh rather than
    # applying Sh-Norm unless the caller explicitly requests norm checking (`--norm`).
    if stype in {"shell", "shell_script", "shell_file"}:
        run_sh_norm = (
            (enforce_norm is True)
            or (enforce_norm is None and bool(meta.get("shnorm", False)))
        ) and stype != "shell_file"
        if run_sh_norm:
            ok_norm, norm_log = run_norminette_check(
                kit_root, [submit_dir / f for f in collected], is_shell=True
            )
            trace.append(norm_log)
            if not ok_norm:
                trace.append(
                    "\n= Final grade: 0 (Sh-Norm error) ==============================================="
                )
                return GradeReport(
                    subject_id,
                    False,
                    "Norme error",
                    "Sh-Norm v4.2 violation",
                    "\n".join(trace),
                    "",
                    oracle_info,
                )
        sh_res = evaluate_shell_exercise(
            kit_root, subject_id, submit_dir, meta, strict=strict, subj_dir=subj_dir
        )
        trace.extend(sh_res.trace_lines)
        if sh_res.trap_hint:
            trace.append(f"\n[Moulinette Diagnostic]: {sh_res.trap_hint}")
        trace.append(
            f"\n= Final grade: {'100 (OK :)' if sh_res.ok else f'0 ({sh_res.reason})'} ==========================================="
        )
        return GradeReport(
            subject_id,
            sh_res.ok,
            sh_res.reason,
            sh_res.reason,
            "\n".join(trace),
            sh_res.trap_hint,
            oracle_info,
        )

    # --- Route 2: C Header Exercises (C 08) ---
    if stype == "c_header" or (
        expected_files and all(str(f).endswith(".h") for f in expected_files)
    ):
        hdr_files = [
            submit_dir / f for f in expected_files if (submit_dir / f).exists()
        ]
        bad_inc = check_forbidden_c_includes(hdr_files, allowed_root=submit_dir)
        if bad_inc:
            trace.extend(bad_inc)
            trace.append(
                ">>>>>>>>>> FAILURE: Cheat detected (forbidden header include) <<<<<<<<<<"
            )
            return GradeReport(
                subject_id,
                False,
                "Cheating (-42)",
                bad_inc[0],
                "\n".join(trace),
                "",
                oracle_info,
            )
        if (enforce_norm is True) or (
            enforce_norm is None and not is_exam and meta.get("norminette", True)
        ):
            ok_n, n_log = run_norminette_check(
                kit_root, hdr_files, rule=norminette_rule_for(meta)
            )
            trace.append(n_log)
            if not ok_n:
                return GradeReport(
                    subject_id,
                    False,
                    "Norme error",
                    "Norme error",
                    "\n".join(trace),
                    "",
                    oracle_info,
                )
        ok_h, status_h = evaluate_c_header(subject_id, submit_dir, meta, trace)
        return GradeReport(
            subject_id, ok_h, status_h, status_h, "\n".join(trace), "", oracle_info
        )

    # --- Route 3: Makefile Exercises (C 09 ex01) ---
    if stype == "makefile":
        dummy_srcs = {
            "includes/ft.h": "#ifndef FT_H\n# define FT_H\nvoid ft_putchar(char c);\nvoid ft_swap(int *a, int *b);\nvoid ft_putstr(char *str);\nint ft_strlen(char *str);\nint ft_strcmp(char *s1, char *s2);\n#endif\n",
            "srcs/ft_putchar.c": "#include <unistd.h>\nvoid ft_putchar(char c){write(1,&c,1);}\n",
            "srcs/ft_swap.c": "void ft_swap(int *a, int *b){int t=*a;*a=*b;*b=t;}\n",
            "srcs/ft_putstr.c": "#include <unistd.h>\nvoid ft_putstr(char *s){while(*s)write(1,s++,1);}\n",
            "srcs/ft_strlen.c": "int ft_strlen(char *s){int i=0;while(s[i])i++;return i;}\n",
            "srcs/ft_strcmp.c": "int ft_strcmp(char *a,char *b){while(*a&&*a==*b){a++;b++;}return (unsigned char)*a-(unsigned char)*b;}\n",
        }
        with tempfile.TemporaryDirectory(
            prefix="dt_mk_", dir=str(get_executable_temp_root())
        ) as td:
            work = Path(td)
            for item in submit_dir.iterdir():
                if item.is_file():
                    shutil.copy2(item, work / item.name)
            mk_res = audit_makefile(
                work, expected_binary_or_lib="libft.a", sources_to_create=dummy_srcs
            )
            trace.extend(mk_res.steps_log)
            if not mk_res.ok:
                trace.append(f"\nMakefile KO: {mk_res.reason}\nGrade: 0")
                return GradeReport(
                    subject_id,
                    False,
                    mk_res.reason,
                    mk_res.reason,
                    "\n".join(trace),
                    "",
                    oracle_info,
                )
            trace.append("\nMakefile lifecycle & No-Relinking check: OK :D\nGrade: 100")
            return GradeReport(
                subject_id, True, "OK :)", "OK :)", "\n".join(trace), "", oracle_info
            )

    # --- Route 3.2: Shell Library Creator (C 09 ex00: libft_creator.sh) ---
    if (
        stype == "shell_lib"
        or "libft_creator.sh" in expected_files
        or subject_id == "c09_libft"
    ):
        for exp in expected_files:
            if not (submit_dir / exp).exists():
                trace.append(
                    f"Missing expected turn-in file: '{exp}'\nNothing turned in\nGrade: 0"
                )
                return GradeReport(
                    subject_id,
                    False,
                    "Nothing turned in",
                    f"Missing {exp}",
                    "\n".join(trace),
                    "",
                    oracle_info,
                )
        with tempfile.TemporaryDirectory(
            prefix="dt_shlib_", dir=str(get_executable_temp_root())
        ) as td:
            work = Path(td)
            for item in submit_dir.iterdir():
                if item.is_file():
                    shutil.copy2(item, work / item.name)
            trace.append("$> /bin/sh libft_creator.sh")
            sproc = subprocess.run(
                ["/bin/sh", "libft_creator.sh"],
                cwd=work,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=10,
            )
            if sproc.returncode != 0 or not (work / "libft.a").exists():
                trace.append(
                    sproc.stderr.strip()
                    or "libft.a was not created by libft_creator.sh"
                )
                trace.append("\nLibrary creation KO :(\nGrade: 0")
                return GradeReport(
                    subject_id,
                    False,
                    "Does not compile",
                    "libft.a not created",
                    "\n".join(trace),
                    "",
                    oracle_info,
                )
            lib_sym = verify_binary_symbols(
                work / "libft.a", meta.get("allowed_functions")
            )
            if not lib_sym.ok:
                if lib_sym.raw_nm_output:
                    trace.append(lib_sym.raw_nm_output)
                status_sym = (
                    lib_sym.reason
                    if lib_sym.reason.startswith("Configuration Error")
                    else "Cheating (-42)"
                )
                trace.append(
                    f"\n>>>>>>>>>> FAILURE: Cheat detected (forbidden function) <<<<<<<<<<\n{lib_sym.reason}\nGrade: -42"
                )
                return GradeReport(
                    subject_id,
                    False,
                    status_sym,
                    lib_sym.reason,
                    "\n".join(trace),
                    "",
                    oracle_info,
                )
            test_main = work / "__dt_lib_main.c"
            test_main.write_text(
                "#include <stdio.h>\n"
                "void ft_putchar(char c);\n"
                "void ft_swap(int *a, int *b);\n"
                "void ft_putstr(char *str);\n"
                "int ft_strlen(char *str);\n"
                "int ft_strcmp(char *s1, char *s2);\n"
                "int main(void) {\n"
                "    int a = 21, b = 42;\n"
                "    ft_swap(&a, &b);\n"
                "    ft_putchar('X');\n"
                "    fflush(stdout);\n"
                '    ft_putstr("1337");\n'
                "    fflush(stdout);\n"
                '    printf(":%d:%d:%d\\n", a, ft_strlen("hello"), ft_strcmp("abc", "abd") < 0);\n'
                "    return 0;\n"
                "}\n",
                encoding="utf-8",
            )
            lproc = subprocess.run(
                [
                    "cc",
                    *FLAGS_COMPILE_SAFE,
                    "__dt_lib_main.c",
                    "libft.a",
                    "-o",
                    "user_exe",
                ],
                cwd=work,
                capture_output=True,
                text=True,
                errors="replace",
            )
            if lproc.returncode != 0:
                trace.append(lproc.stderr.strip())
                return GradeReport(
                    subject_id,
                    False,
                    "Does not compile",
                    "Failed to link against libft.a",
                    "\n".join(trace),
                    "",
                    oracle_info,
                )
            rproc = _run_isolated([str(work / "user_exe")], cwd=work, timeout=2.0)
            exp_out = "X1337:42:5:1\n"
            if rproc.stdout != exp_out:
                trace.append(
                    format_unified_diff(exp_out, rproc.stdout, "expected", "got")
                )
                return GradeReport(
                    subject_id,
                    False,
                    "Diff KO :(",
                    "Diff KO :(",
                    "\n".join(trace),
                    "",
                    oracle_info,
                )
            trace.append(
                "Diff OK :D\n\n= Final grade: 100 ============================================================="
            )
            return GradeReport(
                subject_id, True, "OK :)", "OK :)", "\n".join(trace), "", oracle_info
            )

    # --- Route 3.4: C++ Exercises (cpp_module00..02) ---
    if (
        stype == "cpp"
        or meta.get("language") == "cpp"
        or any(str(f).endswith(".cpp") for f in expected_files)
    ):
        return evaluate_cpp_exercise(
            subj_dir, subject_id, submit_dir, meta, trace, oracle_info
        )

    # --- Route 3.5: Python Exercises ---
    if stype == "python":
        return evaluate_python_exercise(
            subj_dir, subject_id, submit_dir, meta, trace, oracle_info
        )

    # --- Route 4: C Function, C Program & Project Exercises ---
    rush00_variant = (
        _detect_rush00_variant(submit_dir) if subject_id == "rush00" else "rush00"
    )
    if subject_id == "rush00":
        expected_files = ["main.c", "ft_putchar.c", f"{rush00_variant}.c"]
    tree_err = _validate_turnin_tree(
        kit_root,
        subject_id,
        submit_dir,
        [str(e) for e in expected_files],
        trace,
        oracle_info,
    )
    if tree_err is not None:
        return tree_err

    all_dir_files = [
        p
        for p in submit_dir.rglob("*")
        if p.is_file()
        and not p.is_symlink()
        and not any(part.startswith(".") for part in p.relative_to(submit_dir).parts)
    ]
    is_rush_or_bsq = subject_id.startswith(("rush", "bsq")) or "rush" in str(subj_dir)
    has_wildcard_c = (
        any("*" in exp for exp in expected_files)
        or ("Makefile" in expected_files)
        or (stype == "project")
        or (is_rush_or_bsq and stype == "c_program")
    )
    if not has_wildcard_c and expected_files:
        expected_set = set(expected_files)
        if is_rush_or_bsq:
            user_files = [
                p
                for p in all_dir_files
                if p.name in expected_set
                or p.suffix == ".h"
                or (p.suffix == ".c" and p.name != "main.c")
            ]
        else:
            user_files = [
                p for p in all_dir_files if p.name in expected_set or p.suffix == ".h"
            ]
        norm_files = [p for p in all_dir_files if p.name in expected_set]
    else:
        user_files = [
            p for p in all_dir_files if p.suffix in {".c", ".h"} or p.name == "Makefile"
        ]
        norm_files = user_files

    for exp in expected_files:
        if "*" not in exp and not (submit_dir / exp).is_file():
            trace.append(f"$> ls -la {subject_id}/{exp}")
            trace.append(f"ls: {subject_id}/{exp}: No such file or directory")
            trace.append(
                f"Missing expected turn-in file: '{exp}'\nNothing turned in\nGrade: 0"
            )
            return GradeReport(
                subject_id,
                False,
                "Nothing turned in",
                f"Missing {exp}",
                "\n".join(trace),
                "",
                oracle_info,
            )

    if expected_files and "Makefile" not in expected_files and not is_rush_or_bsq:
        extras = _find_extraneous_files(
            submit_dir, subj_dir, [str(e) for e in expected_files]
        )
        if extras:
            return _extraneous_files_report(subject_id, extras, trace, oracle_info)

    bad_inc = check_forbidden_c_includes(user_files, allowed_root=submit_dir)
    if bad_inc:
        trace.extend(bad_inc)
        trace.append(
            ">>>>>>>>>> FAILURE: Cheat detected (forbidden function) <<<<<<<<<<"
        )
        return GradeReport(
            subject_id,
            False,
            "Cheating (-42)",
            bad_inc[0],
            "\n".join(trace),
            "",
            oracle_info,
        )

    if (enforce_norm is True) or (
        enforce_norm is None and not is_exam and meta.get("norminette", True)
    ):
        ok_n, n_log = run_norminette_check(
            kit_root, norm_files, rule=norminette_rule_for(meta)
        )
        trace.append(n_log)
        if not ok_n:
            trace.append("\nNorme error\nGrade: 0")
            return GradeReport(
                subject_id,
                False,
                "Norme error",
                "Norme error",
                "\n".join(trace),
                "",
                oracle_info,
            )

    rev_corr = kit_root / "corrections/exams" / subject_id
    profile_yml = (
        _safe_load_yaml(rev_corr / "profile.yml")
        if (rev_corr / "profile.yml").exists()
        else {}
    )
    whitelist = (
        profile_yml.get("white_list")
        if "white_list" in profile_yml
        else meta.get("allowed_functions")
    )

    _last_arena_stats = getattr(
        _GRADER_TLS, "sink", getattr(_grade_subject_inner, "_tls_sink", [None])
    )
    with _tracked_eval_tempdir(get_executable_temp_root(), _last_arena_stats) as td:
        work = Path(td)
        for p in all_dir_files:
            rel_p = p.relative_to(submit_dir)
            dest_p = work / rel_p
            dest_p.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p, dest_p)
        for sf_item in subj_dir.glob("*.h"):
            if not (work / sf_item.name).exists():
                shutil.copy2(sf_item, work / sf_item.name)

        tests_yml_path = subj_dir / "tests.yml"
        if tests_yml_path.exists():
            tests_cfg = _safe_load_yaml(tests_yml_path)
            if "__yaml_error__" in tests_cfg:
                return GradeReport(
                    subject_id,
                    False,
                    "Configuration Error: Malformed tests.yml",
                    tests_cfg["__yaml_error__"],
                    "\n".join(trace + [tests_cfg["__yaml_error__"]]),
                    "",
                    oracle_info,
                )
        else:
            tests_cfg = {}

        fixed_tests = tests_cfg.get("fixed_tests") or []
        oracle_tests = tests_cfg.get("oracle_tests") or []
        if subject_id == "rush00":
            fixed_tests = [
                *fixed_tests,
                {"name": "test_11_negative_dims", "args": ["-3", "4"], "stdout": ""},
            ]
        if subject_id == "rush00" and rush00_variant != "rush00":
            remapped_tests: list[dict[str, Any]] = []
            for ft in fixed_tests:
                ft_copy = dict(ft)
                args_list = ft_copy.get("args")
                if isinstance(args_list, list) and len(args_list) == 2:
                    try:
                        rx, ry = int(args_list[0]), int(args_list[1])
                        rendered_rush = render_rush00_expected(rush00_variant, rx, ry)
                        if "stdout" in ft_copy:
                            ft_copy["stdout"] = rendered_rush
                        else:
                            ft_copy["expected"] = rendered_rush
                    except (TypeError, ValueError):
                        pass
                remapped_tests.append(ft_copy)
            fixed_tests = remapped_tests

        early_inc_dirs = [
            submit_dir,
            *sorted(
                {
                    uf.parent
                    for uf in all_dir_files
                    if uf.suffix in {".h", ".hpp"} and uf.parent != submit_dir
                }
            ),
        ]
        is_func_ex = (stype == "c_function") or bool(profile_yml.get("common_files"))
        student_has_main = any(
            has_main_definition(uf, include_dirs=early_inc_dirs) for uf in user_files
        )

        if (
            is_func_ex
            and student_has_main
            and meta.get("dual_mode", False)
            and any("args" in ft for ft in fixed_tests)
        ):
            is_func_ex = False
            fixed_tests = [ft for ft in fixed_tests if "args" in ft]
        elif is_func_ex:
            fixed_tests = [
                ft for ft in fixed_tests if "call" in ft or "expr" in ft or "code" in ft
            ]

        if is_func_ex and not meta.get("allow_main", False):
            for uf in user_files:
                if has_main_definition(uf, include_dirs=early_inc_dirs):
                    trace.append(
                        f"{uf.name}: Error: main() function is forbidden in a function exercise!\n>>>>>>>>>> FAILURE: Student left a main() function in turned-in file <<<<<<<<<<\nGrade: 0"
                    )
                    return GradeReport(
                        subject_id,
                        False,
                        "Does not compile (main() in function exercise)",
                        "main() turned in for a function exercise",
                        "\n".join(trace),
                        "Moulinette Trap: Always delete or comment out your test `main()` before pushing a function exercise!",
                        oracle_info,
                    )

        # Step 4A: Compile `.o` & Verify `nm -u` symbol whitelist!
        c_sources = [
            work / uf.relative_to(submit_dir) for uf in user_files if uf.suffix == ".c"
        ]
        # Discover all subdirectories containing `.h`/`.hpp` headers so multi-folder Makefile
        # projects (`inc/`, `headers/`, `src/`) pass Gate 2 symbol inspection seamlessly.
        discovered_inc_dirs = {
            hf.parent
            for hf in work.rglob("*")
            if hf.is_file() and hf.suffix in {".h", ".hpp"}
        }
        for sub_inc in ["includes", "include", "inc", "headers", "srcs", "src"]:
            if (work / sub_inc).is_dir():
                discovered_inc_dirs.add(work / sub_inc)
        discovered_inc_dirs.discard(work)
        inc_dirs = [work, *sorted(discovered_inc_dirs)]
        inc_flags = [
            "-I.",
            *[f"-I{d.relative_to(work)}" for d in inc_dirs if d != work],
        ]
        comp_res, sym_res = verify_symbol_whitelist(
            c_sources,
            whitelist,
            work_dir=work,
            include_dirs=inc_dirs,
            strict_dual_compiler=strict,
        )
        trace.append(f"\n= {subject_id} " + "=" * max(5, 76 - len(subject_id)))
        trace.append(
            "\n= Compilation =================================================================="
        )
        trace.append(f"$> {comp_res.command}")
        if not comp_res.ok:
            trace.append(comp_res.stderr.strip())
            trace.append("Could not compile 'user_exe'\nDoes not compile\nGrade: 0")
            return GradeReport(
                subject_id,
                False,
                "Does not compile",
                "Does not compile",
                "\n".join(trace),
                "",
                oracle_info,
            )

        if sym_res.raw_nm_output:
            trace.append(sym_res.raw_nm_output)
        if not sym_res.ok:
            status_sym = (
                sym_res.reason
                if sym_res.reason.startswith("Configuration Error")
                else "Cheating (-42)"
            )
            trace.append(
                f"\n>>>>>>>>>> FAILURE: Cheat detected (forbidden function) <<<<<<<<<<\n{sym_res.reason}\nGrade: -42"
            )
            return GradeReport(
                subject_id,
                False,
                status_sym,
                sym_res.reason,
                "\n".join(trace),
                "",
                oracle_info,
            )

        if stype == "c_function" and c_sources:
            proto_raw = str(meta.get("prototype", "") or "").strip()
            if (
                proto_raw
                and proto_raw.count(";") <= 1
                and not proto_raw.lstrip().startswith("(")
            ):
                pm = re.match(
                    r"^\s*[A-Za-z_][A-Za-z0-9_\s\*]*?\b([A-Za-z_][A-Za-z0-9_]*)\s*\(",
                    proto_raw,
                )
                if pm:
                    req_fn = pm.group(1)
                    if req_fn not in sym_res.defined_symbols:
                        msg = f"Required symbol '{req_fn}' is not defined in submitted C source(s)"
                        trace.append(
                            f"undefined reference to `{req_fn}'\n{msg}\nDoes not compile\nGrade: 0"
                        )
                        return GradeReport(
                            subject_id,
                            False,
                            "Does not compile",
                            msg,
                            "\n".join(trace),
                            "",
                            oracle_info,
                        )

        # Step 4B: Standard tests.yml evaluation (fixed_tests + oracle_tests) + ExamPoolRevanced generator.py
        tests_executed = 0
        gen_py = rev_corr / "generator.py"
        if (
            gen_py.exists()
            and not meta.get("alt_variants")
            and (not is_func_ex or (rev_corr / "main.c").exists())
        ):
            gen_dir = work / "__dt_gen"
            shutil.copytree(rev_corr, gen_dir)
            env = {
                **os.environ,
                "PYTHONPATH": f"{kit_root}{os.pathsep}{os.environ.get('PYTHONPATH', '')}",
                "DT_TESTS_OUT": str(gen_dir / "__dt_generated_tests.json"),
            }
            gproc = subprocess.run(
                [sys.executable, "generator.py"],
                cwd=gen_dir,
                env=env,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=10,
            )
            gen_json = gen_dir / "__dt_generated_tests.json"
            if gproc.returncode == 0 and gen_json.exists():
                generated_cases = json.loads(gen_json.read_text(encoding="utf-8"))
                if generated_cases:
                    common_files = [
                        gen_dir / cf
                        for cf in (profile_yml.get("common_files") or [])
                        if (gen_dir / cf).exists()
                    ]
                    if (
                        is_func_ex
                        and not common_files
                        and (gen_dir / "main.c").exists()
                    ):
                        common_files = [gen_dir / "main.c"]
                    user_gen_exe = work / "user_gen_exe"
                    gen_strict = _get_strict_sandbox_flags(kit_root, work)
                    link_cmd = [
                        "cc",
                        *FLAGS_COMPILE_SAFE,
                        *(["-ftrapv"] if strict else []),
                        *[str(p) for p in c_sources],
                        *[str(p) for p in common_files],
                        *gen_strict,
                        "-o",
                        str(user_gen_exe),
                        "-lm",
                    ]
                    lproc = subprocess.run(
                        link_cmd,
                        cwd=work,
                        capture_output=True,
                        text=True,
                        errors="replace",
                    )
                    if lproc.returncode == 0:
                        for gen_idx, case in enumerate(generated_cases, start=1):
                            tests_executed += 1
                            tname = case["name"]
                            cmd_args = case["cmd"]
                            exp_out = case["output"]
                            show_gen = reveal_tests or not is_func_ex
                            if show_gen:
                                trace.append(
                                    f"\n= {tname} ({case.get('fn_name', '')}) ==========================================="
                                )
                                trace.append(f"$> ./user_exe {cmd_args}")
                            else:
                                _append_c_func_case_header(
                                    trace,
                                    gen_idx,
                                    "",
                                    f"./user_exe {gen_idx}",
                                    reveal_tests=False,
                                )
                            try:
                                split_args = (
                                    shlex.split(str(cmd_args))
                                    if isinstance(cmd_args, str)
                                    else [str(a) for a in cmd_args]
                                )
                                gen_env = {**os.environ}
                                if meta.get("check_leaks") is not False and (
                                    not is_func_ex
                                    or whitelist is None
                                    or "free" in (whitelist or [])
                                ):
                                    gen_env["DT_CHECK_LEAKS"] = "1"
                                rproc = _run_isolated(
                                    [str(user_gen_exe), *split_args],
                                    cwd=work,
                                    env=gen_env,
                                    timeout=2.0,
                                )
                            except subprocess.TimeoutExpired:
                                trace.append(
                                    "Command got killed by a Timeout (elapsed > 2.0s)\nGrade: 0"
                                )
                                return GradeReport(
                                    subject_id,
                                    False,
                                    "Timeout",
                                    "Timeout",
                                    "\n".join(trace),
                                    oracle_info.get("why_moulinette_fails", ""),
                                    oracle_info,
                                )

                            if len(rproc.stdout) > 262144 or len(rproc.stderr) > 262144:
                                trace.append(
                                    "Output limit exceeded (>256 KB)\nGrade: 0"
                                )
                                return GradeReport(
                                    subject_id,
                                    False,
                                    "Output limit exceeded (>256 KB)",
                                    "Output limit exceeded",
                                    "\n".join(trace),
                                    "",
                                    oracle_info,
                                )
                            if rproc.returncode != 0:
                                err_detail = (rproc.stderr or "").strip()
                                sig_name, sig_reason, is_fatal_mem_sig = (
                                    classify_process_exit_status(
                                        rproc.returncode, err_detail, False
                                    )
                                )
                                if is_fatal_mem_sig:
                                    if err_detail and any(
                                        k in err_detail
                                        for k in (
                                            "[REDZONE KO]",
                                            "[LEAK KO]",
                                            "[DOUBLE FREE KO]",
                                            "[INVALID FREE KO]",
                                            "[ARENA OWNERSHIP KO]",
                                            "[TRACKING EXHAUSTED KO]",
                                        )
                                    ):
                                        trace.append(err_detail)
                                    trace.append(
                                        f"Command got killed by a {sig_name}\nGrade: 0"
                                    )
                                    return GradeReport(
                                        subject_id,
                                        False,
                                        sig_name,
                                        sig_reason,
                                        "\n".join(trace),
                                        oracle_info.get("why_moulinette_fails", ""),
                                        oracle_info,
                                    )

                            if rproc.returncode != 0 and subject_id != "fix_result":
                                trace.append(
                                    f"Non-zero exit code: {rproc.returncode}\nDiff KO :(\nGrade: 0"
                                )
                                return GradeReport(
                                    subject_id,
                                    False,
                                    "Diff KO :(",
                                    f"Non-zero exit code {rproc.returncode}",
                                    "\n".join(trace),
                                    "",
                                    oracle_info,
                                )

                            if show_gen:
                                trace.append(
                                    f"$> diff -U 3 user_output_{tname} {tname}.output | cat -e"
                                )
                            if rproc.stdout != exp_out:
                                return _c_func_diff_ko_report(
                                    subject_id,
                                    gen_idx,
                                    f"Failed on {tname}",
                                    exp_out,
                                    rproc.stdout,
                                    f"{tname}.output",
                                    f"user_output_{tname}",
                                    f"./{subject_id} {cmd_args} | cat -e",
                                    trace,
                                    oracle_info,
                                    reveal_tests=show_gen,
                                    why=oracle_info.get("why_moulinette_fails", ""),
                                )
                            trace.append("\nDiff OK :D")

        if is_func_ex:
            preamble = str(meta.get("hidden_preamble", "")).strip()
            proto = str(
                meta.get("prototype", "") or tests_cfg.get("prototype", "")
            ).rstrip(";")
            headers = [
                "#include <stdio.h>",
                "#include <stdlib.h>",
                "#include <unistd.h>",
                "#include <string.h>",
                "#include <limits.h>",
                "#include <fcntl.h>",
                "#include <sys/wait.h>",
                "#include <stdbool.h>",
                "#include <stdint.h>",
            ]
            sc_extra = str(
                tests_cfg.get("support_code") or tests_cfg.get("preamble") or ""
            ).strip()
            local_h_texts = ""
            for hf in sorted(work.glob("*.h")):
                if hf.name == "sandbox_harness.c":
                    continue
                local_h_texts += "\n" + hf.read_text(encoding="utf-8", errors="ignore")
                if hf.name not in sc_extra and hf.name not in preamble:
                    headers.append(f'#include "{hf.name}"')
            combined_tests_text = " ".join(
                str(ft.get("call") or ft.get("code") or ft.get("expr") or "")
                + " "
                + " ".join(str(x) for x in (ft.get("setup") or []))
                for ft in fixed_tests
            )
            defined_blob = local_h_texts + "\n" + sc_extra + "\n" + preamble
            if (
                "t_stock_str" in proto or "t_stock_str" in combined_tests_text
            ) and "s_stock_str" not in defined_blob:
                headers.append(
                    "typedef struct s_stock_str { int size; char *str; char *copy; } t_stock_str;"
                )
            if (
                "t_btree" in proto or "t_btree" in combined_tests_text
            ) and "s_btree" not in defined_blob:
                headers.append(
                    "typedef struct s_btree { void *item; struct s_btree *left; struct s_btree *right; } t_btree;"
                )
            if (
                "t_list" in proto or "t_list" in combined_tests_text
            ) and "s_list" not in defined_blob:
                headers.append(
                    "typedef struct s_list { void *data; struct s_list *next; } t_list;"
                )
            if (
                "s_node" in proto or "s_node" in combined_tests_text or "node" in proto
            ) and "struct s_node" not in defined_blob:
                headers.append(
                    "struct s_node { int value; int data; struct s_node *right; struct s_node *left; struct s_node *next; struct s_node *other; };"
                )
            if sc_extra:
                headers.append(
                    re.sub(
                        r"\bstatic\s+(?!__attribute__)",
                        "static __attribute__((unused)) ",
                        sc_extra,
                    )
                )
            if preamble:
                headers.append(preamble)
            student_c_blob = "\n".join(
                p.read_text(encoding="utf-8", errors="ignore") for p in c_sources
            )
            clean_student_c = strip_c_comments_and_strings(student_c_blob)
            all_known_defs = defined_blob + "\n" + student_c_blob
            clean_known_defs = strip_c_comments_and_strings(all_known_defs)
            clean_defined_blob = strip_c_comments_and_strings(defined_blob)
            if "->" in proto or (
                subject_id and not re.search(rf"\b{re.escape(subject_id)}\b", proto)
            ):
                m_sig = re.search(
                    rf"^([A-Za-z_][\w\s\*]*?\b{re.escape(subject_id)}\s*\([^;{{}}]*\))\s*\{{",
                    clean_student_c,
                    re.MULTILINE,
                )
                if m_sig:
                    proto = " ".join(m_sig.group(1).split())
                elif "->" in proto:
                    proto = ""
            if proto:
                headers.append(proto + ";")
            uses_btree = (
                "t_btree" in clean_known_defs or "t_btree" in combined_tests_text
            )
            uses_list = "t_list" in clean_known_defs or "t_list" in combined_tests_text
            if uses_btree:
                dt_cmp_code = "static __attribute__((unused)) int dt_cmp(void *a, void *b) { return (*(int *)a - *(int *)b); }"
                dt_print_code = 'static __attribute__((unused)) void dt_print(void *d) { printf("%s", (char *)d); }'
            elif uses_list:
                dt_cmp_code = "static __attribute__((unused)) int dt_cmp(void *a, void *b) { return strcmp((const char *)a, (const char *)b); }"
                dt_print_code = 'static __attribute__((unused)) void dt_print(void *d) { printf("%s,", (char *)d); }'
            else:
                dt_cmp_code = "static __attribute__((unused)) int dt_cmp(int a, int b) { return (a - b); }"
                dt_print_code = 'static __attribute__((unused)) void dt_print(void *d) { printf("%s,", (char *)d); }'
            helper_snippets = [
                (
                    "ascending",
                    "static __attribute__((unused)) int ascending(int a, int b) { return (a <= b); }",
                ),
                (
                    "dt_is_empty",
                    "static __attribute__((unused)) int dt_is_empty(char *s) { return (s[0] == '\\0' ? 1 : 0); }",
                ),
                (
                    "dt_is_short",
                    "static __attribute__((unused)) int dt_is_short(char *s) { return (strlen(s) <= 1 ? 1 : 0); }",
                ),
                (
                    "dt_print_int",
                    'static __attribute__((unused)) void dt_print_int(int n) { printf("%d,", n); }',
                ),
                (
                    "dt_double",
                    "static __attribute__((unused)) int dt_double(int n) { return (n * 2); }",
                ),
                (
                    "dt_strcmp",
                    "static __attribute__((unused)) int dt_strcmp(char *a, char *b) { return strcmp(a, b); }",
                ),
                (
                    "dt_apply",
                    'static __attribute__((unused)) void dt_apply(void *item, int current_level, int is_first_elem) { printf("%d:%d:%s,", current_level, is_first_elem, (char *)item); }',
                ),
                ("dt_cmp", dt_cmp_code),
                ("__dt_cmp", dt_cmp_code.replace("dt_cmp", "__dt_cmp")),
                ("dt_print", dt_print_code),
                (
                    "cmp",
                    "static __attribute__((unused)) int cmp(void *a, void *b) { return strcmp((const char *)a, (const char *)b); }",
                ),
            ]
            for h_name, h_code in helper_snippets:
                if re.search(rf"\b{h_name}\b", combined_tests_text) and not re.search(
                    rf"\b{h_name}\s*\(", clean_defined_blob
                ):
                    headers.append(h_code)
            if subject_id != "ft_create_elem" and re.search(
                r"\bft_create_elem\s*\(", combined_tests_text + "\n" + clean_student_c
            ):
                if not re.search(
                    r"\bft_create_elem\s*\([^;{}]*\)\s*\{", clean_known_defs
                ):
                    headers.append(
                        "__attribute__((weak)) t_list *ft_create_elem(void *data) { t_list *n = (t_list *)malloc(sizeof(t_list)); if (!n) return NULL; n->data = data; n->next = NULL; return n; }"
                    )
            if subject_id != "btree_create_node" and re.search(
                r"\bbtree_create_node\s*\(",
                combined_tests_text + "\n" + clean_student_c,
            ):
                if not re.search(
                    r"\bbtree_create_node\s*\([^;{}]*\)\s*\{", clean_known_defs
                ):
                    headers.append(
                        "__attribute__((weak)) t_btree *btree_create_node(void *item) { t_btree *n = (t_btree *)malloc(sizeof(t_btree)); if (!n) return NULL; n->item = item; n->left = NULL; n->right = NULL; return n; }"
                    )

            if re.search(r"\bstrdup\s*\(", combined_tests_text):
                headers.append(
                    "static __attribute__((unused)) char *__dt_strdup(const char *s) { "
                    "size_t l = strlen(s) + 1; char *p = (char *)malloc(l); if (p) memcpy(p, s, l); return p; }\n"
                    "#undef strdup\n#define strdup __dt_strdup"
                )

            proto_prefix = proto.split("(")[0].strip() if "(" in proto else ""
            is_void_ret = bool(
                re.match(r"^(?:static\s+|inline\s+)*void\s+[A-Za-z_]\w*$", proto_prefix)
            )

            def _guard_null_injection(stmt: str) -> str:
                return re.sub(
                    r'((?:struct\s+\w+|\w+)\s*\*+\s*([A-Za-z_]\w*)\s*=\s*[A-Za-z_]\w*\s*\((?:[^;"]|"[^"]*")*\)\s*;)',
                    r"\1 if (!\2 && DT_IS_FAIL_MALLOC()) return 0;",
                    stmt,
                )

            if fixed_tests:
                main_lines = [
                    *headers,
                    "#ifdef DT_WRAP_MALLOC",
                    '#include "dt_arena.h"',
                    "extern dt_arena_mark_t dt_harness_mark(void);",
                    "extern int dt_harness_rewind(dt_arena_mark_t m);",
                    "extern char *dt_harness_strdup(const char *s);",
                    "extern int dt_harness_is_fail_malloc_active(void);",
                    "#define DT_IS_FAIL_MALLOC() dt_harness_is_fail_malloc_active()",
                    "#define DT_TC_BEGIN(label) dt_arena_mark_t __dt_m = dt_harness_mark(); (void)dt_harness_strdup(label);",
                    "#define DT_TC_END() dt_harness_rewind(__dt_m);",
                    "#else",
                    '#define DT_IS_FAIL_MALLOC() (getenv("DT_FAIL_MALLOC_AT") != NULL)',
                    "#define DT_TC_BEGIN(label) (void)0;",
                    "#define DT_TC_END() (void)0;",
                    "#endif",
                    "int main(int argc, char **argv) {",
                    "  setvbuf(stdout, NULL, _IONBF, 0);",
                    "  int tc = (argc > 1) ? atoi(argv[1]) : 0;",
                    "  (void)argv;",
                ]
                case_specs: list[tuple[int, str, str]] = []
                for ft_idx, ft in enumerate(fixed_tests, start=1):
                    setup_stmts = ft.get("setup") or []
                    if isinstance(setup_stmts, str):
                        setup_stmts = [setup_stmts]
                    setup_code = _guard_null_injection(
                        " ".join(
                            str(s).replace(r"\|", "|").strip().rstrip(";") + ";"
                            for s in setup_stmts
                            if str(s).strip()
                        )
                    )
                    if "call" in ft:
                        call_c = _guard_null_injection(
                            str(ft["call"]).replace(r"\|", "|").rstrip(";")
                        )
                        main_lines.append(
                            f'  if (tc == 0 || tc == {ft_idx}) {{ DT_TC_BEGIN("tc_{ft_idx}"); {setup_code} {call_c}; fflush(stdout); DT_TC_END(); }}'
                        )
                        exp_piece = str(
                            ft.get("stdout")
                            if ft.get("stdout") is not None
                            else ft.get("expected", "")
                        )
                        desc = ft.get("name") or str(ft["call"])[:48]
                        case_specs.append((ft_idx, desc, exp_piece))
                    elif "code" in ft:
                        code_c = _guard_null_injection(
                            str(ft["code"]).replace(r"\|", "|").rstrip(";")
                        )
                        main_lines.append(
                            f'  if (tc == 0 || tc == {ft_idx}) {{ DT_TC_BEGIN("tc_{ft_idx}"); {setup_code} {code_c}; fflush(stdout); DT_TC_END(); }}'
                        )
                        raw_exp = (
                            ft.get("stdout")
                            if ft.get("stdout") is not None
                            else ft.get("expected", "")
                        )
                        exp_piece = (
                            str(raw_exp)
                            if str(raw_exp).endswith("\n")
                            else f"{raw_exp}\n"
                        )
                        desc = ft.get("name") or str(ft["code"])[:48]
                        case_specs.append((ft_idx, desc, exp_piece))
                    elif "expr" in ft:
                        expr_c = str(ft["expr"]).replace(r"\|", "|").rstrip(";")
                        if is_void_ret and re.search(
                            rf"\b{re.escape(subject_id)}\s*\(", expr_c
                        ):
                            main_lines.append(
                                f'  if (tc == 0 || tc == {ft_idx}) {{ DT_TC_BEGIN("tc_{ft_idx}"); {setup_code} {expr_c}; fflush(stdout); DT_TC_END(); }}'
                            )
                        else:
                            fmt = ft.get("fmt", "%ld")
                            if fmt == "%s":
                                main_lines.append(
                                    f'  if (tc == 0 || tc == {ft_idx}) {{ DT_TC_BEGIN("tc_{ft_idx}"); {setup_code} char *__dt_res = (char *)({expr_c}); printf("%s\\n", __dt_res ? __dt_res : "(null)"); if (__dt_res) free(__dt_res); fflush(stdout); DT_TC_END(); }}'
                                )
                            else:
                                main_lines.append(
                                    f'  if (tc == 0 || tc == {ft_idx}) {{ DT_TC_BEGIN("tc_{ft_idx}"); {setup_code} printf("{fmt}\\n", (long)({expr_c})); fflush(stdout); DT_TC_END(); }}'
                                )
                        exp_piece = str(
                            ft.get("stdout")
                            if ft.get("stdout") is not None
                            else f"{ft.get('expected', ft.get('return', ''))}\n"
                        )
                        desc = ft.get("name") or expr_c[:48]
                        case_specs.append((ft_idx, desc, exp_piece))
                main_lines.append("  return 0;\n}")
                (work / "__dt_main.c").write_text(
                    "\n".join(main_lines) + "\n", encoding="utf-8"
                )
                strict_flags = _get_strict_sandbox_flags(kit_root, work)
                # For ft_atoi, compile user C source directly with -ftrapv so signed integer
                # overflow on -2147483648 traps with SIGABRT (Signal -6), killing MUT-E01!
                if subject_id in {"ft_atoi", "ft_atoi_base"}:
                    src_or_obj = [
                        "-ftrapv",
                        *[str(p.relative_to(work)) for p in c_sources],
                    ]
                else:
                    # Always build from the turned-in sources: a stale .o left in the turn-in folder
                    # is copied into work/ too and must never stand in for the code.
                    src_or_obj = [str(p.relative_to(work)) for p in c_sources]
                cmd = [
                    "cc",
                    *FLAGS_COMPILE_SAFE,
                    *inc_flags,
                    *src_or_obj,
                    "__dt_main.c",
                    *strict_flags,
                    "-o",
                    "user_exe",
                    "-lm",
                ]
                trace.append(
                    "$> "
                    + " ".join(
                        [
                            "cc",
                            *FLAGS_DEFAULT,
                            *[p.name for p in c_sources],
                            "main.c",
                            "-o",
                            "user_exe",
                        ]
                    )
                )
                try:
                    lproc = subprocess.run(
                        cmd,
                        cwd=work,
                        capture_output=True,
                        text=True,
                        errors="replace",
                        timeout=10.0,
                    )
                except subprocess.TimeoutExpired:
                    trace.append("Compilation timed out (> 10.0s)\nGrade: 0")
                    return GradeReport(
                        subject_id,
                        False,
                        "Timeout",
                        "Compilation timeout",
                        "\n".join(trace),
                        "",
                        oracle_info,
                    )
                if lproc.returncode != 0:
                    trace.append(lproc.stderr.strip())
                    return GradeReport(
                        subject_id,
                        False,
                        "Does not compile",
                        "Linker error",
                        "\n".join(trace),
                        "",
                        oracle_info,
                    )
                (work / "__dt_main.c").unlink(missing_ok=True)
                for obj_f in work.glob("*.o"):
                    obj_f.unlink(missing_ok=True)

                fixed_env = {**os.environ}
                if meta.get("check_leaks") is not False and (
                    "free(" in combined_tests_text
                    or subject_id
                    in {
                        "ft_list_clear",
                        "ft_list_remove_if",
                        "ft_strdel",
                        "get_next_line",
                        "broken_gnl",
                        "gold_gain",
                        "moment",
                        "orderWeight",
                        "queue",
                        "stack",
                    }
                    or any(ft.get("check_leaks") for ft in fixed_tests)
                    or bool(tests_cfg.get("check_leaks"))
                ):
                    fixed_env["DT_CHECK_LEAKS"] = "1"
                for ft_idx, desc, exp_piece in case_specs:
                    tests_executed += 1
                    _append_c_func_case_header(
                        trace,
                        ft_idx,
                        f"Test {ft_idx} ({desc})",
                        f"./user_exe {ft_idx}",
                        reveal_tests=reveal_tests,
                    )
                    try:
                        rproc = _run_isolated(
                            [str(work / "user_exe"), str(ft_idx)],
                            cwd=work,
                            env=fixed_env,
                            timeout=2.0,
                        )
                    except subprocess.TimeoutExpired:
                        trace.append(
                            "Command got killed by a Timeout (elapsed > 2.0s)\nGrade: 0"
                        )
                        return GradeReport(
                            subject_id,
                            False,
                            "Timeout",
                            "Timeout",
                            "\n".join(trace),
                            oracle_info.get("why_moulinette_fails", ""),
                            oracle_info,
                        )
                    if rproc.returncode != 0:
                        err_detail = (rproc.stderr or "").strip()
                        if err_detail and any(
                            k in err_detail
                            for k in (
                                "[REDZONE KO]",
                                "[LEAK KO]",
                                "[DOUBLE FREE KO]",
                                "[INVALID FREE KO]",
                                "[ARENA OWNERSHIP KO]",
                                "[TRACKING EXHAUSTED KO]",
                            )
                        ):
                            trace.append(err_detail)
                        sig_name, sig_reason, _ = classify_process_exit_status(
                            rproc.returncode, err_detail, False
                        )
                        trace.append(f"Command got killed by a {sig_name}\nGrade: 0")
                        return GradeReport(
                            subject_id,
                            False,
                            sig_name,
                            sig_reason,
                            "\n".join(trace),
                            oracle_info.get("why_moulinette_fails", ""),
                            oracle_info,
                        )
                    if reveal_tests:
                        trace.append(
                            f"$> diff -U 3 user_output_test{ft_idx} test{ft_idx}.output | cat -e"
                        )
                    got_out = rproc.stdout
                    if (
                        is_void_ret
                        and got_out != exp_piece
                        and got_out + "\n" == exp_piece
                    ):
                        got_out = got_out + "\n"
                    if got_out != exp_piece:
                        return _c_func_diff_ko_report(
                            subject_id,
                            ft_idx,
                            f"Failed on Test {ft_idx}",
                            exp_piece,
                            got_out,
                            f"test{ft_idx}.output",
                            f"user_output_test{ft_idx}",
                            f"eval {desc}",
                            trace,
                            oracle_info,
                            reveal_tests=reveal_tests,
                            why=oracle_info.get("why_moulinette_fails", ""),
                        )
                    trace.append("\nDiff OK :D")
                if strict and (whitelist is None or "malloc" in (whitelist or [])):
                    null_env = {
                        **os.environ,
                        "DT_FAIL_MALLOC_AT": "1",
                        "DT_CHUNK_READ": "1",
                    }
                    try:
                        nproc = _run_isolated(
                            [str(work / "user_exe")],
                            cwd=work,
                            env=null_env,
                            timeout=2.0,
                        )
                    except subprocess.TimeoutExpired:
                        return GradeReport(
                            subject_id,
                            False,
                            "Timeout",
                            "Timeout",
                            "\n".join(trace),
                            "",
                            oracle_info,
                        )
                    if nproc.returncode < 0:
                        sig = -nproc.returncode
                        trace.append(
                            f"\n[Strict Mode — null_check KO]: Command got killed by a Segmentation fault (Signal -{sig}) when malloc returned NULL!\nGrade: 0\n\n= Final grade: 0 ==============================================================="
                        )
                        return GradeReport(
                            subject_id,
                            False,
                            "Strict KO: null_check (Segfault on malloc NULL)",
                            "Unprotected malloc (segfault when malloc returns NULL)",
                            "\n".join(trace),
                            "Always check `if (!ptr) return (NULL);` immediately after `malloc()`.",
                            oracle_info,
                        )
                    trace.append(
                        "[Strict Mode]: malloc null_check & chunked_read check: OK!"
                    )

            # Run oracle_tests (including Moulinette Stress & Edge cases)
            for idx, ot in enumerate(oracle_tests, start=len(fixed_tests) + 1):
                tests_executed += 1
                tname = ot.get("name", f"test{idx}")
                src_code = (
                    "\n".join([*headers, str(ot.get("source", "")).strip()]) + "\n"
                )
                c_name = f"__dt_oracle_{idx}.c"
                b_name = f"user_oracle_{idx}"
                (work / c_name).write_text(src_code, encoding="utf-8")
                oracle_strict_flags = _get_strict_sandbox_flags(kit_root, work)
                if subject_id in {"ft_atoi", "ft_atoi_base"}:
                    oracle_inputs = [
                        "-ftrapv",
                        *[str(p.relative_to(work)) for p in c_sources],
                    ]
                else:
                    oracle_inputs = [str(p.relative_to(work)) for p in c_sources]
                cmd = [
                    "cc",
                    *FLAGS_COMPILE_SAFE,
                    *inc_flags,
                    *oracle_inputs,
                    c_name,
                    *oracle_strict_flags,
                    "-o",
                    b_name,
                    "-lm",
                ]
                try:
                    lproc = subprocess.run(
                        cmd,
                        cwd=work,
                        capture_output=True,
                        text=True,
                        errors="replace",
                        timeout=10.0,
                    )
                except subprocess.TimeoutExpired:
                    trace.append("Compilation timed out (> 10.0s)\nGrade: 0")
                    return GradeReport(
                        subject_id,
                        False,
                        "Timeout",
                        "Compilation timeout in test harness",
                        "\n".join(trace),
                        "",
                        oracle_info,
                    )
                if lproc.returncode != 0:
                    trace.append(lproc.stderr.strip())
                    return GradeReport(
                        subject_id,
                        False,
                        "Does not compile",
                        "Compile error in test harness",
                        "\n".join(trace),
                        "",
                        oracle_info,
                    )
                (work / c_name).unlink(missing_ok=True)
                for obj_f in work.glob("*.o"):
                    obj_f.unlink(missing_ok=True)
                _append_c_func_case_header(
                    trace,
                    idx,
                    f"Test {idx} ({tname})",
                    f"./{b_name}",
                    reveal_tests=reveal_tests,
                )
                oracle_env = {**os.environ}
                if meta.get("check_leaks") is not False and (
                    whitelist is None
                    or "free" in (whitelist or [])
                    or "free(" in src_code
                ):
                    oracle_env["DT_CHECK_LEAKS"] = "1"
                try:
                    rproc = _run_isolated(
                        [str(work / b_name)], cwd=work, env=oracle_env, timeout=2.0
                    )
                except subprocess.TimeoutExpired:
                    trace.append(
                        "Command got killed by a Timeout (elapsed > 2.0s)\nGrade: 0"
                    )
                    if oracle_info.get("why_moulinette_fails"):
                        trace.append(
                            f"\n[Moulinette Trap Diagnostic]: {oracle_info['why_moulinette_fails']}"
                        )
                    return GradeReport(
                        subject_id,
                        False,
                        "Timeout",
                        "Timeout",
                        "\n".join(trace),
                        oracle_info.get("why_moulinette_fails", ""),
                        oracle_info,
                    )
                if rproc.returncode != 0:
                    err_detail = rproc.stderr.strip()
                    if len(rproc.stdout) > 262144 or len(rproc.stderr) > 262144:
                        trace.append("Output limit exceeded (>256 KB)\nGrade: 0")
                        return GradeReport(
                            subject_id,
                            False,
                            "Output limit exceeded (>256 KB)",
                            "Output limit exceeded",
                            "\n".join(trace),
                            "",
                            oracle_info,
                        )
                if rproc.returncode != 0:
                    err_detail = (rproc.stderr or "").strip()
                    sig_name, sig_reason, is_fatal_mem_sig = (
                        classify_process_exit_status(
                            rproc.returncode, err_detail, False
                        )
                    )
                    if is_fatal_mem_sig:
                        cmd_str = f"./{b_name}"
                        if err_detail and any(
                            k in err_detail
                            for k in (
                                "[REDZONE KO]",
                                "[LEAK KO]",
                                "[DOUBLE FREE KO]",
                                "[INVALID FREE KO]",
                                "[ARENA OWNERSHIP KO]",
                                "[TRACKING EXHAUSTED KO]",
                            )
                        ):
                            trace.append(err_detail)
                        trace.append(
                            f"Command '{cmd_str}' got killed by a {sig_name}\nGrade: 0"
                        )
                        return GradeReport(
                            subject_id,
                            False,
                            sig_name,
                            sig_reason,
                            "\n".join(trace),
                            "",
                            oracle_info,
                            last_cmd=f"eval {tname}" if reveal_tests else "",
                        )
                    if reveal_tests and oracle_info.get("why_moulinette_fails"):
                        trace.append(
                            f"\n[Moulinette Trap Diagnostic]: {oracle_info['why_moulinette_fails']}"
                        )
                    trace.append("\nDiff KO :(\nGrade: 0")
                    return GradeReport(
                        subject_id,
                        False,
                        "Diff KO :(",
                        (err_detail or "Failed edge case")
                        if reveal_tests
                        else f"Failed on Test {idx}",
                        "\n".join(trace),
                        oracle_info.get("why_moulinette_fails", ""),
                        oracle_info,
                    )
                exp_ot = (
                    ot.get("stdout")
                    if ot.get("stdout") is not None
                    else ot.get("expected")
                )
                if exp_ot is not None and rproc.stdout != str(exp_ot):
                    return _c_func_diff_ko_report(
                        subject_id,
                        idx,
                        "Diff KO :(",
                        str(exp_ot),
                        rproc.stdout,
                        f"{tname}.output",
                        f"user_{tname}",
                        f"eval {tname}",
                        trace,
                        oracle_info,
                        reveal_tests=reveal_tests,
                        why=oracle_info.get("why_moulinette_fails", ""),
                    )
                trace.append("Diff OK :D")

        else:
            # Program exercise (`c_program`)
            compile_cfg = meta.get("compile") or {}
            if compile_cfg.get("command") == "make" or "Makefile" in expected_files:
                run_bin_cfg = (meta.get("run") or {}).get("command", "").lstrip("./")
                if not run_bin_cfg and (work / "Makefile").exists():
                    mk_txt = (work / "Makefile").read_text(
                        encoding="utf-8", errors="ignore"
                    )
                    m_name = re.search(
                        r"^\s*NAME\s*[:?+]?=\s*([^\s#]+)", mk_txt, re.MULTILINE
                    )
                    if m_name:
                        run_bin_cfg = m_name.group(1).strip()
                if not run_bin_cfg:
                    run_bin_cfg = "user_exe"
                for tmp_o in work.glob("*.o"):
                    tmp_o.unlink(missing_ok=True)
                mk_res = audit_makefile(work, expected_binary_or_lib=run_bin_cfg)
                trace.extend(mk_res.steps_log)
                if not mk_res.ok:
                    trace.append(f"\nMakefile KO: {mk_res.reason}\nGrade: 0")
                    return GradeReport(
                        subject_id,
                        False,
                        mk_res.reason,
                        mk_res.reason,
                        "\n".join(trace),
                        "",
                        oracle_info,
                    )
                exe_path = work / run_bin_cfg
                bin_sym = verify_binary_symbols(exe_path, whitelist)
                if not bin_sym.ok:
                    if bin_sym.raw_nm_output:
                        trace.append(bin_sym.raw_nm_output)
                    status_sym = (
                        bin_sym.reason
                        if bin_sym.reason.startswith("Configuration Error")
                        else "Cheating (-42)"
                    )
                    trace.append(
                        f"\n>>>>>>>>>> FAILURE: Cheat detected (forbidden function) <<<<<<<<<<\n{bin_sym.reason}\nGrade: -42"
                    )
                    return GradeReport(
                        subject_id,
                        False,
                        status_sym,
                        bin_sym.reason,
                        "\n".join(trace),
                        "",
                        oracle_info,
                    )
                # Inject Gate 4 strict memory/syscall wrappers into Makefile-built executables
                # via a temporary compiler-driver shim after Makefile Norm audit succeeds.
                with tempfile.TemporaryDirectory(
                    prefix="dt_cc_shim_", dir=str(get_executable_temp_root(kit_root))
                ) as shim_td:
                    shim_dir = Path(shim_td)
                    strict_flags = _get_strict_sandbox_flags(kit_root, shim_dir)
                    if strict_flags:
                        resolved_flags = [
                            str((shim_dir / tok).resolve())
                            if tok in {"sandbox_harness.o", "sandbox_harness.c"}
                            else tok
                            for tok in strict_flags
                        ]
                        flags_str = " ".join(shlex.quote(tok) for tok in resolved_flags)
                        for cc_name in ("cc", "gcc", "clang"):
                            real_cc = shutil.which(cc_name)
                            if not real_cc:
                                continue
                            shim_bin = shim_dir / cc_name
                            shim_bin.write_text(
                                "#!/bin/sh\n"
                                'for arg in "$@"; do\n'
                                '    case "$arg" in\n'
                                "        -c|-E|-S|-M|-MM|--version|-v|-dumpversion)\n"
                                f'            exec {shlex.quote(real_cc)} "$@"\n'
                                "            ;;\n"
                                "    esac\n"
                                "done\n"
                                f'exec {shlex.quote(real_cc)} "$@" {flags_str}\n',
                                encoding="utf-8",
                            )
                            os.chmod(shim_bin, 0o700)
                        shim_env = {
                            **os.environ,
                            "PATH": f"{shim_dir}{os.pathsep}{os.environ.get('PATH', '')}",
                        }
                        relink_proc = _run_isolated(
                            ["make", "re"], cwd=work, env=shim_env, timeout=10.0
                        )
                        if relink_proc.returncode != 0 or not exe_path.is_file():
                            audit_makefile(work, expected_binary_or_lib=run_bin_cfg)
            else:
                exe_path = work / "user_exe"
                strict_flags = _get_strict_sandbox_flags(kit_root, work)
                if subject_id == "rush00":
                    # Authentic 42 Rush 00 allows student main.c to hardcode rush(5, 3); verify
                    # their full binary builds/runs cleanly first, then link our rush(x, y) driver.
                    full_inputs = [str(p.relative_to(work)) for p in c_sources]
                    trace.append(
                        "$> "
                        + " ".join(
                            [
                                "cc",
                                *FLAGS_DEFAULT,
                                *[p.name for p in c_sources],
                                "-o",
                                "student_rush_exe",
                            ]
                        )
                    )
                    s_lproc = subprocess.run(
                        [
                            "cc",
                            *FLAGS_COMPILE_SAFE,
                            *inc_flags,
                            *full_inputs,
                            *strict_flags,
                            "-o",
                            "student_rush_exe",
                            "-lm",
                        ],
                        cwd=work,
                        capture_output=True,
                        text=True,
                        errors="replace",
                    )
                    if s_lproc.returncode != 0:
                        trace.append(s_lproc.stderr.strip())
                        trace.append(
                            "Could not compile 'student_rush_exe'\nDoes not compile\nGrade: 0"
                        )
                        return GradeReport(
                            subject_id,
                            False,
                            "Does not compile",
                            "Does not compile",
                            "\n".join(trace),
                            "",
                            oracle_info,
                        )
                    try:
                        s_rproc = _run_isolated(
                            ["./student_rush_exe"],
                            cwd=work,
                            env={**os.environ, "DT_CHECK_LEAKS": "1"},
                            timeout=2.0,
                        )
                    except subprocess.TimeoutExpired:
                        trace.append("Student main() timed out (> 2.0s)\nGrade: 0")
                        return GradeReport(
                            subject_id,
                            False,
                            "Timeout",
                            "Timeout",
                            "\n".join(trace),
                            "",
                            oracle_info,
                        )
                    if s_rproc.returncode != 0:
                        s_sig, s_rsn, s_fatal = classify_process_exit_status(
                            s_rproc.returncode, (s_rproc.stderr or "").strip(), False
                        )
                        if s_fatal:
                            trace.append(
                                f"Command './student_rush_exe' got killed by a {s_sig}\nGrade: 0"
                            )
                            return GradeReport(
                                subject_id,
                                False,
                                s_sig,
                                s_rsn,
                                "\n".join(trace),
                                "",
                                oracle_info,
                            )
                    (work / "student_rush_exe").unlink(missing_ok=True)
                    driver_c = work / "__dt_rush00_driver.c"
                    driver_c.write_text(
                        "void rush(int x, int y);\n\n"
                        "static int dt_atoi(const char *s)\n"
                        "{\n"
                        "    long res = 0;\n"
                        "    int sign = 1;\n"
                        "    while (*s == ' ' || (*s >= 9 && *s <= 13)) s++;\n"
                        "    if (*s == '-' || *s == '+') { if (*s == '-') sign = -1; s++; }\n"
                        "    while (*s >= '0' && *s <= '9') { res = res * 10 + (*s - '0'); s++; }\n"
                        "    return (int)(res * sign);\n"
                        "}\n\n"
                        "int main(int argc, char **argv)\n"
                        "{\n"
                        "    if (argc == 3)\n"
                        "        rush(dt_atoi(argv[1]), dt_atoi(argv[2]));\n"
                        "    return (0);\n"
                        "}\n",
                        encoding="utf-8",
                    )
                    cprog_inputs = [
                        str(p.relative_to(work))
                        for p in c_sources
                        if p.name != "main.c"
                    ] + ["__dt_rush00_driver.c"]
                else:
                    cprog_inputs = [str(p.relative_to(work)) for p in c_sources]
                cmd = [
                    "cc",
                    *FLAGS_COMPILE_SAFE,
                    *inc_flags,
                    *cprog_inputs,
                    *strict_flags,
                    "-o",
                    "user_exe",
                    "-lm",
                ]
                trace.append(
                    "$> "
                    + " ".join(
                        [
                            "cc",
                            *FLAGS_DEFAULT,
                            *[Path(p).name for p in cprog_inputs],
                            "-o",
                            "user_exe",
                        ]
                    )
                )
                lproc = subprocess.run(
                    cmd, cwd=work, capture_output=True, text=True, errors="replace"
                )
                if subject_id == "rush00":
                    (work / "__dt_rush00_driver.c").unlink(missing_ok=True)
                for obj_f in work.glob("*.o"):
                    if obj_f.name != "sandbox_harness.o":
                        obj_f.unlink(missing_ok=True)
                if lproc.returncode != 0:
                    trace.append(lproc.stderr.strip())
                    trace.append(
                        "Could not compile 'user_exe'\nDoes not compile\nGrade: 0"
                    )
                    return GradeReport(
                        subject_id,
                        False,
                        "Does not compile",
                        "Does not compile",
                        "\n".join(trace),
                        "",
                        oracle_info,
                    )

            for idx, ft in enumerate(fixed_tests, start=1):
                exp_out = (
                    ft.get("stdout")
                    if ft.get("stdout") is not None
                    else (
                        ft.get("expected")
                        if ft.get("expected") is not None
                        else ft.get("expected_stdout")
                    )
                )
                exp_err = (
                    ft.get("stderr")
                    if ft.get("stderr") is not None
                    else ft.get("expected_stderr")
                )
                exp_contains = ft.get("stdout_contains") or ft.get(
                    "expected_stdout_contains"
                )
                exp_error_flag = bool(
                    ft.get("expect_error", False) or ft.get("expected_error", False)
                )
                exp_rc = ft.get("expected_returncode")

                if "python_harness" in ft:
                    tests_executed += 1
                    trace.append(
                        f"\n= Test {idx} ({ft.get('name', 'socket_harness')}) ==========================================="
                    )
                    h_py = work / f"__dt_harness_{idx}.py"
                    h_py.write_text(str(ft["python_harness"]), encoding="utf-8")
                    hproc = _run_isolated(
                        [sys.executable, str(h_py), str(exe_path)],
                        cwd=work,
                        timeout=5.0,
                    )
                    exp_h = str(ft.get("expected", "OK\n"))
                    if hproc.returncode != 0 or hproc.stdout != exp_h:
                        trace.append(
                            format_unified_diff(
                                exp_h,
                                hproc.stdout + hproc.stderr,
                                f"test{idx}.output",
                                f"user_output_test{idx}",
                            )
                        )
                        trace.append("\nDiff KO :(\nGrade: 0")
                        return GradeReport(
                            subject_id,
                            False,
                            "Diff KO :(",
                            f"Failed socket harness {idx}",
                            "\n".join(trace),
                            "",
                            oracle_info,
                        )
                    trace.append("\nDiff OK :D")
                    continue

                # Reject vacuous test oracle (GRD-003)
                if (
                    exp_out is None
                    and exp_err is None
                    and not exp_contains
                    and not exp_error_flag
                    and exp_rc is None
                ):
                    trace.append(
                        f"\nConfiguration Error: Empty test oracle on Test {idx}\nGrade: 0"
                    )
                    return GradeReport(
                        subject_id,
                        False,
                        "Configuration Error: Empty test oracle",
                        "Empty test oracle",
                        "\n".join(trace),
                        "",
                        oracle_info,
                    )

                tests_executed += 1
                if ft.get("map_content") is not None:
                    (work / "MAP_FILE").write_text(
                        str(ft["map_content"]), encoding="utf-8"
                    )
                for rel_f, f_content in (ft.get("files") or {}).items():
                    fp = work / rel_f
                    fp.parent.mkdir(parents=True, exist_ok=True)
                    fp.write_text(str(f_content), encoding="utf-8")
                args = [str(a) for a in (ft.get("args") or [])]
                quoted_args = " ".join(shlex.quote(a) for a in args)
                custom_argv0 = ft.get("argv0")
                if custom_argv0:
                    alt_bin_name = Path(str(custom_argv0)).name
                    alt_bin_path = work / alt_bin_name
                    if not alt_bin_path.exists():
                        shutil.copy2(exe_path, alt_bin_path)
                        os.chmod(alt_bin_path, 0o755)
                    invoke_bin = str(custom_argv0)
                else:
                    invoke_bin = f"./{exe_path.name}"
                cmd_display = f"{invoke_bin} {quoted_args}".rstrip() + " | cat -e"
                trace.append(
                    f"\n= Test {idx} ==================================================================="
                )
                trace.append(f"$> {invoke_bin} {quoted_args}".rstrip())
                try:
                    cprog_env = {
                        **os.environ,
                        **(
                            {"DT_CHECK_LEAKS": "1"}
                            if meta.get("check_leaks") is not False
                            else {}
                        ),
                        **(
                            {"DT_CHUNK_READ": "1"}
                            if bool(ft.get("chunk_read") or meta.get("chunk_read"))
                            else {}
                        ),
                    }
                    rproc = _run_isolated(
                        [invoke_bin, *args],
                        cwd=work,
                        env=cprog_env,
                        input_data=ft.get("stdin"),
                        timeout=2.0,
                    )
                except subprocess.TimeoutExpired:
                    trace.append(
                        "Command got killed by a Timeout (elapsed > 2.0s)\nGrade: 0"
                    )
                    return GradeReport(
                        subject_id,
                        False,
                        "Timeout",
                        "Timeout",
                        "\n".join(trace),
                        "",
                        oracle_info,
                        last_cmd=cmd_display,
                    )

                if len(rproc.stdout) > 262144 or len(rproc.stderr) > 262144:
                    trace.append("Output limit exceeded (>256 KB)\nGrade: 0")
                    return GradeReport(
                        subject_id,
                        False,
                        "Output limit exceeded (>256 KB)",
                        "Output limit exceeded",
                        "\n".join(trace),
                        "",
                        oracle_info,
                        last_cmd=cmd_display,
                    )
                if rproc.returncode != 0:
                    err_detail = (rproc.stderr or "").strip()
                    sig_name, sig_reason, is_fatal_mem_sig = (
                        classify_process_exit_status(
                            rproc.returncode, err_detail, False
                        )
                    )
                    if is_fatal_mem_sig:
                        cmd_str = f"./{exe_path.name} {quoted_args}".rstrip()
                        if err_detail and any(
                            k in err_detail
                            for k in (
                                "[REDZONE KO]",
                                "[LEAK KO]",
                                "[DOUBLE FREE KO]",
                                "[INVALID FREE KO]",
                                "[ARENA OWNERSHIP KO]",
                                "[TRACKING EXHAUSTED KO]",
                            )
                        ):
                            trace.append(err_detail)
                        trace.append(
                            f"Command '{cmd_str}' got killed by a {sig_name}\nGrade: 0"
                        )
                        return GradeReport(
                            subject_id,
                            False,
                            sig_name,
                            sig_reason,
                            "\n".join(trace),
                            "",
                            oracle_info,
                            last_cmd=cmd_display,
                        )

                # Enforce expected returncode or exit-0 on positive test cases (GRD-004, MUT-B01, MUT-B02)
                if exp_rc is not None:
                    if rproc.returncode != int(exp_rc):
                        trace.append(
                            f"Expected exit code {exp_rc}, got {rproc.returncode}\nDiff KO :(\nGrade: 0"
                        )
                        return GradeReport(
                            subject_id,
                            False,
                            "Diff KO :(",
                            f"Exit code {rproc.returncode} != {exp_rc}",
                            "\n".join(trace),
                            "",
                            oracle_info,
                            last_cmd=cmd_display,
                        )
                elif not exp_error_flag and exp_err is None and rproc.returncode != 0:
                    trace.append(
                        f"Non-zero exit code {rproc.returncode} on positive test case\nDiff KO :(\nGrade: 0"
                    )
                    return GradeReport(
                        subject_id,
                        False,
                        "Diff KO :(",
                        f"Non-zero exit code {rproc.returncode}",
                        "\n".join(trace),
                        "",
                        oracle_info,
                        last_cmd=cmd_display,
                    )

                trace.append(
                    f"$> diff -U 3 user_output_test{idx} test{idx}.output | cat -e"
                )
                if exp_out is not None and rproc.stdout != str(exp_out):
                    trace.append(
                        format_unified_diff(
                            str(exp_out),
                            rproc.stdout,
                            f"test{idx}.output",
                            f"user_output_test{idx}",
                        )
                    )
                    trace.append("\nDiff KO :(\nGrade: 0")
                    if oracle_info.get("why_moulinette_fails"):
                        trace.append(
                            f"\n[Moulinette Trap Diagnostic]: {oracle_info['why_moulinette_fails']}"
                        )
                    return GradeReport(
                        subject_id,
                        False,
                        "Diff KO :(",
                        "Diff KO :(",
                        "\n".join(trace),
                        oracle_info.get("why_moulinette_fails", ""),
                        oracle_info,
                        last_cmd=cmd_display,
                        expected_cat_e=_to_cat_e(str(exp_out)),
                        actual_cat_e=_to_cat_e(rproc.stdout),
                    )
                if exp_err is not None and rproc.stderr != str(exp_err):
                    trace.append(
                        format_unified_diff(
                            str(exp_err),
                            rproc.stderr,
                            f"test{idx}.stderr",
                            f"user_stderr_test{idx}",
                        )
                    )
                    trace.append("\nStderr Diff KO :(\nGrade: 0")
                    return GradeReport(
                        subject_id,
                        False,
                        "Diff KO :(",
                        "Stderr mismatch",
                        "\n".join(trace),
                        "",
                        oracle_info,
                        last_cmd=cmd_display,
                        expected_cat_e=_to_cat_e(str(exp_err)),
                        actual_cat_e=_to_cat_e(rproc.stderr),
                    )
                if exp_contains:
                    pieces = (
                        [exp_contains]
                        if isinstance(exp_contains, str)
                        else exp_contains
                    )
                    for piece in pieces:
                        if str(piece) not in rproc.stdout:
                            trace.append(
                                f"Missing expected output fragment: {piece!r} in {rproc.stdout!r}\nDiff KO :(\nGrade: 0"
                            )
                            return GradeReport(
                                subject_id,
                                False,
                                "Diff KO :(",
                                f"Missing {piece}",
                                "\n".join(trace),
                                "",
                                oracle_info,
                            )
                if (
                    exp_error_flag
                    and rproc.returncode == 0
                    and not rproc.stderr
                    and "error" not in rproc.stdout.lower()
                ):
                    trace.append(
                        "Expected non-zero exit code or error message\nDiff KO :(\nGrade: 0"
                    )
                    return GradeReport(
                        subject_id,
                        False,
                        "Diff KO :(",
                        "Expected error exit",
                        "\n".join(trace),
                        "",
                        oracle_info,
                    )
                trace.append("\nDiff OK :D")

            # Strict Gate 4 torture checks for c_program: malloc() NULL failure & 1-byte stdin read().
            if strict and fixed_tests:
                direct_tests = [ft for ft in fixed_tests if "python_harness" not in ft]
                if (
                    direct_tests
                    and (whitelist is None or "malloc" in (whitelist or []))
                    and meta.get("null_check") is not False
                ):
                    for ft in direct_tests[:2]:
                        if ft.get("map_content") is not None:
                            (work / "MAP_FILE").write_text(
                                str(ft["map_content"]), encoding="utf-8"
                            )
                        for rel_f, f_content in (ft.get("files") or {}).items():
                            fp = work / rel_f
                            fp.parent.mkdir(parents=True, exist_ok=True)
                            fp.write_text(str(f_content), encoding="utf-8")
                        n_args = [str(a) for a in (ft.get("args") or [])]
                        n_bin = str(ft.get("argv0") or f"./{exe_path.name}")
                        for fail_at in ("1", "2"):
                            n_env = {
                                **os.environ,
                                "DT_FAIL_MALLOC_AT": fail_at,
                                "DT_CHECK_LEAKS": "0",
                            }
                            try:
                                nproc = _run_isolated(
                                    [n_bin, *n_args],
                                    cwd=work,
                                    env=n_env,
                                    input_data=ft.get("stdin"),
                                    timeout=2.0,
                                )
                            except subprocess.TimeoutExpired:
                                trace.append(
                                    f"[Strict Mode — null_check KO]: Timeout under DT_FAIL_MALLOC_AT={fail_at}\nGrade: 0"
                                )
                                return GradeReport(
                                    subject_id,
                                    False,
                                    "Strict KO: null_check (Segfault on malloc NULL)",
                                    "Timeout when malloc returned NULL",
                                    "\n".join(trace),
                                    "Always check `if (!ptr) return ;` immediately after `malloc()`.",
                                    oracle_info,
                                )
                            if nproc.returncode < 0 or nproc.returncode in {43, 44, 46}:
                                trace.append(
                                    f"\n[Strict Mode — null_check KO]: Crashed (rc={nproc.returncode}) when malloc #{fail_at} returned NULL!\nGrade: 0"
                                )
                                return GradeReport(
                                    subject_id,
                                    False,
                                    "Strict KO: null_check (Segfault on malloc NULL)",
                                    "Unprotected malloc (segfault when malloc returns NULL)",
                                    "\n".join(trace),
                                    "Always check `if (!ptr) return ;` immediately after `malloc()`.",
                                    oracle_info,
                                )
                    trace.append("[Strict Mode]: malloc null_check: OK!")

                stdin_tests = [
                    ft
                    for ft in direct_tests
                    if isinstance(ft.get("stdin"), str)
                    and len(str(ft.get("stdin"))) > 0
                ]
                # Apply automatic 1-byte stdin chunking by default for Piscine C programs while requiring opt-in config or DT_STRICT_CHUNK_READ=1 on exam fixtures.
                enable_chunk_read = bool(
                    meta.get("chunk_read") is True
                    or tests_cfg.get("chunk_read") is True
                    or any(ft.get("chunk_read") for ft in stdin_tests)
                    or os.environ.get("DT_STRICT_CHUNK_READ") == "1"
                    or (not is_exam and meta.get("chunk_read") is not False)
                )
                if (
                    stdin_tests
                    and (whitelist is None or "read" in (whitelist or []))
                    and enable_chunk_read
                ):
                    for ft in stdin_tests[:2]:
                        for rel_f, f_content in (ft.get("files") or {}).items():
                            fp = work / rel_f
                            fp.parent.mkdir(parents=True, exist_ok=True)
                            fp.write_text(str(f_content), encoding="utf-8")
                        c_args = [str(a) for a in (ft.get("args") or [])]
                        c_bin = str(ft.get("argv0") or f"./{exe_path.name}")
                        c_env = {
                            **os.environ,
                            "DT_CHUNK_READ": "1",
                            **(
                                {"DT_CHECK_LEAKS": "1"}
                                if meta.get("check_leaks") is not False
                                else {}
                            ),
                        }
                        try:
                            cproc_chunk = _run_isolated(
                                [c_bin, *c_args],
                                cwd=work,
                                env=c_env,
                                input_data=ft.get("stdin"),
                                timeout=2.5,
                            )
                        except subprocess.TimeoutExpired:
                            trace.append(
                                "\n[Strict Mode — chunked_read KO]: Timeout under 1-byte stdin read()\nGrade: 0"
                            )
                            return GradeReport(
                                subject_id,
                                False,
                                "Strict KO: chunked_read (Short read() on stdin failed)",
                                "Timeout under 1-byte read() chunking",
                                "\n".join(trace),
                                "Loop `while ((r = read(0, buf, n)) > 0)` instead of assuming a single `read()` fills the buffer.",
                                oracle_info,
                            )
                        c_sig, c_rsn, c_fatal = classify_process_exit_status(
                            cproc_chunk.returncode,
                            (cproc_chunk.stderr or "").strip(),
                            False,
                        )
                        if c_fatal:
                            trace.append(
                                f"\n[Strict Mode — chunked_read KO]: {c_sig} ({c_rsn}) under 1-byte stdin read()\nGrade: 0"
                            )
                            return GradeReport(
                                subject_id,
                                False,
                                "Strict KO: chunked_read (Short read() on stdin failed)",
                                f"{c_sig} under 1-byte read() chunking",
                                "\n".join(trace),
                                "Loop `read()` until EOF and handle partial buffers.",
                                oracle_info,
                            )
                        c_exp = (
                            ft.get("stdout")
                            if ft.get("stdout") is not None
                            else (
                                ft.get("expected")
                                if ft.get("expected") is not None
                                else ft.get("expected_stdout")
                            )
                        )
                        if c_exp is not None and cproc_chunk.stdout != str(c_exp):
                            trace.append(
                                format_unified_diff(
                                    str(c_exp),
                                    cproc_chunk.stdout,
                                    "expected_chunked_stdin",
                                    "user_chunked_stdin",
                                )
                            )
                            trace.append(
                                "\n[Strict Mode — chunked_read KO]: Output mismatch under 1-byte stdin read()\nGrade: 0"
                            )
                            return GradeReport(
                                subject_id,
                                False,
                                "Strict KO: chunked_read (Short read() on stdin failed)",
                                "Output mismatch under 1-byte stdin read()",
                                "\n".join(trace),
                                "Do not assume one `read()` reads an entire line or file; loop until `read() == 0`.",
                                oracle_info,
                            )
                    trace.append("[Strict Mode]: stdin chunked_read check: OK!")

        # DEF-013 Guardrail: NEVER award 100/100 if 0 tests were executed!
        if tests_executed == 0:
            trace.append(
                "\nConfiguration Error: No test suite defined (0 tests executed)\nGrade: 0"
            )
            return GradeReport(
                subject_id,
                False,
                "Configuration Error: No test suite defined",
                "0 tests executed",
                "\n".join(trace),
                "",
                oracle_info,
            )

        trace.append(
            "\n= Final grade: 100 ============================================================="
        )
        return GradeReport(
            subject_id, True, "OK :)", "OK :)", "\n".join(trace), "", oracle_info
        )


def grade_subject(
    kit_root: Path,
    subject_id: str,
    submit_dir: Path,
    *,
    is_exam: bool = False,
    strict: bool = False,
    enforce_norm: bool | None = None,
    subj_dir_override: Path | None = None,
    git_log_text: str = "",
    reveal_tests: bool = False,
) -> GradeReport:
    """Grade a 42/1337 exercise submission and return a structured GradeReport."""
    sink: list[dict[str, int] | None] = [None]
    _GRADER_TLS.sink = sink
    _grade_subject_inner._tls_sink = sink  # type: ignore[attr-defined]
    rep = _grade_subject_inner(
        kit_root,
        subject_id,
        submit_dir,
        is_exam=is_exam,
        strict=strict,
        enforce_norm=enforce_norm,
        subj_dir_override=subj_dir_override,
        git_log_text=git_log_text,
        reveal_tests=reveal_tests,
    )
    if rep.arena_stats is None and sink[0] is not None:
        rep.arena_stats = sink[0]
    rep.trace_text = fit_trace_section_bars(rep.trace_text)
    return rep


TRACE_MAX_COLS = 79
_TRACE_BAR_RE = re.compile(r"^(= .*? )(=+)$")


def fit_trace_section_bars(trace_text: str, max_cols: int = TRACE_MAX_COLS) -> str:
    """Trim the '=' fill of '= Title ====' section bars to ``max_cols`` columns.

    Bars are emitted from hardcoded literals across every grading route; trimming
    once here keeps traces inside an 80-column terminal without touching titles.
    """
    out: list[str] = []
    for line in trace_text.split("\n"):
        match = _TRACE_BAR_RE.match(line)
        if match and len(line) > max_cols:
            fill = max(3, max_cols - len(match.group(1)))
            line = match.group(1) + "=" * fill
        out.append(line)
    return "\n".join(out)

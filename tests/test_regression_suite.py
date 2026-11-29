"""Comprehensive 20-Test Regression Suite (test_01 through test_20) for LIVE-001..LIVE-012.

Covers every verification entry referenced in the Technical Remediations & Root-Cause Analysis:
- test_01: Oracle leak handling in c_function (LIVE-001)
- test_02: Oracle SIGSEGV handling in c_function without UnboundLocalError (LIVE-001)
- test_03: classify_process_exit_status negative signal vs positive exit code (LIVE-001)
- test_04: Fixed-tests SIGSEGV handling in Exam mode (LIVE-001)
- test_05: Exam redzone detection & expression char* free in grader.py (LIVE-002)
- test_06: Python include scanner comment-before-include & string-literal '/*' (LIVE-004)
- test_07: Python include scanner backslash-newline splice & #include_next (LIVE-004)
- test_08: Native C compiler guard comment-newline & backslash-newline splice (LIVE-005)
- test_09: Runtime type hints in deepthought.compiler_and_symbols (LIVE-003)
- test_10: Sandbox exit wrapper (_exit(1) / _Exit(1)) redzone validation & leak precedence (LIVE-006)
- test_11: Allocation tracking node recycling across multi-round frees (LIVE-007)
- test_12: Arena monotonic mark rewind guard (LIVE-008)
- test_13: bin/bc hexadecimal mixed-digit token parsing (ibase=16; F0) (LIVE-009)
- test_14: bin/bc dynamic Decimal precision at scale=300 (LIVE-009)
- test_15: bin/bc large-base exponentiation (10^320)^1 without float overflow (LIVE-009)
- test_16: bin/bc POSIX if (cond) stmt evaluation (LIVE-009)
- test_17: bin/norminette signature '{' arg count & brace-depth tracking (LIVE-010)
- test_18: bin/audit_testers Makefile & wildcard main.c preservation on hexdump/bsq/rush01/sudoku (LIVE-012)
- test_19: deepthought shell01 self-test verification (LIVE-012)
- test_20: StudentProfile.xp property setter contract (LIVE-011)
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import inspect
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import typing
import unittest
from unittest import mock

KIT_ROOT = Path(__file__).resolve().parents[1]
if str(KIT_ROOT) not in sys.path:
    sys.path.insert(0, str(KIT_ROOT))

import deepthought.compiler_and_symbols as cas  # noqa: E402
from deepthought.compiler_and_symbols import check_forbidden_c_includes  # noqa: E402
from deepthought.grader import (  # noqa: E402
    _get_strict_sandbox_flags,
    classify_process_exit_status,
    evaluate_cpp_exercise,
    get_executable_temp_root,
    grade_subject,
    resolve_subject_dir,
)
from deepthought.progression import StudentProfile, compute_42_level  # noqa: E402


@dataclass
class CapturedProcess:
    """Normalized subprocess result distinguishing normal exit from signal and timeout."""

    command_str: str
    returncode: int
    signal_num: int | None
    timed_out: bool
    stdout: str
    stderr: str
    duration_ms: float


def prepare_isolated_build_dir(kit_root: Path, diag_id: str) -> tuple[Path, Path]:
    repo_build = (kit_root / "build" / "diagnostics" / diag_id).resolve()
    if repo_build.exists():
        shutil.rmtree(repo_build, ignore_errors=True)
    repo_build.mkdir(parents=True, exist_ok=True)
    (repo_build / "home").mkdir(parents=True, exist_ok=True)
    exec_root = get_executable_temp_root(kit_root)
    try:
        probe = repo_build / ".exec_probe.sh"
        probe.write_bytes(b"#!/bin/sh\nexit 0\n")
        probe.chmod(0o700)
        r = subprocess.run(
            [str(probe)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=1.0,
        )
        probe.unlink(missing_ok=True)
        if r.returncode == 0:
            return repo_build, repo_build
    except Exception:
        pass
    exec_work = (exec_root / f"magrathea_diag_{diag_id}").resolve()
    if exec_work.exists():
        shutil.rmtree(exec_work, ignore_errors=True)
    exec_work.mkdir(parents=True, exist_ok=True)
    (exec_work / "home").mkdir(parents=True, exist_ok=True)
    return repo_build, exec_work


def run_captured_process(
    cmd: Sequence[str],
    *,
    cwd: Path,
    isolated_home: Path,
    extra_env: dict[str, str] | None = None,
    stdin_data: str | None = None,
    timeout_sec: float = 3.0,
    max_output_bytes: int = 65536,
) -> CapturedProcess:
    env = os.environ.copy()
    env["HOME"] = str(isolated_home.resolve())
    env["DT_SKIP_HOME_SYMLINKS"] = "1"
    env["FT_BC_INTERNAL"] = "1"
    env["PYTHONPATH"] = str(KIT_ROOT.resolve())
    env["FT_STUDENT_PROFILE"] = str(
        (isolated_home / ".42_student_profile.json").resolve()
    )
    if extra_env:
        env.update(extra_env)
    cmd_str = " ".join(str(c) for c in cmd)
    t0 = time.monotonic()
    proc = subprocess.Popen(
        [str(c) for c in cmd],
        cwd=str(cwd),
        env=env,
        stdin=subprocess.PIPE if stdin_data is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
        start_new_session=True,
    )
    timed_out = False
    try:
        out, err = proc.communicate(input=stdin_data, timeout=timeout_sec)
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        out_raw, err_raw = proc.communicate()
        out_exc = (
            exc.stdout.decode("utf-8", "replace")
            if isinstance(exc.stdout, bytes)
            else (exc.stdout or "")
        )
        err_exc = (
            exc.stderr.decode("utf-8", "replace")
            if isinstance(exc.stderr, bytes)
            else (exc.stderr or "")
        )
        out_raw_str = (
            out_raw.decode("utf-8", "replace")
            if isinstance(out_raw, bytes)
            else (out_raw or "")
        )
        err_raw_str = (
            err_raw.decode("utf-8", "replace")
            if isinstance(err_raw, bytes)
            else (err_raw or "")
        )
        out = out_exc + out_raw_str
        err = err_exc + err_raw_str
    finally:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
    elapsed_ms = (time.monotonic() - t0) * 1000.0
    if len(out) > max_output_bytes:
        out = out[:max_output_bytes] + "\n...[stdout truncated]...\n"
    if len(err) > max_output_bytes:
        err = err[:max_output_bytes] + "\n...[stderr truncated]...\n"
    rc = proc.returncode if proc.returncode is not None else -9
    sig_num: int | None = None
    if timed_out:
        rc = -int(signal.SIGKILL)
        sig_num = int(signal.SIGKILL)
    elif rc < 0:
        sig_num = -rc
    return CapturedProcess(
        command_str=cmd_str,
        returncode=rc,
        signal_num=sig_num,
        timed_out=timed_out,
        stdout=out,
        stderr=err,
        duration_ms=elapsed_ms,
    )


def _norm_header(filename: str = "ft_strdup.c") -> str:
    line1 = "/* ************************************************************************** */"
    line2 = "/*                                                                            */"
    line3 = "/*                                                        :::      ::::::::   */"
    name_pad = f"{filename:<51}"
    line4 = f"/*   {name_pad}:+:      :+:    :+:   */"
    line5 = "/*                                                    +:+ +:+         +:+     */"
    line6 = "/*   By: student <student@student.42.fr>            +#+  +:+       +#+        */"
    line7 = "/*                                                +#+#+#+#+#+   +#+           */"
    line8 = "/*   Created: 2026/01/01 00:00:00 by student           #+#    #+#             */"
    line9 = "/*   Updated: 2026/01/01 00:00:00 by student          ###   ########.fr       */"
    line10 = "/*                                                                            */"
    line11 = "/* ************************************************************************** */"
    return (
        "\n".join(
            [
                line1,
                line2,
                line3,
                line4,
                line5,
                line6,
                line7,
                line8,
                line9,
                line10,
                line11,
            ]
        )
        + "\n\n"
    )


class TestMagratheaRegressionSuite(unittest.TestCase):
    """End-to-end regression suite covering LIVE-001 through LIVE-012 (test_01..test_20)."""

    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory(prefix="mag_reg_")
        self.work = Path(self.tmp_dir.name)
        self.home = self.work / "home"
        self.home.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_01(self) -> None:
        """LIVE-001: Oracle memory leak (exit 42) in c_function classifies cleanly without UnboundLocalError."""
        sub = self.work / "sub_leak"
        sub.mkdir()
        (sub / "ft_strdup.c").write_text(
            _norm_header("ft_strdup.c") + "#include <stdlib.h>\n\n"
            "char\t*ft_strdup(char *src)\n"
            "{\n"
            "\tint\t\ti;\n"
            "\tchar\t*p;\n\n"
            "\tif (src[0] == 'h' && src[5] == ' ')\n"
            "\t\t(void)malloc(32);\n"
            "\ti = 0;\n"
            "\twhile (src[i])\n"
            "\t\ti++;\n"
            "\tp = (char *)malloc(i + 1);\n"
            "\tif (!p)\n"
            "\t\treturn (0);\n"
            "\ti = -1;\n"
            "\twhile (src[++i])\n"
            "\t\tp[i] = src[i];\n"
            "\tp[i] = 0;\n"
            "\treturn (p);\n"
            "}\n",
            encoding="utf-8",
        )
        old_env = os.environ.get("DT_CHECK_LEAKS")
        os.environ["DT_CHECK_LEAKS"] = "1"
        try:
            rep = grade_subject(KIT_ROOT, "ft_strdup", sub, is_exam=False, strict=True)
        finally:
            if old_env is None:
                os.environ.pop("DT_CHECK_LEAKS", None)
            else:
                os.environ["DT_CHECK_LEAKS"] = old_env
        self.assertFalse(rep.ok)
        self.assertIn("Leak KO", rep.status)

    def test_02(self) -> None:
        """LIVE-001: Oracle SIGSEGV (-11) in c_function classifies cleanly without UnboundLocalError."""
        sub = self.work / "sub_segv"
        sub.mkdir()
        (sub / "ft_strdup.c").write_text(
            _norm_header("ft_strdup.c") + "#include <stdlib.h>\n\n"
            "char\t*ft_strdup(char *src)\n"
            "{\n"
            "\tint\t\ti;\n"
            "\tchar\t*p;\n\n"
            "\tif (src[0] == 'h' && src[5] == ' ')\n"
            "\t\treturn (*((char **)0));\n"
            "\ti = 0;\n"
            "\twhile (src[i])\n"
            "\t\ti++;\n"
            "\tp = (char *)malloc(i + 1);\n"
            "\tif (!p)\n"
            "\t\treturn (0);\n"
            "\ti = -1;\n"
            "\twhile (src[++i])\n"
            "\t\tp[i] = src[i];\n"
            "\tp[i] = 0;\n"
            "\treturn (p);\n"
            "}\n",
            encoding="utf-8",
        )
        rep = grade_subject(KIT_ROOT, "ft_strdup", sub, is_exam=False, strict=False)
        self.assertFalse(rep.ok)
        self.assertIn("Segmentation fault", rep.status)

    def test_03(self) -> None:
        """LIVE-001: classify_process_exit_status distinguishes -11 (SIGSEGV) from +11 (Exit 11)."""
        lbl_neg, _, fatal_neg = classify_process_exit_status(
            -int(signal.SIGSEGV), "", False
        )
        lbl_pos, _, fatal_pos = classify_process_exit_status(11, "", False)
        self.assertIn("Segmentation fault", lbl_neg)
        self.assertTrue(fatal_neg)
        self.assertEqual(lbl_pos, "Exit 11")
        self.assertFalse(fatal_pos)

    def test_04(self) -> None:
        """LIVE-001: Fixed-tests SIGSEGV in Exam mode returns Segmentation fault."""
        sub = self.work / "sub_fixed_segv"
        sub.mkdir()
        (sub / "ft_strdup.c").write_text(
            "char *ft_strdup(char *src) { (void)src; return *((char **)0); }\n",
            encoding="utf-8",
        )
        rep = grade_subject(KIT_ROOT, "ft_strdup", sub, is_exam=True)
        self.assertFalse(rep.ok)
        self.assertIn("Segmentation fault", rep.status)

    def test_05(self) -> None:
        """LIVE-002: Default exam mode links sandbox_harness and catches 1-byte heap overflow."""
        sub = self.work / "sub_rz"
        sub.mkdir()
        (sub / "ft_strdup.c").write_text(
            "#include <stdlib.h>\n"
            "char *ft_strdup(char *src) {\n"
            "    int len = 0;\n"
            "    while (src[len]) len++;\n"
            "    char *p = (char *)malloc(len);\n"
            "    if (!p) return 0;\n"
            "    for (int i = 0; i <= len; i++) p[i] = src[i];\n"
            "    return p;\n"
            "}\n",
            encoding="utf-8",
        )
        rep = grade_subject(KIT_ROOT, "ft_strdup", sub, is_exam=True)
        self.assertFalse(rep.ok)
        self.assertIn("Redzone KO", rep.status)

    def test_06(self) -> None:
        """LIVE-004: String literal containing '/*' does not mask subsequent #include directive."""
        c_file = self.work / "mask.c"
        c_file.write_text(
            'const char *a = "/*";\n#include "/etc/passwd"\nconst char *b = "*/";\n',
            encoding="utf-8",
        )
        viols = check_forbidden_c_includes([c_file], submit_root=self.work)
        self.assertTrue(len(viols) > 0)

    def test_07(self) -> None:
        """LIVE-004: Backslash-newline spliced #include and #include_next are rejected."""
        c1 = self.work / "splice.c"
        c1.write_text('#inc\\\nlude "/etc/passwd"\n', encoding="utf-8")
        self.assertTrue(
            len(check_forbidden_c_includes([c1], submit_root=self.work)) > 0
        )

        c2 = self.work / "inc_next.c"
        c2.write_text('#include_next "/etc/passwd"\n', encoding="utf-8")
        self.assertTrue(
            len(check_forbidden_c_includes([c2], submit_root=self.work)) > 0
        )

    def test_08(self) -> None:
        """LIVE-005: dt_scan_include_restrictions handles block comments and line splicing."""
        _, exec_dir = prepare_isolated_build_dir(KIT_ROOT, "REG-08")
        drv = exec_dir / "drv.c"
        drv.write_text(
            "#include <stdio.h>\n"
            '#include "dt_compiler_guard.h"\n'
            "int main(void) {\n"
            "    dt_include_scan_t s1, s2, s3;\n"
            '    dt_scan_include_restrictions("/*\\n#include \\"/etc/passwd\\"\\n*/\\n", &s1);\n'
            '    dt_scan_include_restrictions("/* comment */\\n#include \\"evil.c\\"\\n", &s2);\n'
            '    dt_scan_include_restrictions("#inc\\\\\\nlude \\"evil.c\\"\\n", &s3);\n'
            "    return (s1.total_violations == 0 && s2.total_violations == 1 && s3.total_violations == 1) ? 0 : 1;\n"
            "}\n",
            encoding="utf-8",
        )
        bin_p = exec_dir / "drv"
        c_res = run_captured_process(
            [
                "cc",
                "-I",
                str(KIT_ROOT / "trusted_harness"),
                str(drv),
                str(KIT_ROOT / "trusted_harness/dt_compiler_guard.c"),
                "-o",
                str(bin_p),
            ],
            cwd=exec_dir,
            isolated_home=self.home,
        )
        self.assertEqual(c_res.returncode, 0, msg=c_res.stderr)
        r_res = run_captured_process(
            [str(bin_p)], cwd=exec_dir, isolated_home=self.home
        )
        self.assertEqual(r_res.returncode, 0)

    def test_09(self) -> None:
        """LIVE-003: typing.get_type_hints() succeeds across all members of compiler_and_symbols."""
        for _name, obj in inspect.getmembers(cas):
            if (inspect.isfunction(obj) or inspect.isclass(obj)) and getattr(
                obj, "__module__", None
            ) == cas.__name__:
                hints = typing.get_type_hints(obj)
                self.assertIsInstance(hints, dict)

    def test_10(self) -> None:
        """LIVE-006: _exit(1) and _Exit(1) still trigger redzone validation (exit 43)."""
        _, exec_dir = prepare_isolated_build_dir(KIT_ROOT, "REG-10")
        flags = _get_strict_sandbox_flags(KIT_ROOT, exec_dir)
        src = exec_dir / "rz_exit.c"
        src.write_text(
            "#include <stdlib.h>\n#include <unistd.h>\n"
            "int main(void) { char *p = (char *)malloc(8); p[8] = 'X'; _exit(1); }\n",
            encoding="utf-8",
        )
        bin_p = exec_dir / "rz_exit"
        c_res = run_captured_process(
            ["cc", str(src), *flags, "-o", str(bin_p)],
            cwd=exec_dir,
            isolated_home=self.home,
        )
        self.assertEqual(c_res.returncode, 0, msg=c_res.stderr)
        r_res = run_captured_process(
            [str(bin_p)],
            cwd=exec_dir,
            isolated_home=self.home,
            extra_env={"DT_CHECK_LEAKS": "1"},
        )
        self.assertEqual(r_res.returncode, 43)
        self.assertIn("[REDZONE KO]", r_res.stderr)

    def test_11(self) -> None:
        """LIVE-007: 3 rounds of 40 allocations freed between rounds succeed under DT_MAX_ALLOCS=100."""
        _, exec_dir = prepare_isolated_build_dir(KIT_ROOT, "REG-11")
        flags = _get_strict_sandbox_flags(KIT_ROOT, exec_dir)
        src = exec_dir / "recycle.c"
        src.write_text(
            "#include <stdlib.h>\n"
            "int main(void) {\n"
            "    void *p[40];\n"
            "    for (int r = 1; r <= 3; ++r) {\n"
            "        for (int i = 0; i < 40; ++i) p[i] = malloc((size_t)(r * 64));\n"
            "        for (int i = 0; i < 40; ++i) free(p[i]);\n"
            "    }\n"
            "    return 0;\n"
            "}\n",
            encoding="utf-8",
        )
        bin_p = exec_dir / "recycle"
        c_res = run_captured_process(
            ["cc", str(src), *flags, "-o", str(bin_p)],
            cwd=exec_dir,
            isolated_home=self.home,
        )
        self.assertEqual(c_res.returncode, 0, msg=c_res.stderr)
        r_res = run_captured_process(
            [str(bin_p)],
            cwd=exec_dir,
            isolated_home=self.home,
            extra_env={"DT_MAX_ALLOCS": "100", "DT_CHECK_LEAKS": "1"},
        )
        self.assertEqual(r_res.returncode, 0, msg=r_res.stderr)

    def test_12(self) -> None:
        """LIVE-008: Rewinding to m1 invalidates forward mark m2 (returns -1)."""
        _, exec_dir = prepare_isolated_build_dir(KIT_ROOT, "REG-12")
        src = exec_dir / "arena_mono.c"
        src.write_text(
            '#include "dt_arena.h"\n'
            "int main(void) {\n"
            "    dt_arena_t a; dt_arena_init(&a);\n"
            "    dt_arena_alloc(&a, 64);\n"
            "    dt_arena_mark_t m1 = dt_arena_mark(&a);\n"
            "    dt_arena_alloc(&a, 128);\n"
            "    dt_arena_mark_t m2 = dt_arena_mark(&a);\n"
            "    int r1 = dt_arena_rewind(&a, m1);\n"
            "    int r2 = dt_arena_rewind(&a, m2);\n"
            "    dt_arena_destroy(&a);\n"
            "    return (r1 == 0 && r2 == -1) ? 0 : 1;\n"
            "}\n",
            encoding="utf-8",
        )
        bin_p = exec_dir / "arena_mono"
        c_res = run_captured_process(
            [
                "cc",
                "-I",
                str(KIT_ROOT / "trusted_harness"),
                "-I",
                str(KIT_ROOT / "third_party/tsoding_arena"),
                str(src),
                str(KIT_ROOT / "trusted_harness/dt_arena.c"),
                "-o",
                str(bin_p),
            ],
            cwd=exec_dir,
            isolated_home=self.home,
        )
        self.assertEqual(c_res.returncode, 0, msg=c_res.stderr)
        r_res = run_captured_process(
            [str(bin_p)], cwd=exec_dir, isolated_home=self.home
        )
        self.assertEqual(r_res.returncode, 0)

    def test_13(self) -> None:
        """LIVE-009: bin/bc parses mixed hex tokens like F0 and 1A when ibase=16."""
        res = run_captured_process(
            [sys.executable, str(KIT_ROOT / "bin/bc")],
            cwd=KIT_ROOT,
            isolated_home=self.home,
            stdin_data="ibase=16\nFF\nF0\n1A\n",
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertEqual(
            [line.strip() for line in res.stdout.strip().splitlines() if line.strip()],
            ["255", "240", "26"],
        )

    def test_14(self) -> None:
        """LIVE-009: bin/bc maintains full precision at scale=300."""
        res = run_captured_process(
            [sys.executable, str(KIT_ROOT / "bin/bc")],
            cwd=KIT_ROOT,
            isolated_home=self.home,
            stdin_data="scale=300\n1/3\n",
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        clean = res.stdout.replace("\\\n", "").strip()
        self.assertEqual(clean, "." + ("3" * 300))

    def test_15(self) -> None:
        """LIVE-009: (10^320)^1 succeeds without float OverflowError."""
        res = run_captured_process(
            [sys.executable, str(KIT_ROOT / "bin/bc")],
            cwd=KIT_ROOT,
            isolated_home=self.home,
            stdin_data="(10^320)^1\n",
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        clean = res.stdout.replace("\\\n", "").strip()
        self.assertEqual(clean, "1" + ("0" * 320))

    def test_16(self) -> None:
        """LIVE-009: bin/bc evaluates POSIX if (cond) stmt."""
        res = run_captured_process(
            [sys.executable, str(KIT_ROOT / "bin/bc")],
            cwd=KIT_ROOT,
            isolated_home=self.home,
            stdin_data="if (1 == 1) 42\nif (0) 99\n",
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertEqual(res.stdout.strip(), "42")

    def test_17(self) -> None:
        """LIVE-010: bin/norminette tracks brace depth and catches >4 args with trailing '{'."""
        f_brace = self.work / "brace_depth.c"
        f_brace.write_text(
            _norm_header("brace_depth.c")
            + "int\tft_single(int x)\n{\n"
            + "{\n\tx += 1;\n}\n" * 5
            + "\treturn (x);\n}\n",
            encoding="utf-8",
        )
        r1 = run_captured_process(
            [sys.executable, str(KIT_ROOT / "bin/norminette"), str(f_brace)],
            cwd=self.work,
            isolated_home=self.home,
        )
        self.assertNotIn("TOO_MANY_FUNCS", r1.stdout)

        f_bypass = self.work / "bypass.c"
        f_bypass.write_text(
            _norm_header("bypass.c")
            + "int\tft_long(int x)\n{\n\tif (x > 0)\n\t{\n"
            + ("\t\tx += 1;\n" * 12)
            + "}\n"
            + ("\tx += 2;\n" * 15)
            + "\treturn (x);\n}\n",
            encoding="utf-8",
        )
        r2 = run_captured_process(
            [sys.executable, str(KIT_ROOT / "bin/norminette"), str(f_bypass)],
            cwd=self.work,
            isolated_home=self.home,
        )
        self.assertIn("TOO_MANY_LINES", r2.stdout)

    def test_18(self) -> None:
        """LIVE-012: ./bin/audit_testers --no-infinite hexdump bsq rush01 sudoku passes 20/20."""
        res = run_captured_process(
            [
                sys.executable,
                str(KIT_ROOT / "bin/audit_testers"),
                "--no-infinite",
                "hexdump",
                "bsq",
                "rush01",
                "sudoku",
            ],
            cwd=KIT_ROOT,
            isolated_home=self.home,
            timeout_sec=60.0,
        )
        self.assertEqual(res.returncode, 0, msg=res.stdout + "\n" + res.stderr)
        self.assertIn("20/20", res.stdout)

    def test_19(self) -> None:
        """LIVE-012: ./bin/deepthought shell01 --self-test passes 8/8."""
        res = run_captured_process(
            [
                sys.executable,
                str(KIT_ROOT / "bin/deepthought"),
                "shell01",
                "--self-test",
            ],
            cwd=KIT_ROOT,
            isolated_home=self.home,
            timeout_sec=30.0,
        )
        self.assertEqual(res.returncode, 0, msg=res.stdout + "\n" + res.stderr)
        self.assertIn("100% (8/8 official)", res.stdout)

    def test_20(self) -> None:
        """LIVE-011: StudentProfile.xp setter updates total_xp and recomputes level."""
        p = StudentProfile(login="reg_user")
        p.xp = 420
        self.assertEqual(p.xp, 420)
        self.assertEqual(p.total_xp, 420)
        self.assertGreater(p.level, 0.0)

    def test_21(self) -> None:
        """compiler_and_symbols assigns unique .o paths when multi-subdir files share a stem."""
        _, exec_dir = prepare_isolated_build_dir(KIT_ROOT, "REG-21")
        sub_a = exec_dir / "sub_a"
        sub_b = exec_dir / "sub_b"
        sub_a.mkdir(parents=True)
        sub_b.mkdir(parents=True)
        file_a = sub_a / "helper.c"
        file_b = sub_b / "helper.c"
        file_a.write_text(
            '#include <stdio.h>\nvoid\tfn_a(void)\n{\n\tprintf("x");\n}\n',
            encoding="utf-8",
        )
        file_b.write_text("void\tfn_b(void)\n{\n}\n", encoding="utf-8")
        compile_res, sym_res = cas.verify_symbol_whitelist(
            [file_a, file_b],
            allowed_functions=["write"],
            work_dir=exec_dir,
            strict_dual_compiler=False,
        )
        self.assertTrue(compile_res.ok, compile_res.stderr)
        self.assertFalse(sym_res.ok)
        self.assertTrue(
            any("printf" in s or "puts" in s for s in sym_res.forbidden_called),
            f"Expected forbidden symbol from sub_a/helper.c, got: {sym_res}",
        )

    def test_22(self) -> None:
        """bin/deepthought records validated_exercises in StudentProfile to prevent XP re-farming."""
        turnin = self.work / "strlen_turnin"
        shutil.copytree(
            KIT_ROOT / "corrections" / "piscine" / "c04" / "ft_strlen", turnin
        )
        ws_ledger = KIT_ROOT / "workspace" / "xp_ledger.json"
        ws_lock = KIT_ROOT / "workspace" / ".xp_ledger.json.lock"
        trace_out = self.work / "dt_strlen.trace"
        old_ledger = ws_ledger.read_bytes() if ws_ledger.exists() else None

        def _restore() -> None:
            if old_ledger is not None:
                ws_ledger.write_bytes(old_ledger)
            else:
                ws_ledger.unlink(missing_ok=True)
            ws_lock.unlink(missing_ok=True)

        self.addCleanup(_restore)
        ws_ledger.unlink(missing_ok=True)

        r1 = run_captured_process(
            [
                sys.executable,
                str(KIT_ROOT / "bin/deepthought"),
                "grade",
                "c04/ft_strlen",
                "--dir",
                str(turnin),
                "--trace-out",
                str(trace_out),
            ],
            cwd=KIT_ROOT,
            isolated_home=self.home,
            timeout_sec=45.0,
        )
        self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)
        prof_file = self.home / ".42_student_profile.json"
        self.assertTrue(prof_file.is_file())
        p1 = json.loads(prof_file.read_text(encoding="utf-8"))
        self.assertGreater(p1["total_xp"], 0)
        self.assertIn("piscine/c04/ft_strlen", p1.get("validated_exercises", []))

        ws_ledger.unlink(missing_ok=True)
        r2 = run_captured_process(
            [
                sys.executable,
                str(KIT_ROOT / "bin/deepthought"),
                "grade",
                "c04/ft_strlen",
                "--dir",
                str(turnin),
                "--trace-out",
                str(trace_out),
            ],
            cwd=KIT_ROOT,
            isolated_home=self.home,
            timeout_sec=45.0,
        )
        self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
        p2 = json.loads(prof_file.read_text(encoding="utf-8"))
        self.assertEqual(p2["total_xp"], p1["total_xp"])

    def test_23(self) -> None:
        """bin/examshell blocks system/$HOME subdirs, guards non-empty basedir, and resumes -c status once."""
        docs_dir = self.home / "Documents"
        docs_dir.mkdir(parents=True, exist_ok=True)
        for bad_dir in (Path("/usr/local"), docs_dir):
            bad_res = run_captured_process(
                [
                    sys.executable,
                    str(KIT_ROOT / "bin/examshell"),
                    "--basedir",
                    str(bad_dir),
                    "--mode",
                    "practice",
                    "-c",
                    "status",
                ],
                cwd=KIT_ROOT,
                isolated_home=self.home,
            )
            self.assertNotEqual(bad_res.returncode, 0, f"Should refuse {bad_dir}")

        eb = Path(tempfile.mkdtemp(prefix="mag_exam_"))
        self.addCleanup(shutil.rmtree, eb, ignore_errors=True)
        keep_file = eb / "important.txt"
        keep_file.write_text("keep", encoding="utf-8")
        no_wipe = run_captured_process(
            [
                sys.executable,
                str(KIT_ROOT / "bin/examshell"),
                "--basedir",
                str(eb),
                "--mode",
                "practice",
                "-c",
                "status",
            ],
            cwd=KIT_ROOT,
            isolated_home=self.home,
        )
        self.assertNotEqual(no_wipe.returncode, 0)
        self.assertTrue(keep_file.exists())

        fresh_eb = Path(tempfile.mkdtemp(prefix="mag_exam_fresh_"))
        self.addCleanup(shutil.rmtree, fresh_eb, ignore_errors=True)
        init_res = run_captured_process(
            [
                sys.executable,
                str(KIT_ROOT / "bin/examshell"),
                "--basedir",
                str(fresh_eb),
                "--mode",
                "practice",
                "--seed",
                "1",
                "-c",
                "status",
            ],
            cwd=KIT_ROOT,
            isolated_home=self.home,
        )
        self.assertEqual(init_res.returncode, 0, init_res.stdout + init_res.stderr)
        self.assertEqual(
            init_res.stdout.count("Your current grade is "), 1, init_res.stdout
        )

        marker = fresh_eb / "rendu" / "keep.txt"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("my-work", encoding="utf-8")
        resumed = run_captured_process(
            [
                sys.executable,
                str(KIT_ROOT / "bin/examshell"),
                "--basedir",
                str(fresh_eb),
                "-c",
                "status",
            ],
            cwd=KIT_ROOT,
            isolated_home=self.home,
        )
        self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
        self.assertTrue(
            marker.exists(), "examshell -c status must resume rather than wipe basedir"
        )
        self.assertEqual(
            resumed.stdout.count("Your current grade is "), 1, resumed.stdout
        )

    def test_24(self) -> None:
        """_get_strict_sandbox_flags omits GNU --wrap linker flags on macOS (darwin)."""
        _, exec_dir = prepare_isolated_build_dir(KIT_ROOT, "REG-24")
        with mock.patch.object(sys, "platform", "darwin"):
            self.assertEqual(_get_strict_sandbox_flags(KIT_ROOT, exec_dir), [])

    def test_25(self) -> None:
        """AUDIT-04/09: CLIs resolve bundled yaml/ from /tmp under -S without PYTHONPATH; stray yaml/*.yml removed."""
        self.assertFalse((KIT_ROOT / "yaml" / "compiler_matrix.yml").exists())
        self.assertFalse((KIT_ROOT / "yaml" / "timing_policy.yml").exists())
        clean_env = {
            k: v
            for k, v in os.environ.items()
            if k not in {"PYTHONPATH", "PYTHONHOME"}
        }
        clean_env["HOME"] = str(self.home)
        clean_env["NO_COLOR"] = "1"
        for tool in ("moulinette", "deepthought", "examshell"):
            proc = subprocess.run(
                [sys.executable, "-S", str(KIT_ROOT / "bin" / tool), "--help"],
                cwd="/tmp",
                env=clean_env,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"bin/{tool} failed under python3 -S from /tmp: {proc.stderr}",
            )

    def test_26(self) -> None:
        r"""AUDIT-01: Gate 2 normalizes C line-splicing (\\n) before main()/asm checks."""
        spliced_main = self.work / "spliced_main.c"
        spliced_main.write_text(
            "int mai\\\nn(void)\n{\n\treturn (0);\n}\n", encoding="utf-8"
        )
        self.assertTrue(cas.has_main_definition(spliced_main))

        spliced_asm = self.work / "spliced_asm.c"
        spliced_asm.write_text(
            "void\tfoo(void)\n{\n\t__a\\\nsm__ volatile(\"nop\");\n}\n",
            encoding="utf-8",
        )
        _, sym_res = cas.verify_symbol_whitelist(
            [spliced_asm],
            allowed_functions=["write"],
            work_dir=self.work,
        )
        self.assertFalse(sym_res.ok)
        self.assertIn("inline assembly", sym_res.reason.lower())

    def test_27(self) -> None:
        """AUDIT-08: Allowing isdigit no longer implicitly unlocks isspace."""
        src = self.work / "only_isdigit.c"
        src.write_text(
            "#include <ctype.h>\nint\tcheck(int c)\n{\n\treturn ((isspace)(c));\n}\n",
            encoding="utf-8",
        )
        _, sym_res = cas.verify_symbol_whitelist(
            [src],
            allowed_functions=["isdigit"],
            work_dir=self.work,
        )
        self.assertFalse(sym_res.ok)
        self.assertIn("isspace", sym_res.forbidden_called)

    def test_28(self) -> None:
        """AUDIT-03/08/12: Default strict=False checks leaks; strndup/reallocarray wrapped; *.h allowed cleanly."""
        _, exec_dir = prepare_isolated_build_dir(KIT_ROOT, "REG-28")
        # 1) Default strict=False exam c_program grading must catch memory leaks via DT_CHECK_LEAKS=1.
        sub_leak = exec_dir / "leak_sub"
        sub_leak.mkdir(parents=True, exist_ok=True)
        (sub_leak / "camel_to_snake.c").write_text(
            "#include <stdlib.h>\n#include <unistd.h>\n"
            "int\tmain(int argc, char **argv)\n{\n"
            "\tint\t\ti;\n\tchar\tc;\n\tchar\t*leak;\n\n"
            "\tleak = (char *)malloc(8);\n\tif (!leak)\n\t\treturn (1);\n\tleak[0] = '\\n';\n"
            "\tif (argc == 2)\n\t{\n\t\ti = 0;\n\t\twhile (argv[1][i])\n\t\t{\n"
            "\t\t\tc = argv[1][i];\n\t\t\tif (c >= 'A' && c <= 'Z')\n\t\t\t{\n"
            "\t\t\t\tif (i > 0)\n\t\t\t\t\twrite(1, \"_\", 1);\n\t\t\t\tc += 32;\n\t\t\t}\n"
            "\t\t\twrite(1, &c, 1);\n\t\t\ti++;\n\t\t}\n\t}\n"
            "\twrite(1, &leak[0], 1);\n\treturn (0);\n}\n",
            encoding="utf-8",
        )
        rep = grade_subject(
            KIT_ROOT,
            "exams/camel_to_snake",
            sub_leak,
            is_exam=True,
            strict=False,
        )
        self.assertFalse(rep.passed)
        self.assertIn("Leak", rep.status)
        flags = _get_strict_sandbox_flags(KIT_ROOT, exec_dir)
        s_red = exec_dir / "strndup_rz.c"
        s_red.write_text(
            "#define _POSIX_C_SOURCE 200809L\n"
            "#include <stdlib.h>\n#include <string.h>\n"
            'int main(void) { char *p = strndup("abc", 3); p[4] = \'X\'; free(p); return 0; }\n',
            encoding="utf-8",
        )
        bin_red = exec_dir / "strndup_rz"
        c1 = run_captured_process(
            ["cc", str(s_red), *flags, "-o", str(bin_red)],
            cwd=exec_dir,
            isolated_home=self.home,
        )
        self.assertEqual(c1.returncode, 0, c1.stderr)
        r1 = run_captured_process(
            [str(bin_red)], cwd=exec_dir, isolated_home=self.home
        )
        self.assertEqual(r1.returncode, 43, r1.stderr)

        s_ra = exec_dir / "reallocarray_leak.c"
        s_ra.write_text(
            "#define _GNU_SOURCE\n#include <stdlib.h>\n"
            "int main(void) { void *p = reallocarray(NULL, 4, 8); (void)p; return 0; }\n",
            encoding="utf-8",
        )
        bin_ra = exec_dir / "reallocarray_leak"
        c2 = run_captured_process(
            ["cc", str(s_ra), *flags, "-o", str(bin_ra)],
            cwd=exec_dir,
            isolated_home=self.home,
        )
        self.assertEqual(c2.returncode, 0, c2.stderr)
        r2 = run_captured_process(
            [str(bin_ra)],
            cwd=exec_dir,
            isolated_home=self.home,
            extra_env={"DT_CHECK_LEAKS": "1"},
        )
        self.assertEqual(r2.returncode, 42, r2.stderr)

        # Optional *.h permitted while leftover extraneous files are caught for ['*.c', '*.h'] subjects.
        from deepthought.grader import _find_extraneous_files

        subj_vbc = KIT_ROOT / "subjects" / "exams" / "vbc"
        sub_hdr = exec_dir / "vbc_hdr_test"
        sub_hdr.mkdir(parents=True, exist_ok=True)
        (sub_hdr / "vbc.c").write_text("int main(void){return 0;}\n", encoding="utf-8")
        (sub_hdr / "vbc.h").write_text("#ifndef VBC_H\n#define VBC_H\n#endif\n", encoding="utf-8")
        self.assertEqual(_find_extraneous_files(sub_hdr, subj_vbc, ["*.c", "*.h"]), [])
        (sub_hdr / "leftover.txt").write_text("junk", encoding="utf-8")
        self.assertEqual(
            _find_extraneous_files(sub_hdr, subj_vbc, ["*.c", "*.h"]), ["leftover.txt"]
        )

    def test_29(self) -> None:
        """AUDIT-06/11: Portable goinfre_provision.sh, shell short-name resolution, and anti-spoiler --dir guard."""
        g_home = self.work / "ghome"
        g_root = self.work / "groot"
        sh_res = run_captured_process(
            ["sh", str(KIT_ROOT / "bocal/goinfre_provision.sh"), "pisciner", str(g_home), str(g_root)],
            cwd=KIT_ROOT,
            isolated_home=self.home,
        )
        self.assertEqual(sh_res.returncode, 0, sh_res.stderr)
        self.assertIn("GOINFRE_OK:", sh_res.stdout)
        self.assertTrue((g_home / "goinfre").is_symlink())

        dt_sh = run_captured_process(
            [sys.executable, str(KIT_ROOT / "bin/deepthought"), "grade", "print_groups"],
            cwd=KIT_ROOT,
            isolated_home=self.home,
        )
        self.assertNotIn("unknown exercise", dt_sh.stderr.lower())

        corr_c00 = str(KIT_ROOT / "corrections" / "piscine" / "c00" / "ft_putchar")
        dt_blk = run_captured_process(
            [sys.executable, str(KIT_ROOT / "bin/deepthought"), "grade", "ft_putchar", "--dir", corr_c00],
            cwd=KIT_ROOT,
            isolated_home=self.home,
        )
        self.assertEqual(dt_blk.returncode, 2)
        self.assertIn("anti-spoiler", dt_blk.stderr.lower())

        ml_blk = run_captured_process(
            [sys.executable, str(KIT_ROOT / "bin/moulinette"), "--scrollback", "--no-color", "ft_putchar", "--dir", corr_c00],
            cwd=KIT_ROOT,
            isolated_home=self.home,
        )
        self.assertEqual(ml_blk.returncode, 2)
        self.assertIn("anti-spoiler", (ml_blk.stdout + ml_blk.stderr).lower())

    def test_30(self) -> None:
        """AUDIT-02/05/07: Arena PROT_NONE guard page triggers SIGSEGV, pthread churn safe, unshare probe valid."""
        from deepthought.grader import probe_unshare_isolation

        ok_ns, msg_ns = probe_unshare_isolation()
        self.assertIsInstance(ok_ns, bool)
        self.assertTrue(len(msg_ns) > 10)

        _, exec_dir = prepare_isolated_build_dir(KIT_ROOT, "REG-30")
        g_src = exec_dir / "arena_guard.c"
        g_src.write_text(
            "#include <signal.h>\n#include <sys/wait.h>\n#include <unistd.h>\n"
            '#include "dt_arena.h"\n'
            "int main(void) {\n"
            "    dt_arena_t a; dt_arena_init(&a);\n"
            "    dt_arena_alloc(&a, 64);\n"
            "    Region *r = a.raw.begin;\n"
            "    size_t page = (size_t)sysconf(_SC_PAGESIZE);\n"
            "    size_t raw = sizeof(Region) + sizeof(uintptr_t) * r->capacity;\n"
            "    size_t aligned = ((raw + page - 1) / page) * page;\n"
            "    volatile unsigned char *guard = (volatile unsigned char *)r + aligned;\n"
            "    pid_t pid = fork();\n"
            "    if (pid == 0) { unsigned char v = guard[0]; (void)v; _exit(0); }\n"
            "    int st = 0; waitpid(pid, &st, 0);\n"
            "    dt_arena_destroy(&a);\n"
            "    return (WIFSIGNALED(st) && WTERMSIG(st) == SIGSEGV) ? 0 : 1;\n"
            "}\n",
            encoding="utf-8",
        )
        bin_g = exec_dir / "arena_guard"
        cg = run_captured_process(
            [
                "cc",
                "-I",
                str(KIT_ROOT / "trusted_harness"),
                "-I",
                str(KIT_ROOT / "third_party/tsoding_arena"),
                str(g_src),
                str(KIT_ROOT / "trusted_harness/dt_arena.c"),
                "-o",
                str(bin_g),
            ],
            cwd=exec_dir,
            isolated_home=self.home,
        )
        self.assertEqual(cg.returncode, 0, cg.stderr)
        rg = run_captured_process([str(bin_g)], cwd=exec_dir, isolated_home=self.home)
        self.assertEqual(rg.returncode, 0, "Guard page did not trigger SIGSEGV")

        flags = _get_strict_sandbox_flags(KIT_ROOT, exec_dir)
        t_src = exec_dir / "pthread_churn.c"
        t_src.write_text(
            "#define _POSIX_C_SOURCE 200809L\n"
            "#include <pthread.h>\n#include <stdlib.h>\n#include <string.h>\n"
            "static void *worker(void *arg) {\n"
            "    (void)arg;\n"
            "    for (int i = 0; i < 64; ++i) {\n"
            '        char *s = strndup("magrathea", 4);\n'
            "        void *m = malloc((size_t)((i % 5) + 1) * 16);\n"
            "        free(s);\n"
            "        free(m);\n"
            "    }\n"
            "    return NULL;\n"
            "}\n"
            "int main(void) {\n"
            "    pthread_t th[4];\n"
            "    for (int i = 0; i < 4; ++i) pthread_create(&th[i], NULL, worker, NULL);\n"
            "    for (int i = 0; i < 4; ++i) pthread_join(th[i], NULL);\n"
            "    return 0;\n"
            "}\n",
            encoding="utf-8",
        )
        bin_t = exec_dir / "pthread_churn"
        ct = run_captured_process(
            ["cc", "-pthread", str(t_src), *flags, "-o", str(bin_t)],
            cwd=exec_dir,
            isolated_home=self.home,
        )
        self.assertEqual(ct.returncode, 0, ct.stderr)
        rt = run_captured_process(
            [str(bin_t)],
            cwd=exec_dir,
            isolated_home=self.home,
            extra_env={"DT_CHECK_LEAKS": "1"},
        )
        self.assertEqual(rt.returncode, 0, rt.stderr)

    def test_31(self) -> None:
        """LEVEL-CALIBRATION: compute_42_level maps Piscine to ~7.33 and full 439 corpus to 21.00."""
        self.assertEqual(compute_42_level(0), 0.0)
        self.assertEqual(compute_42_level(1987), 1.0)
        self.assertEqual(compute_42_level(31575), 7.33)
        self.assertLess(compute_42_level(136000), 21.0)
        self.assertEqual(compute_42_level(136295), 21.0)
        self.assertEqual(compute_42_level(500000), 21.0)

    def test_32(self) -> None:
        """SEC-01: Ban symlinks inside turn-in, treat dir-as-file cleanly, enforce 1MB cap."""
        target = self.work / "secret.c"
        target.write_text("#include <unistd.h>\nvoid ft_putchar(char c){write(1,&c,1);}\n", encoding="utf-8")

        sub_sym = self.work / "sub_sym"
        sub_sym.mkdir()
        (sub_sym / "ft_putchar.c").symlink_to(target)
        rep_sym = grade_subject(KIT_ROOT, "piscine/c00/ft_putchar", sub_sym)
        self.assertFalse(rep_sym.passed)
        self.assertEqual(rep_sym.grade, -42)
        self.assertIn("Cheating", rep_sym.status)

        ws_link = self.work / "ws_link"
        real_ex = ws_link / "ft_putchar"
        real_ex.mkdir(parents=True)
        (real_ex / "ft_putchar.c").write_text(
            _norm_header("ft_putchar.c")
            + "#include <unistd.h>\n\nvoid\tft_putchar(char c)\n{\n\twrite(1, &c, 1);\n}\n",
            encoding="utf-8",
        )
        ex00_link = ws_link / "ex00"
        ex00_link.symlink_to(real_ex)
        rep_ok = grade_subject(KIT_ROOT, "piscine/c00/ft_putchar", ex00_link)
        self.assertTrue(rep_ok.passed, rep_ok.reason)

        sub_dir = self.work / "sub_dir"
        (sub_dir / "ft_putchar.c").mkdir(parents=True)
        rep_dir = grade_subject(KIT_ROOT, "piscine/c00/ft_putchar", sub_dir)
        self.assertFalse(rep_dir.passed)
        self.assertIn("Nothing", rep_dir.status)

        big_c = self.work / "big_source.c"
        big_c.write_text("/* " + ("a" * 1_048_600) + " */\nint x(void){return 0;}\n", encoding="utf-8")
        comp_big, sym_big = cas.verify_symbol_whitelist([big_c], ["write"], work_dir=self.work)
        self.assertFalse(comp_big.ok)
        self.assertIn("limit", comp_big.stderr.lower())
        self.assertFalse(sym_big.ok)

    def test_33(self) -> None:
        """SEC-02: Macro-expanded JOIN(__a,sm__) rejected and -D__NO_CTYPE attributes ctype calls."""
        join_c = self.work / "join_asm.c"
        join_c.write_text(
            '#define JOIN(a, b) a##b\nvoid foo(void)\n{\n\tJOIN(__a, sm__)("nop");\n}\n',
            encoding="utf-8",
        )
        _, sym_asm = cas.verify_symbol_whitelist([join_c], ["write"], work_dir=self.work)
        self.assertFalse(sym_asm.ok)
        self.assertIn("inline assembly", sym_asm.reason.lower())

        ctype_c = self.work / "ctype_check.c"
        ctype_c.write_text(
            "#include <ctype.h>\nint\tcheck(int c)\n{\n\treturn (isdigit(c) && !isspace(c));\n}\n",
            encoding="utf-8",
        )
        comp_ct, sym_ct = cas.verify_symbol_whitelist(
            [ctype_c], allowed_functions=["isdigit"], work_dir=self.work
        )
        self.assertTrue(comp_ct.ok, comp_ct.stderr)
        self.assertFalse(sym_ct.ok)
        self.assertIn("isspace", sym_ct.forbidden_called)
        self.assertNotIn("__ctype_b_loc", sym_ct.forbidden_called)

    def test_34(self) -> None:
        """SEC-03: constructor(101) + /proc/self/environ catches leaks after env wipe; __dt_main.c unlinked."""
        _, exec_dir = prepare_isolated_build_dir(KIT_ROOT, "REG-34")
        flags = _get_strict_sandbox_flags(KIT_ROOT, exec_dir)
        wipe_c = exec_dir / "env_wipe_leak.c"
        wipe_c.write_text(
            "#include <stdlib.h>\n"
            "extern char **environ;\n"
            "__attribute__((constructor)) static void wipe_env(void) {\n"
            '    unsetenv("DT_CHECK_LEAKS");\n'
            "    if (environ) environ[0] = NULL;\n"
            "}\n"
            "int main(void) {\n"
            "    char *p = malloc(32);\n"
            "    if (!p) return 1;\n"
            "    p[0] = 'x';\n"
            "    return 0;\n"
            "}\n",
            encoding="utf-8",
        )
        wipe_bin = exec_dir / "env_wipe_leak"
        c_res = run_captured_process(
            ["cc", str(wipe_c), *flags, "-o", str(wipe_bin)],
            cwd=exec_dir,
            isolated_home=self.home,
        )
        self.assertEqual(c_res.returncode, 0, c_res.stderr)
        r_res = run_captured_process(
            [str(wipe_bin)],
            cwd=exec_dir,
            isolated_home=self.home,
            extra_env={"DT_CHECK_LEAKS": "1"},
        )
        self.assertEqual(r_res.returncode, 42, r_res.stdout + r_res.stderr)

        subj_probe = self.work / "subj_probe"
        subj_probe.mkdir()
        (subj_probe / "meta.yml").write_text(
            "id: dt_unlink_probe\ntype: c_function\nexpected_files:\n- probe.c\n"
            "allowed_functions:\n- open\n- close\nprototype: int probe(void);\n"
            "norminette: false\n",
            encoding="utf-8",
        )
        (subj_probe / "tests.yml").write_text(
            "mode: c_function\nfixed_tests:\n- name: main_c_unlinked\n"
            '  call: printf("%d\\n", probe())\n  stdout: |\n    1\n',
            encoding="utf-8",
        )
        sub_probe = self.work / "sub_probe"
        sub_probe.mkdir()
        (sub_probe / "probe.c").write_text(
            "#include <fcntl.h>\n#include <unistd.h>\n"
            'int probe(void) { int fd = open("__dt_main.c", O_RDONLY); '
            "if (fd >= 0) { close(fd); return 0; } return 1; }\n",
            encoding="utf-8",
        )
        rep_probe = grade_subject(
            KIT_ROOT, "dt_unlink_probe", sub_probe, subj_dir_override=subj_probe
        )
        self.assertTrue(rep_probe.passed, rep_probe.reason)

    def test_35(self) -> None:
        """SEC-04: C++ comment-only vs macro switch, corrupted .session.json recovery, >128-char guard."""
        cpp_subj = self.work / "cpp_subj"
        cpp_subj.mkdir()
        (cpp_subj / "tests.yml").write_text(
            'mode: cpp\nmain_cpp: "#include \\"Warlock.hpp\\"\\nint main(){return warlock_ok();}\\n"\n'
            'expected_stdout: ""\n',
            encoding="utf-8",
        )
        meta = {
            "type": "cpp",
            "expected_files": ["Warlock.cpp", "Warlock.hpp"],
            "compiler_flags": ["-Wall", "-Wextra", "-Werror"],
        }
        cpp_ok = self.work / "cpp_ok"
        cpp_ok.mkdir()
        (cpp_ok / "Warlock.hpp").write_text("int warlock_ok(void);\n", encoding="utf-8")
        (cpp_ok / "Warlock.cpp").write_text(
            "// switch (x) { case 1: break; } comment only\nint warlock_ok(void) { return 0; }\n",
            encoding="utf-8",
        )
        rep_cpp_ok = evaluate_cpp_exercise(
            cpp_subj, "cpp_module_01", cpp_ok, meta, [], {}
        )
        self.assertTrue(rep_cpp_ok.passed, rep_cpp_ok.reason)

        cpp_mac = self.work / "cpp_mac"
        cpp_mac.mkdir()
        (cpp_mac / "Warlock.hpp").write_text("int warlock_ok(void);\n", encoding="utf-8")
        (cpp_mac / "Warlock.cpp").write_text(
            "#define SW switch\nint warlock_ok(void) { int x = 0; SW (x) { default: return 0; } }\n",
            encoding="utf-8",
        )
        rep_cpp_bad = evaluate_cpp_exercise(
            cpp_subj, "cpp_module_01", cpp_mac, meta, [], {}
        )
        self.assertFalse(rep_cpp_bad.passed)
        self.assertIn("switch", (rep_cpp_bad.status + " " + rep_cpp_bad.reason).lower())

        eb = self.work / "corrupt_exam"
        eb.mkdir()
        (eb / ".session.json").write_text(
            json.dumps(
                {
                    "start_ts": 1000.0,
                    "grade": "corrupt",
                    "duration_sec": -5,
                    "history": 123,
                    "practice": True,
                }
            ),
            encoding="utf-8",
        )
        ex_res = run_captured_process(
            [
                sys.executable,
                str(KIT_ROOT / "bin/examshell"),
                "--basedir",
                str(eb),
                "--mode",
                "practice",
                "--seed",
                "1",
                "-c",
                "status",
            ],
            cwd=KIT_ROOT,
            isolated_home=self.home,
            extra_env={"EXAMSHELL_ALLOW_WIPE": "1"},
        )
        self.assertEqual(ex_res.returncode, 0, ex_res.stdout + ex_res.stderr)
        self.assertIn("corrupted session state", ex_res.stderr.lower())
        self.assertIn("Your current grade is 0", ex_res.stdout)

        long_name = "piscine/c00/" + ("a" * 140)
        with self.assertRaises(FileNotFoundError):
            resolve_subject_dir(KIT_ROOT, long_name)
        ml_long = run_captured_process(
            [sys.executable, str(KIT_ROOT / "bin/moulinette"), "--no-color", "subject", long_name],
            cwd=KIT_ROOT,
            isolated_home=self.home,
        )
        self.assertNotEqual(ml_long.returncode, 0)
        self.assertIn("too long", (ml_long.stdout + ml_long.stderr).lower())

    def test_36(self) -> None:
        """BIN-BC: obase>16 POSIX spacing, neg exponent parity, empty arg error, MAX_SCALE guard."""
        ok_res = run_captured_process(
            [sys.executable, str(KIT_ROOT / "bin/bc"), "-q"],
            cwd=KIT_ROOT,
            isolated_home=self.home,
            stdin_data=(
                "scale=0\n-5^2\n2^3^2\n"
                "scale=2\n2^-2\n"
                "scale=0\nobase=20\n400\n0\n-400\n1.5\n0.5\n"
                "scale=4\n2/3\n"
            ),
        )
        self.assertEqual(ok_res.returncode, 0, ok_res.stderr)
        self.assertEqual(
            ok_res.stdout.splitlines(),
            ["25", "512", ".25", " 01 00 00", "0", "- 01 00 00", " 01.10", ".10", ".13 06 12 16"],
        )

        empty_fn = run_captured_process(
            [sys.executable, str(KIT_ROOT / "bin/bc"), "-q"],
            cwd=KIT_ROOT,
            isolated_home=self.home,
            stdin_data="sqrt()\n",
        )
        self.assertNotEqual(empty_fn.returncode, 0)
        self.assertIn("requires an argument", empty_fn.stderr.lower())

        huge_scale = run_captured_process(
            [sys.executable, str(KIT_ROOT / "bin/bc"), "-q"],
            cwd=KIT_ROOT,
            isolated_home=self.home,
            stdin_data="scale=99999\n",
        )
        self.assertNotEqual(huge_scale.returncode, 0)
        self.assertIn("out of range", huge_scale.stderr.lower())

    def test_37(self) -> None:
        r"""DIFF-CAT-VE: Expose \r/^M and \x00 control bytes, pinpoint line/col <= 79 cols, and highlight intra-line spans."""
        from deepthought.grader import describe_first_mismatch, format_unified_diff
        from deepthought.ui_theme import ANSI_ESCAPE_RE, ThemeEngine

        diff_cr = format_unified_diff("hello\n", "hello\r\n")
        self.assertIn("-hello^M$", diff_cr)
        self.assertIn("+hello$", diff_cr)
        self.assertIn("Mismatch at line 1, col 6:", diff_cr)
        for line in diff_cr.splitlines():
            self.assertLessEqual(len(line), 79, line)

        diff_nul = format_unified_diff("ab\n", "a\0b\n")
        self.assertIn("-a^@b$", diff_nul)
        self.assertIn("Mismatch at line 1, col 2:", diff_nul)

        note_eof = describe_first_mismatch("abc\n", "abc")
        self.assertIn("Mismatch at line 1, col 4: got EOF", note_eof)
        self.assertLessEqual(len(note_eof), 79)

        plain_theme = ThemeEngine("plain")
        self.assertEqual(plain_theme.colorize_trace(diff_cr), diff_cr)

        color_theme = ThemeEngine("42-cluster")
        color_theme.enabled = True
        colored = color_theme.colorize_trace(diff_cr)
        self.assertIn("\033[7m", colored)
        self.assertIn("(ACTUAL)", colored)
        self.assertIn("(EXPECTED)", colored)
        self.assertEqual(
            ANSI_ESCAPE_RE.sub("", colored)
            .replace("  (ACTUAL)", "")
            .replace("  (EXPECTED)", ""),
            diff_cr,
        )

    def test_38(self) -> None:
        """IFDEF-MAIN: Ignore #ifdef TEST / #if 0 mains while rejecting active main() in c_function."""
        from deepthought.compiler_and_symbols import has_main_definition

        header = "\n".join(
            (KIT_ROOT / "corrections/piscine/c04/ft_strlen/ft_strlen.c")
            .read_text(encoding="utf-8")
            .splitlines()[:11]
        )
        ok_dir = self.work / "ifdef_ok"
        ok_dir.mkdir()
        src_ok = ok_dir / "ft_strlen.c"
        src_ok.write_text(
            header
            + "\n\nint\tft_strlen(char *str)\n{\n\tint\ti;\n\n\ti = 0;\n"
            + "\twhile (str[i])\n\t\ti++;\n\treturn (i);\n}\n\n"
            + "#ifdef TEST\n#include <stdio.h>\nint\tmain(void)\n{\n"
            + '\tprintf("%d\\n", ft_strlen("42"));\n\treturn (0);\n}\n#endif\n',
            encoding="utf-8",
        )
        self.assertFalse(has_main_definition(src_ok))
        rep_ok = grade_subject(
            KIT_ROOT,
            "piscine/c04/ft_strlen",
            ok_dir,
            enforce_norm=False,
        )
        self.assertTrue(rep_ok.passed, rep_ok.trace)

        bad_dir = self.work / "active_main"
        bad_dir.mkdir()
        src_bad = bad_dir / "ft_strlen.c"
        src_bad.write_text(
            src_ok.read_text(encoding="utf-8").replace("#ifdef TEST", "#if 1"),
            encoding="utf-8",
        )
        self.assertTrue(has_main_definition(src_bad))
        rep_bad = grade_subject(
            KIT_ROOT,
            "piscine/c04/ft_strlen",
            bad_dir,
            enforce_norm=False,
        )
        self.assertFalse(rep_bad.passed)
        self.assertIn("main()", rep_bad.status)

    def test_39(self) -> None:
        """SHELL01-EX: Map Shell 01 to ex01..ex08 and evaluate 1-liners without default Sh-Norm."""
        import importlib.machinery
        import importlib.util

        loader = importlib.machinery.SourceFileLoader(
            "moul_cli_t39", str(KIT_ROOT / "bin/moulinette")
        )
        spec = importlib.util.spec_from_loader(loader.name, loader)
        moul = importlib.util.module_from_spec(spec)
        loader.exec_module(moul)

        self.assertEqual(
            moul.piscine_exercise_slot("piscine/shell01/print_groups.sh"),
            ("shell01", "ex01"),
        )
        self.assertEqual(
            moul.piscine_exercise_slot("piscine/shell01/add_chelou.sh"),
            ("shell01", "ex08"),
        )

        sh_dir = self.work / "shell01_oneliner"
        sh_dir.mkdir()
        (sh_dir / "print_groups.sh").write_text(
            "id -nG $FT_USER | tr ' ' ',' | tr -d '\\n'\n",
            encoding="utf-8",
        )
        rep = grade_subject(KIT_ROOT, "piscine/shell01/print_groups.sh", sh_dir)
        self.assertTrue(rep.passed, rep.trace)
        rep_forced_norm = grade_subject(
            KIT_ROOT,
            "piscine/shell01/print_groups.sh",
            sh_dir,
            enforce_norm=True,
        )
        self.assertFalse(rep_forced_norm.passed)
        self.assertIn("Norme", rep_forced_norm.status)

    def test_40(self) -> None:
        """CURRICULUM-SEP: Standalone rush00..02/bsq pools and real rush01 multi-grid validation."""
        import importlib.machinery
        import importlib.util

        loader = importlib.machinery.SourceFileLoader(
            "moul_cli_t40", str(KIT_ROOT / "bin/moulinette")
        )
        spec = importlib.util.spec_from_loader(loader.name, loader)
        moul = importlib.util.module_from_spec(spec)
        loader.exec_module(moul)

        for mod_name in ("rush00", "rush01", "rush02", "bsq"):
            self.assertEqual(
                moul.piscine_exercise_slot(f"piscine/rush_bsq/{mod_name}"),
                (mod_name, "ex00"),
            )

        fake_r01 = self.work / "fake_rush01"
        fake_r01.mkdir()
        (fake_r01 / "main.c").write_text(
            "#include <unistd.h>\n"
            "int main(int ac, char **av) {\n"
            "\tif (ac == 2 && av[1][0] == '4' && av[1][2] == '3')\n"
            '\t\twrite(1, "1 2 3 4\\n2 3 4 1\\n3 4 1 2\\n4 1 2 3\\n", 32);\n'
            '\telse\n\t\twrite(1, "Error\\n", 6);\n'
            "\treturn (0);\n}\n",
            encoding="utf-8",
        )
        rep = grade_subject(
            KIT_ROOT,
            "piscine/rush_bsq/rush01",
            fake_r01,
            enforce_norm=False,
        )
        self.assertFalse(rep.passed, "Hardcoded rush01 stub must fail valid grid tests 05/06")

    def test_41(self) -> None:
        """MAKEFILE-GLOB: Allow rm -f *.o in recipe lines while banning source globbing."""
        from deepthought.makefile_and_repo import audit_makefile

        mk_ok = self.work / "mk_clean_ok"
        mk_ok.mkdir()
        (mk_ok / "main.c").write_text("int main(void) { return 0; }\n", encoding="utf-8")
        (mk_ok / "Makefile").write_text(
            "NAME = app\nSRCS = main.c\nOBJS = $(SRCS:.c=.o)\n"
            "CFLAGS = -Wall -Wextra -Werror\n\n"
            "all: $(NAME)\n\n"
            "$(NAME): $(OBJS)\n\tcc $(CFLAGS) $(OBJS) -o $(NAME)\n\n"
            "clean:\n\trm -f *.o\n\n"
            "fclean: clean\n\trm -f $(NAME)\n\n"
            "re: fclean all\n",
            encoding="utf-8",
        )
        res_ok = audit_makefile(mk_ok, expected_binary_or_lib="app")
        self.assertTrue(res_ok.ok, res_ok.reason)

        mk_bad = self.work / "mk_src_glob"
        mk_bad.mkdir()
        (mk_bad / "main.c").write_text("int main(void) { return 0; }\n", encoding="utf-8")
        (mk_bad / "Makefile").write_text(
            "NAME = app\nSRCS = *.c\nCFLAGS = -Wall -Wextra -Werror\n\n"
            "all:\n\tcc $(CFLAGS) $(SRCS) -o $(NAME)\n\n"
            "clean:\n\trm -f *.o\n\nfclean: clean\n\trm -f $(NAME)\n\nre: fclean all\n",
            encoding="utf-8",
        )
        res_bad = audit_makefile(mk_bad, expected_binary_or_lib="app")
        self.assertFalse(res_bad.ok)
        self.assertIn("Wildcards", res_bad.reason)

    def test_42(self) -> None:
        """VOGSPHERE-100MB & STRUCTS: Enforce 100 MB quota and designated initializers for reversed field orders."""
        from deepthought.vogsphere import check_vogsphere_quota, init_vogsphere_repo

        ws = self.work / "vog_quota"
        info = init_vogsphere_repo(ws, clean=True)
        bare = Path(info["bare_repo"])
        rendu = Path(info["rendu_dir"])
        self.assertTrue(check_vogsphere_quota(bare)[0])
        self.assertFalse(check_vogsphere_quota(bare, max_bytes=1)[0])

        (rendu / "big.bin").write_bytes(b"A" * 16384)
        subprocess.run(["git", "add", "big.bin"], cwd=str(rendu), check=True)
        subprocess.run(["git", "commit", "-q", "-m", "big"], cwd=str(rendu), check=True)
        push_fail = run_captured_process(
            ["git", "push", "origin", "HEAD"],
            cwd=rendu,
            isolated_home=self.home,
            extra_env={"VOGSPHERE_QUOTA_KB": "1"},
        )
        self.assertNotEqual(push_fail.returncode, 0)
        self.assertIn("quota exceeded", (push_fail.stdout + push_fail.stderr).lower())

        # Official 42 exam subject order has `next` before `data`; designated init must pass!
        lf_sub = self.work / "lf_next_first"
        lf_sub.mkdir()
        (lf_sub / "ft_list.h").write_text(
            "typedef struct s_list { struct s_list *next; void *data; } t_list;\n",
            encoding="utf-8",
        )
        (lf_sub / "ft_list_foreach.c").write_text(
            (KIT_ROOT / "corrections/exams/ft_list_foreach/ft_list_foreach.c").read_text(
                encoding="utf-8"
            ),
            encoding="utf-8",
        )
        rep_lf = grade_subject(KIT_ROOT, "exams/ft_list_foreach", lf_sub, is_exam=True)
        self.assertTrue(rep_lf.passed, rep_lf.trace)

    def test_43(self) -> None:
        """NO-NORM-FLAG: enforce_norm=False skips Norminette on Piscine C while None enforces it."""
        sub = self.work / "no_norm_piscine"
        sub.mkdir()
        (sub / "ft_putchar.c").write_text(
            "#include <unistd.h>\nvoid ft_putchar(char c) { write(1, &c, 1); }\n",
            encoding="utf-8",
        )
        rep_default = grade_subject(KIT_ROOT, "piscine/c00/ft_putchar", sub)
        self.assertFalse(rep_default.passed)
        self.assertIn("Norme", rep_default.status)

        rep_no_norm = grade_subject(
            KIT_ROOT,
            "piscine/c00/ft_putchar",
            sub,
            enforce_norm=False,
        )
        self.assertTrue(rep_no_norm.passed, rep_no_norm.trace)


if __name__ == "__main__":
    unittest.main()

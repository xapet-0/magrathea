"""Regression & Cross-OS Verification Suite for Security, Sandbox, Diff & 42 Spec Fixes."""

from __future__ import annotations

import fcntl
import importlib.machinery
import importlib.util
import io
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from unittest import mock

KIT_ROOT = Path(__file__).resolve().parents[1]
if str(KIT_ROOT) not in sys.path:
    sys.path.insert(0, str(KIT_ROOT))

from deepthought.compiler_and_symbols import (  # noqa: E402
    _RAW_SYSCALL_INSN_RE,
    _normalize_symbol,
    has_main_definition,
    verify_symbol_whitelist,
)
from deepthought.grader import (  # noqa: E402
    GradeReport,
    _ensure_linux_subreaper,
    _run_isolated,
    _sanitize_child_env,
    evaluate_python_exercise,
    format_unified_diff,
    grade_subject,
    render_rush00_expected,
)
from deepthought.makefile_and_repo import audit_makefile  # noqa: E402
from deepthought.scorecard import (  # noqa: E402
    classify_five_gates,
    render_five_gate_scorecard,
)
from deepthought.shell_evaluator import evaluate_shell_exercise  # noqa: E402
from deepthought.ui_theme import (  # noqa: E402
    ANSI_ESCAPE_RE,
    ThemeEngine,
    visible_len,
)
import deepthought.vogsphere as vogsphere  # noqa: E402


def _load_script_module(script_path: Path, mod_name: str):
    """Load an extensionless CLI script from bin/ as a Python module."""
    loader = importlib.machinery.SourceFileLoader(mod_name, str(script_path))
    spec = importlib.util.spec_from_loader(mod_name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class AuditFixesAndCrossOSTests(unittest.TestCase):
    """Real end-to-end and unit assertions for every diagnosed bug and OS gap."""

    def test_01_makefile_backslash_tab_wildcard_and_static_rejected(self) -> None:
        """audit_makefile must reject SRCS continuations starting with tab + *.c and -static."""
        with tempfile.TemporaryDirectory() as td:
            work = Path(td)
            (work / "main.c").write_text(
                "int main(void) { return 0; }\n", encoding="utf-8"
            )
            (work / "Makefile").write_text(
                "NAME = app\n"
                "CC = cc\n"
                "CFLAGS = -Wall -Wextra -Werror\n"
                "SRCS = \\\n"
                "\t*.c\n"
                "OBJS = $(SRCS:.c=.o)\n"
                "all: $(NAME)\n"
                "$(NAME): $(OBJS)\n"
                "\t$(CC) $(CFLAGS) $(OBJS) -o $(NAME)\n"
                "clean:\n"
                "\trm -f *.o\n"
                "fclean: clean\n"
                "\trm -f $(NAME)\n"
                "re: fclean all\n",
                encoding="utf-8",
            )
            res = audit_makefile(work, expected_binary_or_lib="app")
            self.assertFalse(res.ok)
            self.assertIn("Wildcards", res.reason)

            # Reject -static flag while verifying valid clean recipes (`rm -f *.o`) pass without it.
            (work / "Makefile").write_text(
                "NAME = app\n"
                "CC = cc\n"
                "CFLAGS = -Wall -Wextra -Werror\n"
                "SRCS = main.c\n"
                "OBJS = $(SRCS:.c=.o)\n"
                "all: $(NAME)\n"
                "$(NAME): $(OBJS)\n"
                "\t$(CC) $(CFLAGS) -static $(OBJS) -o $(NAME)\n"
                "clean:\n"
                "\trm -f *.o\n"
                "fclean: clean\n"
                "\trm -f $(NAME)\n"
                "re: fclean all\n",
                encoding="utf-8",
            )
            res_static = audit_makefile(work, expected_binary_or_lib="app")
            self.assertFalse(res_static.ok)
            self.assertIn("Static/nostdlib", res_static.reason)

            (work / "Makefile").write_text(
                "NAME = app\n"
                "CC = cc\n"
                "CFLAGS = -Wall -Wextra -Werror\n"
                "SRCS = main.c\n"
                "OBJS = $(SRCS:.c=.o)\n"
                "all: $(NAME)\n"
                "$(NAME): $(OBJS)\n"
                "\t$(CC) $(CFLAGS) $(OBJS) -o $(NAME)\n"
                "clean:\n"
                "\trm -f *.o\n"
                "fclean: clean\n"
                "\trm -f $(NAME)\n"
                "re: fclean all\n",
                encoding="utf-8",
            )
            res_ok = audit_makefile(work, expected_binary_or_lib="app")
            self.assertTrue(res_ok.ok, res_ok.reason)

    def test_02_diff_mismatch_past_8192_bytes_is_detected_and_reported(self) -> None:
        """format_unified_diff must locate and format diffs beyond 8192 bytes."""
        exp = ("A" * 8200) + "\n"
        act = ("A" * 8195) + "B" + ("A" * 4) + "\n"
        diff_txt = format_unified_diff(exp, act, "expected.out", "actual.out")
        self.assertTrue(bool(diff_txt.strip()))
        self.assertIn("Mismatch at line 1, col 8196: got 'B', expected 'A'", diff_txt)
        self.assertIn("-AAAA", diff_txt)
        self.assertIn("+AAAA", diff_txt)

    def test_03_preprocessor_if_fallback_excludes_test_mains(self) -> None:
        """has_main_definition handles #if defined(TEST), #if (0), and #if 0 /* comment */."""
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "ft_example.c"
            # Missing include forces cc -E failure so _strip_inactive_preproc_blocks is exercised.
            for guard in (
                "#if defined(TEST)",
                "#if (0)",
                "#if 0 /* local test harness */",
                "#if TEST",
            ):
                src.write_text(
                    '#include "missing_local_harness.h"\n'
                    "int ft_zero(void) { return (0); }\n"
                    f"{guard}\n"
                    "int main(void) { return (ft_zero()); }\n"
                    "#endif\n",
                    encoding="utf-8",
                )
                self.assertFalse(has_main_definition(src), f"Failed for guard: {guard}")

            for active_guard in ("#if 1", "#if !defined(TEST)"):
                src.write_text(
                    '#include "missing_local_harness.h"\n'
                    "int ft_zero(void) { return (0); }\n"
                    f"{active_guard}\n"
                    "int main(void) { return (ft_zero()); }\n"
                    "#endif\n",
                    encoding="utf-8",
                )
                self.assertTrue(
                    has_main_definition(src),
                    f"Expected active main for: {active_guard}",
                )

    def test_04_colorize_trace_no_newline_pairing_and_79_col_header_clamp(self) -> None:
        """ThemeEngine.colorize_trace must preserve reverse highlight and <=79 col headers."""
        diff_txt = format_unified_diff("hello\n", "hellx", "expected", "actual")
        theme = ThemeEngine("42-cluster")
        colored = theme.colorize_trace(diff_txt)
        # Reverse highlight escape `\x1b[...;7...m` must appear around diverging chars.
        self.assertRegex(colored, r"\x1b\[[0-9;]*7[0-9;]*m")

        long_path = "very/deep/nested/" + ("segment_" * 10) + "user_output_file"
        raw_hdrs = f"--- {long_path}$\n+++ {long_path}_exp$\n@@ -1 +1 @@$\n-a$\n+b$"
        clamped = theme.colorize_trace(raw_hdrs)
        for line in clamped.splitlines():
            self.assertLessEqual(
                visible_len(line),
                79,
                f"Exceeded 79 cols: {ANSI_ESCAPE_RE.sub('', line)!r}",
            )
            if "(ACTUAL)" in line or "(EXPECTED)" in line:
                self.assertTrue(
                    line.rstrip("\x1b[0m").endswith("(ACTUAL)")
                    or line.rstrip("\x1b[0m").endswith("(EXPECTED)")
                )

    def test_05_vogsphere_quota_exceeded_not_masked_as_nothing_turned_in(self) -> None:
        """Over-quota Vogsphere sentinel and bare repo check must report quota exceeded."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bare = root / "vogsphere.git"
            work = root / "work"
            subprocess.run(["git", "init", "--bare", "-q", str(bare)], check=True)
            subprocess.run(
                ["git", "clone", "-q", str(bare), str(work)],
                capture_output=True,
                check=True,
            )
            subprocess.run(
                ["git", "config", "user.email", "t@42.fr"], cwd=work, check=True
            )
            subprocess.run(["git", "config", "user.name", "t"], cwd=work, check=True)
            (work / "ft_putchar.c").write_text("void ft_putchar(char c){(void)c;}\n")
            subprocess.run(["git", "add", "."], cwd=work, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=work, check=True)
            subprocess.run(
                ["git", "push", "-q", "origin", "HEAD"], cwd=work, check=True
            )

            with mock.patch.object(vogsphere, "VOGSPHERE_MAX_REPO_BYTES", 10):
                has_push, sentinel = vogsphere.collect_pushed_files(bare)
                self.assertFalse(has_push)
                self.assertEqual(sentinel.name, "__quota_exceeded_vogsphere__")

            rep = grade_subject(
                KIT_ROOT,
                "exams/ft_putchar",
                root / "__quota_exceeded_vogsphere__",
                is_exam=True,
                strict=True,
            )
            self.assertFalse(rep.ok)
            self.assertEqual(rep.status, "Vogsphere quota exceeded (>100 MB)")
            self.assertIn("100 MB", rep.trace_text)

    def test_06_makefile_gate4_leak_binary_symbol_and_golden_passes(self) -> None:
        """Makefile projects must catch leaks, forbidden linked symbols, and pass golden solutions."""
        with tempfile.TemporaryDirectory() as td:
            # 1. Leak inside a Makefile project (`bsq`).
            leak_dir = Path(td) / "leak_bsq"
            leak_dir.mkdir()
            (leak_dir / "main.c").write_text(
                "#include <stdlib.h>\n"
                "#include <unistd.h>\n"
                "int main(int ac, char **av) {\n"
                "    char *p = malloc(32);\n"
                "    (void)ac; (void)av; (void)p;\n"
                '    write(1, "x\\n", 2);\n'
                "    return (0);\n"
                "}\n",
                encoding="utf-8",
            )
            (leak_dir / "Makefile").write_text(
                "NAME = bsq\n"
                "CC = cc\n"
                "CFLAGS = -Wall -Wextra -Werror\n"
                "SRCS = main.c\n"
                "OBJS = $(SRCS:.c=.o)\n"
                "all: $(NAME)\n"
                "$(NAME): $(OBJS)\n"
                "\t$(CC) $(CFLAGS) $(OBJS) -o $(NAME)\n"
                "clean:\n\trm -f $(OBJS)\n"
                "fclean: clean\n\trm -f $(NAME)\n"
                "re: fclean all\n",
                encoding="utf-8",
            )
            rep_leak = grade_subject(
                KIT_ROOT,
                "piscine/rush_bsq/bsq",
                leak_dir,
                strict=True,
                enforce_norm=False,
            )
            self.assertFalse(rep_leak.ok)
            self.assertIn("Leak KO", rep_leak.status)

            # 2. Prebuilt .o smuggling forbidden `puts` via Makefile link step.
            smuggle_dir = Path(td) / "smuggle_bsq"
            smuggle_dir.mkdir()
            helper_c = Path(td) / "sneaky_helper.c"
            helper_c.write_text(
                '#include <stdio.h>\nvoid sneaky_puts(void) { puts("cheat"); }\n',
                encoding="utf-8",
            )
            helper_o = smuggle_dir / "sneaky.o"
            subprocess.run(["cc", "-c", str(helper_c), "-o", str(helper_o)], check=True)
            (smuggle_dir / "main.c").write_text(
                "void sneaky_puts(void);\n"
                "int main(void) { sneaky_puts(); return (0); }\n",
                encoding="utf-8",
            )
            (smuggle_dir / "Makefile").write_text(
                "NAME = bsq\n"
                "CC = cc\n"
                "CFLAGS = -Wall -Wextra -Werror\n"
                "SRCS = main.c\n"
                "OBJS = $(SRCS:.c=.o)\n"
                "all: $(NAME)\n"
                "$(NAME): $(OBJS)\n"
                "\t$(CC) $(CFLAGS) $(OBJS) sneaky.o -o $(NAME)\n"
                "clean:\n\trm -f $(OBJS)\n"
                "fclean: clean\n\trm -f $(NAME)\n"
                "re: fclean all\n",
                encoding="utf-8",
            )
            rep_cheat = grade_subject(
                KIT_ROOT,
                "piscine/rush_bsq/bsq",
                smuggle_dir,
                strict=True,
                enforce_norm=False,
            )
            self.assertFalse(rep_cheat.ok)
            self.assertEqual(rep_cheat.status, "Cheating (-42)")
            self.assertIn("puts", rep_cheat.reason)

        # 3. Verify golden Makefile reference solutions pass end-to-end with strict Gate 4 active.
        for subj, corr in (
            ("piscine/rush_bsq/bsq", KIT_ROOT / "corrections/piscine/rush_bsq/bsq"),
            (
                "piscine/rush_bsq/rush02",
                KIT_ROOT / "corrections/piscine/rush_bsq/rush02",
            ),
            ("piscine/c10/tail", KIT_ROOT / "corrections/piscine/c10/tail"),
        ):
            rep = grade_subject(KIT_ROOT, subj, corr, strict=True, enforce_norm=True)
            self.assertTrue(rep.ok, f"{subj} failed:\n{rep.trace_text}")

    def test_07_constructor_and_init_array_blocked_as_cheating(self) -> None:
        """Gate 1/2 must block __attribute__((constructor)) and custom .init_array hooks."""
        with tempfile.TemporaryDirectory() as td:
            work = Path(td)
            cfile = work / "ft_ctor.c"
            cfile.write_text(
                "#include <unistd.h>\n"
                '__attribute__((constructor)) static void hook(void) { write(1, "x", 1); }\n'
                "int main(void) { return (0); }\n",
                encoding="utf-8",
            )
            _, sym_res = verify_symbol_whitelist([cfile], ["write"], work_dir=work)
            self.assertFalse(sym_res.ok)
            self.assertIn("Cheating (-42)", sym_res.reason)

            cfile_sec = work / "ft_init_sec.c"
            cfile_sec.write_text(
                "static void fn(void) {}\n"
                'static void (*p)(void) __attribute__((section(".init_array"))) = fn;\n'
                "int main(void) { (void)p; return (0); }\n",
                encoding="utf-8",
            )
            _, sec_res = verify_symbol_whitelist([cfile_sec], [], work_dir=work)
            self.assertFalse(sec_res.ok)
            self.assertIn("Cheating (-42)", sec_res.reason)

    def test_08_sandbox_env_sanitization_and_fail_closed_require_ns(self) -> None:
        """_run_isolated must strip evaluator env vars and fail closed when require_ns fails."""
        with tempfile.TemporaryDirectory() as td:
            env = {
                **os.environ,
                "FT_EXAM_BASEDIR": "/secret/exam/dir",
                "PYTHONPATH": "/secret/py",
                "KIT_ROOT": "/secret/kit",
                "MAGRATHEA_ROOT": "/secret/root",
            }
            proc = _run_isolated(
                [
                    sys.executable,
                    "-c",
                    "import os; print('|'.join(k for k in ('FT_EXAM_BASEDIR','PYTHONPATH','KIT_ROOT','MAGRATHEA_ROOT') if k in os.environ))",
                ],
                cwd=Path(td),
                env=env,
                timeout=3.0,
            )
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(proc.stdout.strip(), "")

            with mock.patch.object(sys, "platform", "freebsd14"):
                req_env = {**os.environ, "DT_REQUIRE_NAMESPACE_SANDBOX": "1"}
                with self.assertRaises((OSError, subprocess.SubprocessError)):
                    _run_isolated(["/bin/true"], cwd=Path(td), env=req_env, timeout=2.0)

    def test_09_moulinette_subdir_rush01_and_rush00_all_variants(self) -> None:
        """resolve_submission_dir handles nested rush01 and rush00 grades rush00..rush04."""
        moul = _load_script_module(KIT_ROOT / "bin/moulinette", "bin_moulinette_mod")
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "srcs").mkdir()
            (repo / "srcs" / "main.c").write_text("int main(void) { return (0); }\n")
            with mock.patch.object(moul, "find_module_repo", return_value=repo):
                resolved = moul.resolve_submission_dir(
                    None, "rush01", "piscine/rush_bsq/rush01"
                )
            self.assertEqual(resolved, repo)

        # Validate Rush 00 variant rush02 expected output rendering and end-to-end pass/fail.
        self.assertEqual(
            render_rush00_expected("rush02", 5, 3),
            "ABBBA\nB   B\nCBBBC\n",
        )
        with tempfile.TemporaryDirectory() as td:
            sub = Path(td)
            (sub / "ft_putchar.c").write_text(
                "#include <unistd.h>\nvoid\tft_putchar(char c)\n{\n\twrite(1, &c, 1);\n}\n",
                encoding="utf-8",
            )
            (sub / "main.c").write_text(
                "void\trush(int x, int y);\n\n"
                "static int\ts_atoi(char *s)\n{\n\tint\tr;\n\n\tr = 0;\n"
                "\twhile (*s >= '0' && *s <= '9')\n\t\tr = r * 10 + (*s++ - '0');\n"
                "\treturn (r);\n}\n\n"
                "int\tmain(int ac, char **av)\n{\n"
                "\tif (ac == 3)\n\t\trush(s_atoi(av[1]), s_atoi(av[2]));\n"
                "\telse\n\t\trush(5, 3);\n\treturn (0);\n}\n",
                encoding="utf-8",
            )
            (sub / "rush02.c").write_text(
                "void\tft_putchar(char c);\n\n"
                "static void\trow(int x, char l, char m, char r)\n{\n\tint\ti;\n\n"
                "\tft_putchar(l);\n\ti = 1;\n\twhile (i++ < x - 1)\n\t\tft_putchar(m);\n"
                "\tif (x > 1)\n\t\tft_putchar(r);\n\tft_putchar('\\n');\n}\n\n"
                "void\trush(int x, int y)\n{\n\tint\tj;\n\n"
                "\tif (x <= 0 || y <= 0)\n\t\treturn ;\n"
                "\trow(x, 'A', 'B', 'A');\n\tj = 1;\n"
                "\twhile (j++ < y - 1)\n\t\trow(x, 'B', ' ', 'B');\n"
                "\tif (y > 1)\n\t\trow(x, 'C', 'B', 'C');\n}\n",
                encoding="utf-8",
            )
            rep_r2 = grade_subject(
                KIT_ROOT, "piscine/rush_bsq/rush00", sub, enforce_norm=False
            )
            self.assertTrue(rep_r2.ok, rep_r2.trace_text)

    def test_10_cross_os_symbols_disasm_shell_tar_and_windows_guard(self) -> None:
        """Verify Darwin symbols, llvm/otool syscall regexes, shell chmod, AppleDouble, C build, win32 guard."""
        self.assertEqual(_normalize_symbol("___stdinp")[1], True)
        self.assertEqual(_normalize_symbol("___stdoutp")[1], True)
        self.assertEqual(_normalize_symbol("___stderrp")[1], True)
        self.assertEqual(_normalize_symbol("___error"), ("errno", False))
        self.assertEqual(_normalize_symbol("___memcpy_chk"), ("memcpy", False))

        self.assertIsNotNone(
            _RAW_SYSCALL_INSN_RE.search("    1040:\t0f 05                \tsyscall\n")
        )
        self.assertIsNotNone(
            _RAW_SYSCALL_INSN_RE.search("0000000100003f54\tsvc\t#0x80\n")
        )
        self.assertIsNotNone(
            _RAW_SYSCALL_INSN_RE.search("    1000: 0f 05                 syscall\n")
        )

        # Verify bocal/atomic_shell_reg.sh preserves file mode without GNU chmod --reference.
        with tempfile.TemporaryDirectory() as td:
            db_file = Path(td) / "shells"
            db_file.write_text("/bin/sh\n", encoding="utf-8")
            os.chmod(db_file, 0o600)
            p_sh = subprocess.run(
                [
                    "/bin/sh",
                    str(KIT_ROOT / "bocal/atomic_shell_reg.sh"),
                    str(db_file),
                    "/bin/zsh",
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(p_sh.returncode, 0, p_sh.stderr)
            self.assertEqual(os.stat(db_file).st_mode & 0o777, 0o600)

        # Verify AppleDouble `._test1` sidecar file inside exo2.tar does not fail Shell 00 ex02.
        with tempfile.TemporaryDirectory() as td:
            sub = Path(td)
            tar_p = sub / "exo2.tar"
            with tarfile.open(tar_p, "w") as tf:

                def _add_dir(name: str, mode: int) -> None:
                    ti = tarfile.TarInfo(name)
                    ti.type = tarfile.DIRTYPE
                    ti.mode = mode
                    tf.addfile(ti)

                def _add_file(name: str, data: bytes, mode: int) -> None:
                    ti = tarfile.TarInfo(name)
                    ti.size = len(data)
                    ti.mode = mode
                    tf.addfile(ti, io.BytesIO(data))

                _add_dir("test0", 0o715)
                _add_file("._test1", b"appledouble", 0o644)
                _add_file("test1", b"1234", 0o714)
                _add_dir("test2", 0o504)
                _add_file("test3", b"x", 0o404)
                _add_file("test4", b"ab", 0o641)
                ti5 = tarfile.TarInfo("test5")
                ti5.type = tarfile.LNKTYPE
                ti5.linkname = "test3"
                ti5.mode = 0o404
                tf.addfile(ti5)
                ti6 = tarfile.TarInfo("test6")
                ti6.type = tarfile.SYMTYPE
                ti6.linkname = "test0"
                tf.addfile(ti6)

            shell_res = evaluate_shell_exercise(
                KIT_ROOT,
                "exo2",
                sub,
                {"type": "shell", "expected_files": ["exo2.tar"]},
                subj_dir=KIT_ROOT / "subjects/piscine/shell00/exo2",
            )
            self.assertTrue(shell_res.ok, shell_res.trace_lines)

        # Verify sandbox_harness.c compiles cleanly with gcc and clang under -Wall -Wextra -Werror.
        with tempfile.TemporaryDirectory() as td:
            for compiler in ("gcc", "clang"):
                if shutil.which(compiler) is None:
                    continue
                obj = Path(td) / f"harness_{compiler}.o"
                cp = subprocess.run(
                    [
                        compiler,
                        "-Wall",
                        "-Wextra",
                        "-Werror",
                        f"-I{KIT_ROOT / 'trusted_harness'}",
                        f"-I{KIT_ROOT / 'third_party/tsoding_arena'}",
                        "-DDT_WRAP_MALLOC",
                        "-c",
                        str(KIT_ROOT / "deepthought/sandbox_harness.c"),
                        "-o",
                        str(obj),
                    ],
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(cp.returncode, 0, f"{compiler} failed: {cp.stderr}")

        # Verify native Windows CLI entrypoints fail cleanly with exit code 2.
        for cli in ("bin/examshell", "bin/moulinette", "bin/deepthought"):
            wp = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    f"import runpy, sys; sys.platform='win32'; runpy.run_path({str(KIT_ROOT / cli)!r})",
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(wp.returncode, 2, f"{cli}: {wp.stdout} {wp.stderr}")
            self.assertIn("Native Windows is not supported", wp.stderr)

    def test_11_scorecard_quota_gate1_and_79_col_bounds(self) -> None:
        """Scorecard must classify quota rejections as Gate 1 and stay <= 79 visible cols."""
        self.assertEqual(
            classify_five_gates("Vogsphere quota exceeded (>100 MB)", False),
            (True, False, False, False, False),
        )
        theme = ThemeEngine("42-cluster")
        for status in (
            "Vogsphere quota exceeded (>100 MB)",
            "Does not compile (main() in function exercise)",
            "Cheating (-42): Very long forbidden function description exceeding column width",
        ):
            rep = GradeReport("ft_putchar", False, status, status, "")
            for style in ("dots", "badges"):
                rendered = render_five_gate_scorecard(rep, theme, style=style)
                for line in rendered.splitlines():
                    self.assertLessEqual(
                        visible_len(line),
                        79,
                        f"[{style}] exceeded 79 cols: {ANSI_ESCAPE_RE.sub('', line)!r}",
                    )
                if "quota" in status.lower():
                    first_gate_line = rendered.splitlines()[1]
                    self.assertTrue(
                        "KO" in first_gate_line or "FAIL" in first_gate_line,
                        f"Expected Gate 1 fail in: {first_gate_line!r}",
                    )

    def test_12_deepthought_cli_nested_rush01_resolution(self) -> None:
        """bin/deepthought must resolve single-project nested srcs/*.c repos like rush01."""
        dt_cli = _load_script_module(
            KIT_ROOT / "bin/deepthought", "bin_deepthought_mod"
        )
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "srcs").mkdir()
            (repo / "srcs" / "main.c").write_text("int main(void) { return (0); }\n")
            resolved = dt_cli.resolve_exercise_turnin_dir(
                repo,
                "ex00",
                "rush01",
                "rush01",
                ["*.c", "*.h"],
                allow_root_glob=True,
            )
            self.assertEqual(resolved, repo)

    def test_13_rush00_authentic_no_arg_main_passes_all_sizes_and_variants(
        self,
    ) -> None:
        """Rush 00 submissions with hardcoded rush(5, 3) main.c must pass all size/variant tests."""
        with tempfile.TemporaryDirectory() as td:
            sub = Path(td)
            (sub / "ft_putchar.c").write_text(
                "#include <unistd.h>\nvoid\tft_putchar(char c)\n{\n\twrite(1, &c, 1);\n}\n",
                encoding="utf-8",
            )
            (sub / "main.c").write_text(
                "void\trush(int x, int y);\n\n"
                "int\tmain(void)\n{\n\trush(5, 3);\n\treturn (0);\n}\n",
                encoding="utf-8",
            )
            (sub / "rush04.c").write_text(
                "void\tft_putchar(char c);\n\n"
                "static void\trow(int x, char l, char m, char r)\n{\n\tint\ti;\n\n"
                "\tft_putchar(l);\n\ti = 1;\n\twhile (i++ < x - 1)\n\t\tft_putchar(m);\n"
                "\tif (x > 1)\n\t\tft_putchar(r);\n\tft_putchar('\\n');\n}\n\n"
                "void\trush(int x, int y)\n{\n\tint\tj;\n\n"
                "\tif (x <= 0 || y <= 0)\n\t\treturn ;\n"
                "\trow(x, 'A', 'B', 'C');\n\tj = 1;\n"
                "\twhile (j++ < y - 1)\n\t\trow(x, 'B', ' ', 'B');\n"
                "\tif (y > 1)\n\t\trow(x, 'C', 'B', 'A');\n}\n",
                encoding="utf-8",
            )
            rep_ok = grade_subject(
                KIT_ROOT,
                "piscine/rush_bsq/rush00",
                sub,
                strict=True,
                enforce_norm=False,
            )
            self.assertTrue(rep_ok.ok, rep_ok.trace_text)

            # Broken main.c must still fail compilation even though grading uses its own driver.
            (sub / "main.c").write_text(
                "int main(void) { broken_syntax }\n", encoding="utf-8"
            )
            rep_bad_main = grade_subject(
                KIT_ROOT, "piscine/rush_bsq/rush00", sub, enforce_norm=False
            )
            self.assertFalse(rep_bad_main.ok)
            self.assertEqual(rep_bad_main.status, "Does not compile")

    def test_14_c_program_strict_malloc_null_and_stdin_chunk_read(self) -> None:
        """Strict c_program mode must catch unprotected malloc NULL and short read() bugs."""
        with tempfile.TemporaryDirectory() as td:
            # 1. Unprotected malloc() NULL dereference inside an otherwise working `bsq` build.
            null_dir = Path(td) / "null_bsq"
            shutil.copytree(KIT_ROOT / "corrections/piscine/rush_bsq/bsq", null_dir)
            solve_src = (null_dir / "solve.c").read_text(encoding="utf-8")
            (null_dir / "solve.c").write_text(
                solve_src.replace("if (!dp)\n\t\treturn ;", "dp[0] = 0;"),
                encoding="utf-8",
            )
            rep_null = grade_subject(
                KIT_ROOT,
                "piscine/rush_bsq/bsq",
                null_dir,
                strict=True,
                enforce_norm=False,
            )
            self.assertFalse(rep_null.ok)
            self.assertIn("null_check", rep_null.status)

            # 2. Single-shot read() in Piscine bsq (default) & exams/filter (opt-in) fails 1-byte stdin chunked_read.
            chunk_bsq = Path(td) / "chunk_bsq"
            shutil.copytree(KIT_ROOT / "corrections/piscine/rush_bsq/bsq", chunk_bsq)
            bsq_main = (chunk_bsq / "main.c").read_text(encoding="utf-8")
            (chunk_bsq / "main.c").write_text(
                bsq_main.replace(
                    "while (r > 0 && len + r < 65535)",
                    "if (fd == 0 && r > 0) len += r;\n\twhile (fd != 0 && r > 0 && len + r < 65535)",
                ),
                encoding="utf-8",
            )
            rep_bsq_chunk = grade_subject(
                KIT_ROOT,
                "piscine/rush_bsq/bsq",
                chunk_bsq,
                strict=True,
                enforce_norm=False,
            )
            self.assertFalse(rep_bsq_chunk.ok, rep_bsq_chunk.trace_text)
            self.assertIn("chunked_read", rep_bsq_chunk.status)

            chunk_dir = Path(td) / "chunk_filter"
            chunk_dir.mkdir()
            flt_src = (KIT_ROOT / "corrections/exams/filter/filter.c").read_text(
                encoding="utf-8"
            )
            (chunk_dir / "filter.c").write_text(
                flt_src.replace(
                    "while ((r = read(0, buf + len, cap - len)) > 0)",
                    "if ((r = read(0, buf + len, cap - len)) > 0)",
                ),
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"DT_STRICT_CHUNK_READ": "1"}):
                rep_chunk = grade_subject(
                    KIT_ROOT,
                    "exams/filter",
                    chunk_dir,
                    is_exam=True,
                    strict=True,
                    enforce_norm=False,
                )
            self.assertFalse(rep_chunk.ok, rep_chunk.trace_text)
            self.assertIn("Strict KO", rep_chunk.status)

    def test_15_cpp_leak_and_cheat_gates_and_python_gate1(self) -> None:
        """C++ evaluator must catch new/delete leaks and system(); Python must enforce Gate 1."""
        with tempfile.TemporaryDirectory() as td:
            # 1. C++ memory leak via unfreed `new int(1)` in cpp_module_00.
            cpp_leak = Path(td) / "cpp_leak"
            shutil.copytree(KIT_ROOT / "corrections/exams/cpp_module_00", cpp_leak)
            hpp = (cpp_leak / "Warlock.hpp").read_text(encoding="utf-8")
            (cpp_leak / "Warlock.cpp").write_text(
                (cpp_leak / "Warlock.cpp")
                .read_text(encoding="utf-8")
                .replace(
                    "std::cout << _name",
                    "volatile int *_l = new int(1); (void)_l; std::cout << _name",
                    1,
                ),
                encoding="utf-8",
            )
            self.assertTrue(bool(hpp))
            rep_leak = grade_subject(
                KIT_ROOT, "exams/cpp_module_00", cpp_leak, is_exam=True, strict=True
            )
            self.assertFalse(rep_leak.ok)
            self.assertIn("Leak KO", rep_leak.status)

            # 2. C++ forbidden system() call blocked as Cheating (-42).
            cpp_cheat = Path(td) / "cpp_cheat"
            shutil.copytree(KIT_ROOT / "corrections/exams/cpp_module_00", cpp_cheat)
            (cpp_cheat / "Warlock.cpp").write_text(
                "#include <cstdlib>\n"
                + (cpp_cheat / "Warlock.cpp")
                .read_text(encoding="utf-8")
                .replace(
                    "std::cout << _name", 'std::system("true"); std::cout << _name', 1
                ),
                encoding="utf-8",
            )
            rep_cheat = grade_subject(
                KIT_ROOT, "exams/cpp_module_00", cpp_cheat, is_exam=True, strict=True
            )
            self.assertFalse(rep_cheat.ok)
            self.assertEqual(rep_cheat.status, "Cheating (-42)")

            # 3. Golden C++ modules still pass 100/100 with operator new/delete instrumentation.
            for mod in ("exams/cpp_module_01", "exams/cpp_module_02"):
                rep_ok = grade_subject(
                    KIT_ROOT,
                    mod,
                    KIT_ROOT / "corrections" / mod,
                    is_exam=True,
                    strict=True,
                )
                self.assertTrue(rep_ok.ok, rep_ok.trace_text)

            # 4. Python evaluator Gate 1 blocks symlinks and extraneous files.
            py_sym = Path(td) / "py_sym"
            py_sym.mkdir()
            (py_sym / "real.py").write_text("print(1)\n", encoding="utf-8")
            (py_sym / "sol.py").symlink_to(py_sym / "real.py")
            rep_py_sym = evaluate_python_exercise(
                KIT_ROOT / "subjects",
                "sol",
                py_sym,
                {"type": "python", "expected_files": ["sol.py"]},
                [],
                {},
            )
            self.assertFalse(rep_py_sym.ok)
            self.assertEqual(rep_py_sym.status, "Cheating (-42)")

            py_extra = Path(td) / "py_extra"
            py_extra.mkdir()
            (py_extra / "sol.py").write_text("print(1)\n", encoding="utf-8")
            (py_extra / "extra.txt").write_text("leftover", encoding="utf-8")
            rep_py_extra = evaluate_python_exercise(
                KIT_ROOT / "subjects",
                "sol",
                py_extra,
                {"type": "python", "expected_files": ["sol.py"]},
                [],
                {},
            )
            self.assertFalse(rep_py_extra.ok)
            self.assertIn("Extraneous file", rep_py_extra.status)

    def test_16_darwin_sip_dyld_insert_only_for_student_macho(self) -> None:
        """Darwin DYLD_INSERT_LIBRARIES must attach only for local student Mach-O binaries."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            work = root / "work"
            work.mkdir()
            outside = root / "outside_macho"
            outside.write_bytes(b"\xcf\xfa\xed\xfe" + b"\x00" * 16)
            macho64 = work / "user_exe"
            macho64.write_bytes(b"\xcf\xfa\xed\xfe" + b"\x00" * 16)
            macho_fat = work / "fat_exe"
            macho_fat.write_bytes(b"\xca\xfe\xba\xbe" + b"\x00" * 16)
            script = work / "script.sh"
            script.write_bytes(b"#!/bin/sh\necho hi\n")
            fake_dylib = root / "libsandbox_harness_deadbeef.dylib"
            fake_dylib.write_bytes(b"\xcf\xfa\xed\xfe")
            custom_dylib = str(root / "custom.dylib")

            base_env = {
                "DT_CHECK_LEAKS": "1",
                "DYLD_INSERT_LIBRARIES": f"{fake_dylib}:{custom_dylib}",
            }
            with (
                mock.patch.object(sys, "platform", "darwin"),
                mock.patch(
                    "deepthought.grader._ensure_darwin_sandbox_dylib",
                    return_value=fake_dylib,
                ),
            ):
                env_m64 = _sanitize_child_env(
                    base_env, work, cmd=["./user_exe"], shell=False
                )
                self.assertIn(str(fake_dylib), env_m64.get("DYLD_INSERT_LIBRARIES", ""))
                self.assertIn(custom_dylib, env_m64["DYLD_INSERT_LIBRARIES"])

                env_fat = _sanitize_child_env(
                    {"DT_FAIL_MALLOC_AT": "1"}, work, cmd=[str(macho_fat)], shell=False
                )
                self.assertEqual(env_fat.get("DYLD_INSERT_LIBRARIES"), str(fake_dylib))

                for cmd_case, sh_flag in (
                    ("./user_exe", True),
                    (["/bin/sh", "script.sh"], False),
                    ([sys.executable, "__dt_harness_1.py", "./user_exe"], False),
                    (["/usr/bin/python3", "test.py"], False),
                    (["make"], False),
                    (["cc", "main.c"], False),
                    (["./script.sh"], False),
                    ([str(outside)], False),
                ):
                    env_non = _sanitize_child_env(
                        base_env, work, cmd=cmd_case, shell=sh_flag
                    )
                    dyld_val = env_non.get("DYLD_INSERT_LIBRARIES", "")
                    self.assertNotIn(
                        "libsandbox_harness_",
                        dyld_val,
                        f"Unexpected harness dylib for {cmd_case!r} shell={sh_flag}",
                    )
                    self.assertIn(custom_dylib, dyld_val)

    def test_17_setsid_grandchild_killed_on_early_exit_and_timeout(self) -> None:
        """_run_isolated must kill setsid() grandchildren and preserve signal/ENOENT contracts."""
        if not sys.platform.startswith("linux"):
            self.skipTest("Linux subreaper / CLONE_NEWPID test")

        with tempfile.TemporaryDirectory() as td:
            work = Path(td)
            lock_early = work / "lock_early"
            lock_to = work / "lock_timeout"
            lock_ns = work / "lock_no_pidns"
            for lp in (lock_early, lock_to, lock_ns):
                lp.write_text("", encoding="utf-8")

            daemon_src = work / "daemon_setsid.c"
            daemon_src.write_text(
                "#include <fcntl.h>\n"
                "#include <stdlib.h>\n"
                "#include <sys/file.h>\n"
                "#include <unistd.h>\n"
                "int main(int argc, char **argv) {\n"
                "    int sleep_parent = (argc > 2 && argv[2][0] == '1');\n"
                "    pid_t pid = fork();\n"
                "    if (pid == 0) {\n"
                "        setsid();\n"
                "        int fd = open(argv[1], O_RDWR | O_CREAT, 0600);\n"
                "        if (fd >= 0) flock(fd, LOCK_EX);\n"
                "        close(0); close(1); close(2);\n"
                "        sleep(30);\n"
                "        _exit(0);\n"
                "    }\n"
                "    usleep(50000);\n"
                "    if (sleep_parent) sleep(30);\n"
                "    return 0;\n"
                "}\n",
                encoding="utf-8",
            )
            sig_src = work / "sig_exit.c"
            sig_src.write_text(
                "#include <signal.h>\n"
                "int main(int argc, char **argv) {\n"
                "    (void)argv;\n"
                "    if (argc > 1) raise(SIGSEGV);\n"
                "    return 11;\n"
                "}\n",
                encoding="utf-8",
            )
            daemon_bin = work / "daemon_setsid"
            sig_bin = work / "sig_exit"
            subprocess.run(
                ["cc", "-O2", str(daemon_src), "-o", str(daemon_bin)], check=True
            )
            subprocess.run(["cc", "-O2", str(sig_src), "-o", str(sig_bin)], check=True)

            # 1. Early parent exit with a detached setsid() child holding an exclusive flock.
            t0 = time.monotonic()
            with self.assertRaises(subprocess.TimeoutExpired):
                _run_isolated(
                    [str(daemon_bin), str(lock_early), "0"], cwd=work, timeout=2.0
                )
            self.assertLess(time.monotonic() - t0, 1.5)
            with lock_early.open("r+") as fh:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

            # 2. Timeout kill when both parent and setsid() grandchild sleep while holding flock.
            with self.assertRaises(subprocess.TimeoutExpired):
                _run_isolated(
                    [str(daemon_bin), str(lock_to), "1"], cwd=work, timeout=0.25
                )
            with lock_to.open("r+") as fh:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

            # 3. Verify PR_SET_CHILD_SUBREAPER sweep works directly even without CLONE_NEWPID.
            sub_bin = _ensure_linux_subreaper(KIT_ROOT)
            self.assertIsNotNone(sub_bin)
            proc = subprocess.Popen(
                [str(sub_bin), "--", str(daemon_bin), str(lock_ns), "1"],
                cwd=str(work),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            time.sleep(0.15)
            os.kill(proc.pid, signal.SIGUSR1)
            proc.wait(timeout=2.0)
            with lock_ns.open("r+") as fh:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

            # 4. Verify signal fidelity (-11 vs exit 11) and FileNotFoundError parity.
            r_sig = _run_isolated([str(sig_bin), "crash"], cwd=work, timeout=2.0)
            self.assertEqual(r_sig.returncode, -11)
            r_exit = _run_isolated([str(sig_bin)], cwd=work, timeout=2.0)
            self.assertEqual(r_exit.returncode, 11)
            with self.assertRaises(FileNotFoundError):
                _run_isolated([str(work / "does_not_exist")], cwd=work, timeout=2.0)


if __name__ == "__main__":
    unittest.main()

# Magrathea Architecture Specification

> **Related Docs**: [README.md](../README.md) | [CORE_ENGINE_5_GATES.md](CORE_ENGINE_5_GATES.md) | [ARCHITECTURE_SPECIFICATION.md](ARCHITECTURE_SPECIFICATION.md)

## 1. Overview

**Magrathea** is a lightweight, self-contained, standalone implementation of the official **42 / 1337 Coding School Evaluation and Examination Ecosystem**. It provides a fully autonomous, offline-capable environment containing the classic **ExamShell** (`examshell`), the automated continuous grader **Moulinette** (`moulinette`), the core evaluation engine **Deepthought** (`deepthought`), and official coding standard linters **Norminette** (`norminette`) and **Shnorm** (`shnorm`).

The entire repository requires zero external package managers or network dependencies. It runs directly across POSIX-compliant environments (Linux, macOS, BSD, and Windows WSL2; native Windows exits cleanly with WSL2 guidance).

---

## 2. Directory Structure

```text
magrathea/
├── README.md               # User onboarding guide and quickstart reference
├── Makefile                # Build and verification targets
├── install.sh              # System dependency check and ~/.local/bin symlink installer
├── examshell -> bin/examshell
├── moulinette -> bin/moulinette
├── bin/                    # First-party CLI binaries and helper tools
│   ├── moulinette          # Interactive Moulinette REPL & batch exercise grader
│   ├── examshell           # Timed ExamShell REPL simulation with Vogsphere git push
│   ├── deepthought         # Headless 5-gate grading runner
│   ├── norminette          # 42 Norm v3 static C code analyzer
│   ├── shnorm              # 42 Shell script style & security linter
│   ├── pforge              # Pool & subject scaffolding utility
│   ├── ft_lock             # Cluster lock checker (Linux D-Bus/logind, macOS CGSession)
│   └── ...
├── bocal/                  # Cluster workstation scripts (Bocal administration)
├── deepthought/            # Core Python & C11 grading engine & UI subsystems
│   ├── compiler_and_symbols.py  # ISO C #if eval, AST/nm -u & post-link symbol gate
│   ├── grader.py                # 5-gate grading orchestrator & sandbox runner
│   ├── makefile_and_repo.py     # Unfolded Makefile line-continuation & flag auditor
│   ├── scorecard.py             # Bounded <=79-col 5-gate scorecard formatter
│   ├── shell_evaluator.py       # Shell grader & AppleDouble-safe tar verifier
│   ├── sandbox_harness.c        # Malloc redzone canary, OOM/read fault & leak sentinel
│   ├── dt_subreaper.c           # Linux CLONE_NEWPID + PR_SET_CHILD_SUBREAPER supervisor
│   ├── ui_theme.py              # 4-palette ANSI theme engine & diff highlighter
│   └── vogsphere.py             # Bare Git repository & 100 MiB quota verifier
├── trusted_harness/        # C11 Arena-01 adapter & compiler/leak guards
│   ├── dt_arena.c          # mmap-backed dual-domain arena allocator
│   ├── dt_compiler_guard.c # Include restriction pre-scanner
│   └── dt_sandbox_harness.h
├── third_party/            # Bundled upstream components
│   ├── norminette/         # Official 42 Norminette (3.3.60)
│   └── tsoding_arena/      # arena.h mmap region allocator with PROT_NONE guard page
├── docs/                   # Technical specifications & coding guidelines
│   ├── ARCHITECTURE.md     # This architecture reference
│   ├── CORE_ENGINE_5_GATES.md
│   ├── ARCHITECTURE_SPECIFICATION.md
│   └── c-piscine/          # Multilingual 42 Coding Guidelines
├── pools/                  # Curriculum tracks and examination definitions (YAML)
│   ├── exams/              # 18 Exam tracks + aliases.yml
│   └── piscine/            # 21 Piscine catalogs across 17 subject trees
├── subjects/               # 439 Canonical exercise subjects
│   ├── exams/              # 303 exam exercises
│   └── piscine/            # 136 piscine exercises (including 20 official PDFs)
├── corrections/            # Reference solutions for all 439 exercises
├── schemas/                # JSON/YAML validation schemas
├── templates/              # Pool, scale, and profile templates
├── vogsphere/              # Local bare git repository simulation
└── workspace/              # Student work area
    ├── rendu/              # Default turn-in folder for code submissions
    └── subject/            # Current exercise subject folder in ExamShell
```

---

## 3. The 5-Gate Grading Pipeline

Deepthought subjects student submissions through an unyielding 5-gate pipeline:

```mermaid
flowchart LR
    A["Turn-in Code"] --> G1["Gate 1: Files, Quota, Makefile & Norm"]
    G1 -->|"Pass"| G2["Gate 2: AST & Symbol Whitelist"]
    G1 -->|"Fail"| F["Grading Trace: KO"]
    G2 -->|"Pass"| G3["Gate 3: GCC/Clang -Werror"]
    G2 -->|"Fail"| F
    G3 -->|"Pass"| G4["Gate 4: Sandbox & Memory Sentinel"]
    G3 -->|"Fail"| F
    G4 -->|"Pass"| G5["Gate 5: Differential Oracle"]
    G4 -->|"Fail"| F
    G5 -->|"Pass"| P["Result: 100% OK"]
    G5 -->|"Fail"| F
```

1. **Gate 1: Turn-In, Quota, Makefile & Norm (`norminette` / `shnorm` / `makefile_and_repo.py`)**:
   - Validates Vogsphere `100 MiB` repository limits (`Vogsphere quota exceeded (>100 MB)`), turn-in filenames, symlinks, file sizes (`>1 MiB`), extraneous files (across C, C++, and Python), and unfolded `Makefile` line continuations against forbidden wildcards or `-static`/`-nostdlib` flags.
   - Enforces official 42 Norminette v3 (`<= 25` lines/function, `<= 5` functions/file, `<= 4` params, `while`-only control flow) and POSIX Sh-Norm v4.2.

2. **Gate 2: AST, Preprocessor & Symbol Whitelist (`compiler_and_symbols.py`)**:
   - Pre-scans C/C++ sources using line-splice normalization and an O(N) ISO C `#if` constant-expression evaluator, blocking unauthorized `#include` paths, `asm`, C++ `system`/`popen`, and `__attribute__((constructor))` / `.init_array` hooks.
   - Audits both object files and final linked binaries via `nm -u` (`verify_binary_symbols`) alongside cross-OS disassembly (`objdump`, `llvm-objdump`, `otool -tv`) to reject unapproved functions and raw syscall instructions.

3. **Gate 3: Strict Compilation (`gcc` & `clang`)**:
   - Compiles submissions against generated harnesses under `-Wall -Wextra -Werror` (including dual `gcc`/`clang` checks in `--strict` mode, authentic parameterless `Rush 00` `main.c` verification, and C++98 `must_not_compile` negative checks).

4. **Gate 4: Runtime Sandbox & Memory Sentinel (`sandbox_harness.c` & `dt_subreaper.c`)**:
   - Masks `corrections/`, `subjects/`, and `pools/` inside an unprivileged Linux user/mount namespace (`CLONE_NEWUSER | CLONE_NEWNS | CLONE_NEWIPC | CLONE_NEWPID` + `mode=000` `tmpfs`), with `dt_subreaper.c` (`PR_SET_CHILD_SUBREAPER`) killing detached `setsid()` grandchildren on early exit or timeout.
   - Enforces clamped POSIX `rlimit`s and surrounds student heap allocations with 16-byte front (`0x5A`) and rear (`0xA5`) redzone canaries via GNU `ld` `--wrap` on Linux/WSL2 (including Makefile compiler-driver shims), Mach-O `__DATA,__interpose` dylibs gated to local student Mach-O binaries on macOS, and C++98 `operator new`/`delete` forwarding.
   - Detects buffer overflows (`43`), invalid/arena frees (`44`), allocation tracking exhaustion (`45`), double frees (`46`/`6`), unfreed blocks at exit (`42`), unprotected `malloc() == NULL` (`DT_FAIL_MALLOC_AT`), and short-read loops (`DT_CHUNK_READ`).

5. **Gate 5: Differential Output Oracle (`grader.py` & `ui_theme.py`)**:
   - Executes fixed, boundary, and differential oracle vectors, scanning full streams in `O(min(|exp|, |act|))` so mismatches past `8 KiB` are localized accurately and rendered inside `<= 79`-column intra-line reverse-video diffs.

---

## 4. Key CLI Binaries

- **`examshell`**: Interactive terminal application replicating the authentic 42 examination environment (`v0.1.1`) with timers, level progression, bare Vogsphere quota/Git push verification, and practice tooling.
- **`moulinette`**: Dual-mode curriculum explorer and grader supporting module/exercise evaluation, `--init`, `subject`, `--watch`, `--json`, and bounded 5-gate scorecards.
- **`deepthought`**: Headless CLI interface to the 5-gate grader for scripted evaluations and CI pipelines.
- **`norminette` & `shnorm`**: Standalone 42 Norm v3 and POSIX Shell Norm v4.2 analyzers.

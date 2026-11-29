# 42 / 1337 Deepthought Moulinette — 5-Gate Engine Architecture & Core Specification

> **Document Status**: Production Systems Architecture Specification  
> **Related Docs**: [README.md](../README.md) | [ARCHITECTURE.md](ARCHITECTURE.md) | [ARCHITECTURE_SPECIFICATION.md](ARCHITECTURE_SPECIFICATION.md)  
> **Source Modules**: `deepthought/grader.py`, `deepthought/compiler_and_symbols.py`, `deepthought/makefile_and_repo.py`, `deepthought/scorecard.py`, `deepthought/sandbox_harness.c`, `deepthought/dt_subreaper.c`, `trusted_harness/dt_arena.c`

---

## 1. The 5 Evaluation Gates & Exit Codes

Moulinette and Deepthought evaluate every submission sequentially through a 5-gate pipeline. Failure at any gate immediately halts grading and reports a deterministic status:

| Gate | Name | Trigger / Command | Exit / Signal Code |
| :--- | :--- | :--- | :--- |
| **Gate 1** | Files, Quota, Makefile & Norm | Turn-in layout, `100 MiB` quota, unfolded `Makefile` rules, `norminette` / `shnorm` | `Nothing turned in` / `Vogsphere quota exceeded (>100 MB)` / `Norme KO` / `Makefile KO` |
| **Gate 2** | AST & Symbol Whitelist | Line-spliced `#include` + ISO C `#if` eval, `.init_array`/asm scan, object & post-link `nm -u` + syscall check | `Cheating (-42)` / `Forbidden function` |
| **Gate 3** | Strict Compilation | `-Wall -Wextra -Werror` (dual `gcc`+`clang` under `--strict`, Rush 00 driver, C++ `must_not_compile`) | `Does not compile` |
| **Gate 4** | Sandbox & Memory Sentinel | C11 Sentinel (`0x5A`/`0xA5` redzones) + Arena-01 + `--strict` OOM/`read()` torture + subreaper | `42` (Leak), `43` (Redzone), `44` (Invalid/Arena Free), `45` (Cap), `46`/`6` (Double Free), `Strict KO` |
| **Gate 5** | Differential & Edge Oracle | Full-stream mismatch locator + `<= 79`-column `cat -vE` intra-line unified diffing | `Diff KO :(` / `OK :)` |

---

## 2. Memory Isolation & Canary Sandboxing

- **Linux & WSL2 (`GNU ld`)**: Student binaries (C functions, C programs, Makefile builds via compiler-driver shims, and C++98 via `operator new`/`delete` forwarding) link against `deepthought/sandbox_harness.c` using `-DDT_WRAP_MALLOC` and `-Wl,--wrap=malloc,calloc,realloc,reallocarray,strdup,strndup,free,read,exit,_exit,_Exit`.
- **macOS (`darwin` Apple `ld64`)**: Compiled with `-DDT_DARWIN_INTERPOSE` into a cached Mach-O `__DATA,__interpose` dylib injected via `DYLD_INSERT_LIBRARIES` **only** when directly executing local student Mach-O binaries (never on `shell=True`, `/bin/sh`, `/usr/bin/python3`, or host compilers/tools, respecting Apple SIP).

Every dynamic allocation is bounded by 16-byte front and rear redzones filled with distinct asymmetric canary patterns:

```c
#define DT_LEFT_REDZONE_SIZE 16
#define DT_RIGHT_REDZONE_SIZE 16
#define DT_LEFT_CANARY 0x5A
#define DT_RIGHT_CANARY 0xA5
```

### Allocation Lifecycle
1. **Padded Allocation**: `malloc`/`calloc`/`realloc`/`reallocarray`/`strdup`/`strndup` wrappers allocate `16 + size + 16` bytes, stamping `0x5A` before the user pointer and `0xA5` immediately after `size` bytes.
2. **Dual-Domain Arena Separation**: Tracking nodes (`t_alloc_node`) and harness scratch buffers live inside `trusted_harness/dt_arena.c` (`mmap`-backed `ARENA_BACKEND_LINUX_MMAP` regions terminated by a trailing `mprotect(..., PROT_NONE)` hardware guard page), isolated from student heap pointers.
3. **Free & Double-Free Validation**: `free`/`dt_free` validates arena ownership (Exit `44`), untracked/misaligned pointers (Exit `44`), inactive/double-freed nodes (`[DOUBLE FREE KO]`, Exit `46` / `6`), and redzone integrity (Exit `43`).
4. **Termination Audit (`on_exit` / `exit` / `_exit` / `_Exit`)**: At process exit, remaining active allocations trigger redzone checks (Exit `43`) and unfreed-block leak detection (Exit `42` when `DT_CHECK_LEAKS=1` and exit status is `0`).

---

## 3. Core Engine Source Components

1. **`deepthought/grader.py`**: 5-gate pipeline orchestrator, YAML schema/depth/size validator (`_safe_load_yaml`), Linux user/mount/IPC/PID namespace isolation masking `corrections/`, `subjects/`, and `pools/` (`mode=000` `tmpfs`), fail-closed `DT_REQUIRE_NAMESPACE_SANDBOX=1` enforcement, POSIX `rlimit`s, `--strict` `DT_FAIL_MALLOC_AT`/`DT_CHUNK_READ` torture replays, and `O(min(|exp|, |act|))` differential checking.
2. **`deepthought/dt_subreaper.c`**: Linux process supervisor enabling `PR_SET_CHILD_SUBREAPER` and acting as `PID 1` under `CLONE_NEWPID` (with `/proc/<self>/task/<self>/children` fallback sweep) so `setsid()` / double-forked descendants terminate deterministically on worker exit or timeout while preserving exact `-sig` signals and `execvp` errors.
3. **`deepthought/compiler_and_symbols.py`**: Normalizes C line splicing (`\\\n`), evaluates ISO C `#if` expressions in fallback mode, blocks `__attribute__((constructor))`/`.init_array`/raw syscalls (`objdump` / `llvm-objdump` / `otool -tv`), and audits post-link `nm -u` symbols against `meta.yml`.
4. **`deepthought/sandbox_harness.c` & `trusted_harness/`**: Thread-safe memory interceptor, `DT_FAIL_MALLOC_AT` OOM fault injector, `DT_CHUNK_READ=1` partial-read tester, and guarded Arena-01 backend (`dt_arena.c` + `arena.h`).

---

## 4. Verification & Testing

```bash
make check               # Verify host toolchain and Python 3.10+
make shnorm              # Audit all POSIX shell scripts
make norm                # Run official 42 Norminette on workspace/
make test                # Execute the full Python & C unittest suite
./bin/moulinette doctor  # Inspect compilers, namespace sandbox & temp exec root
```

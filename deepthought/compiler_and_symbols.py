r"""
deepthought.compiler_and_symbols
Implements:
1. Official `cc -Wall -Wextra -Werror` compilation + Dual-Compiler Gate (`gcc` + `clang` in `--strict` mode).
2. Binary ELF/Mach-O symbol table verification via `nm -u` against `Allowed functions` (`white_list`).
   Uses `-fno-builtin` during `.o` inspection so `gcc`/`clang` never secretly replaces `printf("\n")`
   with `putchar` or `puts`, and permits compiler-emitted helpers when `printf` is allowed.
   Explicitly checks ABI intrinsics (`ABI_INTRINSICS`) and maps glibc internal symbols (`__ctype_b_loc`,
   `__isoc99_scanf`, `__libc_*`) back to canonical function names (`GRD-007`, `GRD-008`, `MUT-D07`).
3. Detection of forbidden `#include "*.c"` and forbidden `main()` in function exercises.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
import re
import shutil
import subprocess
import sys

# NOTE: memcpy, memmove, memset, and *scanf are intentionally EXCLUDED from
# INTRINSIC_SYMBOLS so that calling them without permission is caught (GRD-007).
INTRINSIC_SYMBOLS = {
    "stdin",
    "stdout",
    "stderr",
    "__stdin",
    "__stdout",
    "__stderr",
    "__stdinp",
    "___stdinp",
    "__stdoutp",
    "___stdoutp",
    "__stderrp",
    "___stderrp",
    "_IO_stdin_used",
    "___stack_chk_fail",
    "__stack_chk_fail",
    "_stack_chk_fail",
    "stack_chk_fail",
    "___stack_chk_guard",
    "__stack_chk_guard",
    "_stack_chk_guard",
    "stack_chk_guard",
    "__gmon_start__",
    "gmon_start__",
    "_ITM_deregisterTMCloneTable",
    "ITM_deregisterTMCloneTable",
    "_ITM_registerTMCloneTable",
    "ITM_registerTMCloneTable",
    "__cxa_finalize",
    "cxa_finalize",
    "__cxa_atexit",
    "cxa_atexit",
    "__libc_start_main",
    "libc_start_main",
    "dyld_stub_binder",
    "_GLOBAL_OFFSET_TABLE_",
    "GLOBAL_OFFSET_TABLE_",
    "mcount",
    "__fentry__",
    "fentry__",
    "___darwin_check_fd_set_overflow",
    "__darwin_check_fd_set_overflow",
    "__dso_handle",
    "__TMC_END__",
    "__data_start",
    "data_start",
    "__bss_start",
    "_edata",
    "_end",
    # GCC -ftrapv signed integer overflow runtime helpers
    "__addvsi3",
    "__subvsi3",
    "__mulvsi3",
    "__negvsi2",
    "__absvsi2",
    "__addvdi3",
    "__subvdi3",
    "__mulvdi3",
    "__negvdi2",
    "__absvdi2",
}

# Map glibc internal / macro-expanded symbols to canonical C function names (GRD-008, MUT-D07)
GLIBC_ALIAS_MAP = {
    "__ctype_b_loc": "isdigit",
    "__ctype_tolower_loc": "tolower",
    "__ctype_toupper_loc": "toupper",
    "__isoc99_scanf": "scanf",
    "isoc99_scanf": "scanf",
    "__isoc23_scanf": "scanf",
    "isoc23_scanf": "scanf",
    "__isoc99_fscanf": "fscanf",
    "isoc99_fscanf": "fscanf",
    "__isoc23_fscanf": "fscanf",
    "isoc23_fscanf": "fscanf",
    "__isoc99_sscanf": "sscanf",
    "isoc99_sscanf": "sscanf",
    "__isoc23_sscanf": "sscanf",
    "isoc23_sscanf": "sscanf",
    "__printf_chk": "printf",
    "__fprintf_chk": "fprintf",
    "__sprintf_chk": "sprintf",
    "__snprintf_chk": "snprintf",
    "__memcpy_chk": "memcpy",
    "__memmove_chk": "memmove",
    "__memset_chk": "memset",
    "__strcpy_chk": "strcpy",
    "__strncpy_chk": "strncpy",
    "__strcat_chk": "strcat",
    "__strncat_chk": "strncat",
    "__libc_malloc": "malloc",
    "__libc_free": "free",
    "__libc_calloc": "calloc",
    "__libc_realloc": "realloc",
    "__libc_write": "write",
    "__libc_read": "read",
    "__libc_open": "open",
    "__libc_close": "close",
    "__write": "write",
    "__read": "read",
    "__open": "open",
    "__close": "close",
    "__errno_location": "errno",
    "__error": "errno",
    "___error": "errno",
    "__xpg_basename": "basename",
    "xpg_basename": "basename",
    "_DefaultRuneLocale": "isalpha",
    "__DefaultRuneLocale": "isalpha",
    "__maskrune": "isalpha",
    "___maskrune": "isalpha",
    "__tolower": "tolower",
    "___tolower": "tolower",
    "__toupper": "toupper",
    "___toupper": "toupper",
}

MAX_SOURCE_FILE_BYTES = 1_048_576

FLAGS_DEFAULT = ["-Wall", "-Wextra", "-Werror"]
FLAGS_COMPILE_SAFE = [
    "-Wall",
    "-Wextra",
    "-Werror",
    "-Wno-builtin-declaration-mismatch",
    "-fno-builtin",
    "-D__NO_CTYPE",
]


@dataclass
class SymbolCheckResult:
    """Outcome of external symbol extraction and whitelist verification."""

    ok: bool
    undefined_symbols: list[str] = field(default_factory=list)
    forbidden_called: list[str] = field(default_factory=list)
    defined_symbols: list[str] = field(default_factory=list)
    raw_nm_output: str = ""
    reason: str = ""


@dataclass
class CompileResult:
    """Outcome of C compilation across compiler and flag configurations."""

    ok: bool
    command: str
    returncode: int
    stdout: str
    stderr: str
    dual_compiler_warnings: list[str] = field(default_factory=list)


def _strip_c_comments_only(text: str) -> str:
    """Join C backslash-newline splices and strip comments without wiping #include directives or string literals."""
    joined = re.sub(r"\\\r?\n", "", text)
    pattern = re.compile(
        r'("(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\')|(//.*?$|/\*.*?\*/)',
        re.DOTALL | re.MULTILINE,
    )
    return pattern.sub(lambda m: m.group(1) if m.group(1) else " ", joined)


def check_forbidden_c_includes(
    files: list[Path], submit_root: Path | None = None, allowed_root: Path | None = None
) -> list[str]:
    """Reject any #include of a source file (.c/.cpp/.cc/.cxx/.inc), any absolute or parent-traversal #include escaping submit_root, or computed macro #include."""
    violations: list[str] = []
    inc_any_re = re.compile(
        r'^\s*#\s*include(?:_next)?\s*[<"]([^>"]+)[>"]', re.MULTILINE
    )
    inc_macro_re = re.compile(
        r"^\s*#\s*include(?:_next)?\s+([A-Za-z_]\w*)", re.MULTILINE
    )
    valid_suffixes = {".c", ".h", ".cpp", ".hpp", ".cc", ".cxx", ".inc"}
    forbidden_src_exts = (".c", ".cpp", ".cc", ".cxx", ".inc")
    root_val = submit_root if submit_root is not None else allowed_root
    root_resolved = root_val.resolve() if root_val is not None else None
    for f in files:
        if f.suffix.lower() in valid_suffixes and f.exists():
            raw_txt = f.read_text(encoding="utf-8", errors="ignore")
            txt = _strip_c_comments_only(raw_txt)
            for m in inc_any_re.finditer(txt):
                target = m.group(1).strip()
                parts = [p for p in re.split(r"[/\\]+", target) if p]
                if target.lower().endswith(forbidden_src_exts):
                    violations.append(
                        f"{f.name}: forbidden #include of source file '{target}'"
                    )
                if target.startswith(("/", "\\")):
                    violations.append(
                        f"{f.name}: forbidden absolute #include '{target}'"
                    )
                elif ".." in parts:
                    if root_resolved is not None:
                        try:
                            resolved_cand = (f.resolve().parent / target).resolve()
                            if not resolved_cand.is_relative_to(root_resolved):
                                violations.append(
                                    f"{f.name}: forbidden parent-traversal #include '{target}'"
                                )
                        except (ValueError, RuntimeError):
                            violations.append(
                                f"{f.name}: forbidden parent-traversal #include '{target}'"
                            )
                    else:
                        violations.append(
                            f"{f.name}: forbidden parent-traversal #include '{target}'"
                        )
            for m in inc_macro_re.finditer(txt):
                violations.append(
                    f"{f.name}: forbidden macro-computed #include '{m.group(1)}'"
                )
    return violations


def strip_c_comments_and_strings(text: str) -> str:
    """Replace C line splices, comments, and string literals with spaces."""
    spliced = re.sub(r"\\\r?\n", "", text)
    pattern = re.compile(
        r'//.*?$|/\*.*?\*/|\'(?:\\.|[^\\\'])*\'|"(?:\\.|[^\\"])*"',
        re.DOTALL | re.MULTILINE,
    )
    return pattern.sub(" ", spliced)


_PP_TOKEN_RE = re.compile(
    r"\s*(?:"
    r"(?P<char>'(?:\\.|[^'\\])*')"
    r"|(?P<hex>0[xX][0-9a-fA-F]+[uUlL]*)"
    r"|(?P<dec>[0-9]+[uUlL]*)"
    r"|(?P<op>\|\||&&|<<|>>|<=|>=|==|!=|[()!~+\-*/%<>&^|?:])"
    r"|(?P<ident>[A-Za-z_]\w*)"
    r")"
)


def _tokenize_pp_expr(expr: str) -> list[tuple[str, str]]:
    """Tokenize an ISO C #if expression in O(M) for recursive-descent evaluation."""
    tokens: list[tuple[str, str]] = []
    pos = 0
    while pos < len(expr):
        m = _PP_TOKEN_RE.match(expr, pos)
        if not m:
            if expr[pos].isspace():
                pos += 1
                continue
            return []
        pos = m.end()
        kind = m.lastgroup or ""
        tokens.append((kind, m.group(kind)))
    return tokens


def _parse_pp_int(tok_kind: str, tok_val: str) -> int:
    """Decode an integer or character literal token into a Python int."""
    if tok_kind == "char":
        inner = tok_val[1:-1]
        if inner.startswith("\\") and len(inner) >= 2:
            esc = {"n": 10, "t": 9, "r": 13, "0": 0, "\\": 92, "'": 39, '"': 34}
            return esc.get(inner[1], ord(inner[1]))
        return ord(inner[0]) if inner else 0
    cleaned = tok_val.rstrip("uUlL")
    try:
        return int(cleaned, 0)
    except ValueError:
        return 0


def _eval_preproc_expr(expr: str, defined: dict[str, int]) -> bool:
    """Evaluate an ISO C §6.10.1 preprocessor constant expression in O(M).

    Because missing local headers can cause `cc -E` to fail, fallback `#if`
    filtering must evaluate `0`, `(0)`, `defined(TEST)`, and undefined macros
    faithfully so test-only `main()` blocks are excluded.
    """
    tokens = _tokenize_pp_expr(expr)
    if not tokens:
        return False
    cursor = [0]

    def peek() -> tuple[str, str] | None:
        """Return the next preprocessor token without advancing."""
        return tokens[cursor[0]] if cursor[0] < len(tokens) else None

    def advance() -> tuple[str, str]:
        """Consume and return the current preprocessor token."""
        tok = tokens[cursor[0]]
        cursor[0] += 1
        return tok

    def match_op(op: str) -> bool:
        """Consume `op` if it matches the next operator token."""
        tok = peek()
        if tok and tok[0] == "op" and tok[1] == op:
            cursor[0] += 1
            return True
        return False

    def parse_ternary() -> int:
        """Evaluate ternary `cond ? a : b` expressions."""
        cond = parse_or()
        if match_op("?"):
            t_val = parse_ternary()
            match_op(":")
            f_val = parse_ternary()
            return t_val if cond else f_val
        return cond

    def parse_or() -> int:
        """Evaluate logical OR `||` expressions."""
        val = parse_and()
        while match_op("||"):
            rhs = parse_and()
            val = 1 if (val or rhs) else 0
        return val

    def parse_and() -> int:
        """Evaluate logical AND `&&` expressions."""
        val = parse_bitor()
        while match_op("&&"):
            rhs = parse_bitor()
            val = 1 if (val and rhs) else 0
        return val

    def parse_bitor() -> int:
        """Evaluate bitwise OR `|` expressions."""
        val = parse_bitxor()
        while match_op("|"):
            val |= parse_bitxor()
        return val

    def parse_bitxor() -> int:
        """Evaluate bitwise XOR `^` expressions."""
        val = parse_bitand()
        while match_op("^"):
            val ^= parse_bitand()
        return val

    def parse_bitand() -> int:
        """Evaluate bitwise AND `&` expressions."""
        val = parse_eq()
        while match_op("&"):
            val &= parse_eq()
        return val

    def parse_eq() -> int:
        """Evaluate equality `==` and `!=` expressions."""
        val = parse_rel()
        while True:
            if match_op("=="):
                val = 1 if val == parse_rel() else 0
            elif match_op("!="):
                val = 1 if val != parse_rel() else 0
            else:
                return val

    def parse_rel() -> int:
        """Evaluate relational comparison expressions."""
        val = parse_shift()
        while True:
            if match_op("<"):
                val = 1 if val < parse_shift() else 0
            elif match_op("<="):
                val = 1 if val <= parse_shift() else 0
            elif match_op(">"):
                val = 1 if val > parse_shift() else 0
            elif match_op(">="):
                val = 1 if val >= parse_shift() else 0
            else:
                return val

    def parse_shift() -> int:
        """Evaluate bit-shift `<<` and `>>` expressions."""
        val = parse_add()
        while True:
            if match_op("<<"):
                val <<= max(0, min(63, parse_add()))
            elif match_op(">>"):
                val >>= max(0, min(63, parse_add()))
            else:
                return val

    def parse_add() -> int:
        """Evaluate additive `+` and `-` expressions."""
        val = parse_mul()
        while True:
            if match_op("+"):
                val += parse_mul()
            elif match_op("-"):
                val -= parse_mul()
            else:
                return val

    def parse_mul() -> int:
        """Evaluate multiplicative `*`, `/`, and `%` expressions."""
        val = parse_unary()
        while True:
            if match_op("*"):
                val *= parse_unary()
            elif match_op("/"):
                rhs = parse_unary()
                val = (val // rhs) if rhs else 0
            elif match_op("%"):
                rhs = parse_unary()
                val = (val % rhs) if rhs else 0
            else:
                return val

    def parse_unary() -> int:
        """Evaluate unary `!`, `~`, `+`, and `-` expressions."""
        if match_op("!"):
            return 0 if parse_unary() else 1
        if match_op("~"):
            return ~parse_unary()
        if match_op("-"):
            return -parse_unary()
        if match_op("+"):
            return parse_unary()
        return parse_primary()

    def parse_primary() -> int:
        """Evaluate parenthesized groups, literals, and `defined(...)` predicates."""
        tok = peek()
        if tok is None:
            return 0
        kind, val = advance()
        if kind == "op" and val == "(":
            inner = parse_ternary()
            match_op(")")
            return inner
        if kind in {"dec", "hex", "char"}:
            return _parse_pp_int(kind, val)
        if kind == "ident":
            if val == "defined":
                if match_op("("):
                    ntok = peek()
                    ident = advance()[1] if (ntok and ntok[0] == "ident") else ""
                    match_op(")")
                else:
                    ntok = peek()
                    ident = advance()[1] if (ntok and ntok[0] == "ident") else ""
                return 1 if ident in defined else 0
            # Skip arguments of unknown function-like macros so expression parsing stays aligned.
            if match_op("("):
                depth = 1
                while depth > 0 and peek() is not None:
                    _, pval = advance()
                    if pval == "(":
                        depth += 1
                    elif pval == ")":
                        depth -= 1
                return 0
            return defined.get(val, 0)
        return 0

    return bool(parse_ternary())


def _strip_inactive_preproc_blocks(text: str) -> str:
    """Drop inactive #if 0 / #ifdef blocks in O(N) when cc -E cannot preprocess the file."""
    out: list[str] = []
    defined: dict[str, int] = {}
    # Track nested conditional preprocessor blocks with (parent_active, branch_active, branch_taken)
    # so `#ifdef TEST`, `#if defined(TEST)`, and `#if 0` stubs are ignored faithfully.
    stack: list[tuple[bool, bool, bool]] = []
    define_re = re.compile(r"^\s*#\s*define\s+([A-Za-z_]\w*)(?:\s+(.*))?$")
    undef_re = re.compile(r"^\s*#\s*undef\s+([A-Za-z_]\w*)")
    if_re = re.compile(r"^\s*#\s*(ifdef|ifndef|if|elif|else|endif)\b(.*)$")

    for line in _strip_c_comments_only(text).splitlines():
        active = stack[-1][1] if stack else True
        m = if_re.match(line)
        if m:
            dir_kw, rest = m.group(1), m.group(2).strip()
            if dir_kw == "ifdef":
                tok = (rest.split() or [""])[0]
                cond = tok in defined
                stack.append((active, active and cond, cond))
            elif dir_kw == "ifndef":
                tok = (rest.split() or [""])[0]
                cond = tok not in defined
                stack.append((active, active and cond, cond))
            elif dir_kw == "if":
                cond = _eval_preproc_expr(rest, defined)
                stack.append((active, active and cond, cond))
            elif dir_kw == "elif" and stack:
                parent_active, _, taken = stack.pop()
                cond = (not taken) and _eval_preproc_expr(rest, defined)
                stack.append((parent_active, parent_active and cond, taken or cond))
            elif dir_kw == "else" and stack:
                parent_active, _, taken = stack.pop()
                stack.append((parent_active, parent_active and (not taken), True))
            elif dir_kw == "endif" and stack:
                stack.pop()
            continue
        if not active:
            continue
        dm = define_re.match(line)
        if dm:
            macro_val = (dm.group(2) or "").strip()
            try:
                defined[dm.group(1)] = (
                    int(macro_val.rstrip("uUlL"), 0) if macro_val else 1
                )
            except ValueError:
                defined[dm.group(1)] = 1
        else:
            um = undef_re.match(line)
            if um:
                defined.pop(um.group(1), None)
        out.append(line)
    return "\n".join(out)


def has_main_definition(
    file_path: Path, include_dirs: Sequence[Path] | None = None
) -> bool:
    """Return True if C source file defines an active main() entrypoint."""
    if not file_path.exists() or file_path.suffix != ".c":
        return False
    raw_txt = file_path.read_text(encoding="utf-8", errors="ignore")
    cleaned = strip_c_comments_and_strings(raw_txt)
    if (
        not re.search(r"\bmain\s*\(", cleaned)
        and "##" not in cleaned
        and "#define" not in cleaned
    ):
        return False
    inc_flags: list[str] = ["-I", str(file_path.parent)]
    for d in include_dirs or ():
        inc_flags.extend(["-I", str(d)])
    # Run the C preprocessor first so `#ifdef TEST` or `#if 0` mains are excluded accurately.
    try:
        res = subprocess.run(
            [
                "cc",
                "-E",
                "-D__NO_CTYPE",
                *inc_flags,
                "-x",
                "c",
                str(file_path),
            ],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=2,
        )
        if res.returncode == 0:
            expanded = strip_c_comments_and_strings(
                extract_user_preprocessed_code(res.stdout)
            )
            return bool(re.search(r"\bmain\s*\(", expanded))
    except (OSError, subprocess.SubprocessError):
        pass
    stripped_blocks = strip_c_comments_and_strings(
        _strip_inactive_preproc_blocks(raw_txt)
    )
    return bool(re.search(r"\bmain\s*\(", stripped_blocks))


def _normalize_symbol(raw_token: str) -> tuple[str, bool]:
    """
    Normalize an `nm` symbol token and determine if it is an explicit compiler/ABI intrinsic.
    Returns `(normalized_name, is_intrinsic)`.
    """
    raw_sym = raw_token.split("@", 1)[0]
    if (
        raw_sym in INTRINSIC_SYMBOLS
        or raw_sym.startswith("_GLOBAL_")
        or raw_sym.startswith("_ITM_")
        or raw_sym.startswith("dyld_")
    ):
        return raw_sym, True
    if raw_sym in GLIBC_ALIAS_MAP:
        return GLIBC_ALIAS_MAP[raw_sym], False
    # Resolve Darwin Mach-O extra leading underscore (`___stdinp` -> `__stdinp`, `___error` -> `__error`)
    # against explicit intrinsic/alias maps without stripping `__` from arbitrary internal symbols.
    macho_stripped = raw_sym[1:] if raw_sym.startswith("_") else raw_sym
    if macho_stripped in INTRINSIC_SYMBOLS:
        return macho_stripped, True
    if macho_stripped in GLIBC_ALIAS_MAP:
        return GLIBC_ALIAS_MAP[macho_stripped], False
    sym_name = (
        macho_stripped
        if (raw_sym.startswith("_") and not raw_sym.startswith("__"))
        else raw_sym
    )
    if sym_name in INTRINSIC_SYMBOLS:
        return sym_name, True
    if sym_name in GLIBC_ALIAS_MAP:
        return GLIBC_ALIAS_MAP[sym_name], False
    return sym_name, False


def _parse_nm_symbols(
    obj_files: list[Path],
) -> tuple[set[str], set[str], set[str], str]:
    """Run `nm` on compiled `.o` files returning `(defined, undefined, exported_text, raw_nm)`."""
    defined: set[str] = set()
    undefined: set[str] = set()
    exported_text: set[str] = set()
    raw_lines: list[str] = []

    if shutil.which("nm") is None:
        return defined, undefined, exported_text, "nm not available"

    for obj in obj_files:
        proc = subprocess.run(
            ["nm", str(obj)], capture_output=True, text=True, errors="replace"
        )
        raw_lines.append(f"$> nm -u {obj.name}")
        for line in proc.stdout.splitlines():
            parts = line.strip().split()
            if not parts:
                continue
            sym_type = parts[-2] if len(parts) >= 2 else ""
            sym_name, is_intrinsic = _normalize_symbol(parts[-1])
            if is_intrinsic:
                continue
            if sym_type == "U":
                raw_lines.append(f"                 U {sym_name}")
                undefined.add(sym_name)
            elif sym_type in {"T", "t", "D", "d", "B", "b", "R", "r"}:
                defined.add(sym_name)
                if sym_type == "T":
                    exported_text.add(sym_name)
    return defined, undefined, exported_text, "\n".join(raw_lines)


def extract_defined_and_undefined_symbols(
    obj_files: list[Path],
) -> tuple[set[str], set[str], str]:
    """Run `nm` on compiled `.o` files to extract defined symbols (T/t/D/B) and undefined external symbols (U)."""
    defined, undefined, _, raw_nm = _parse_nm_symbols(obj_files)
    return defined, undefined, raw_nm


_ASM_KEYWORD_RE = re.compile(r"\b(__asm__|__asm|asm)\b")
_FORBIDDEN_ATTR_RE = re.compile(
    r"__attribute__\s*\(\s*\([^)]*(?:\b(?:constructor|destructor|ifunc|alias)\b"
    r"|section\s*\(\s*\"[^\"]*(?:init_array|fini_array|ctors|dtors|mod_init_func|mod_term_func|interpose))[^)]*\)\s*\)"
    r"|#\s*pragma\s+(?:startup|exit|init|fini)\b",
    re.DOTALL,
)
_PREPROC_MARKER_RE = re.compile(r'^#\s+\d+\s+"([^"]+)"(.*)$')
_RAW_SYSCALL_INSN_RE = re.compile(
    r"^\s*(?:0x)?[0-9a-fA-F]+:?(?:\t[^\t]+\t|\s+(?:[0-9a-fA-F]{2,8}\s+)+|\t)\s*"
    r"(?:(?:syscall|sysenter|svc)\b|int\s+\$?0x80\b)",
    re.MULTILINE,
)
_FORBIDDEN_INIT_SECTIONS_RE = re.compile(
    r"(?:\.(?:init_array|fini_array|ctors|dtors)(?:\.\d+)?|__mod_init_func|__mod_term_func|__interpose)\b"
)


def _has_raw_syscall_insn(targets: Sequence[Path]) -> bool:
    """Scan compiled objects or binaries for direct syscall instructions across Linux/macOS."""
    if not targets:
        return False
    cmd: list[str] | None = None
    if shutil.which("objdump") is not None:
        cmd = ["objdump", "-d", *[str(t) for t in targets]]
    elif sys.platform.startswith("darwin") and shutil.which("otool") is not None:
        cmd = ["otool", "-tv", *[str(t) for t in targets]]
    if cmd is None:
        return False
    try:
        od_proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=5.0,
        )
        return od_proc.returncode == 0 and bool(
            _RAW_SYSCALL_INSN_RE.search(od_proc.stdout)
        )
    except (OSError, subprocess.SubprocessError):
        return False


def _has_forbidden_init_sections(obj_files: Sequence[Path]) -> bool:
    """Detect user-defined constructor/destructor ELF or Mach-O sections in student objects."""
    if not obj_files:
        return False
    cmd: list[str] | None = None
    if shutil.which("objdump") is not None:
        cmd = ["objdump", "-h", *[str(o) for o in obj_files]]
    elif sys.platform.startswith("darwin") and shutil.which("otool") is not None:
        cmd = ["otool", "-l", *[str(o) for o in obj_files]]
    if cmd is None:
        return False
    try:
        sec_proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=5.0,
        )
        return sec_proc.returncode == 0 and bool(
            _FORBIDDEN_INIT_SECTIONS_RE.search(sec_proc.stdout)
        )
    except (OSError, subprocess.SubprocessError):
        return False


def extract_user_preprocessed_code(pp_stdout: str) -> str:
    """Filter `cc -E` line-marker output to exclude system and built-in headers."""
    kept: list[str] = []
    keep = True
    for line in pp_stdout.splitlines():
        m = _PREPROC_MARKER_RE.match(line)
        if m:
            fname = m.group(1)
            flags = m.group(2).split()
            keep = (
                fname not in {"<built-in>", "<command-line>"}
                and "3" not in flags
                and not fname.startswith("/usr/")
            )
            continue
        if keep:
            kept.append(line)
    return "\n".join(kept)


def verify_symbol_whitelist(
    user_c_files: list[Path],
    allowed_functions: list[str] | None,
    *,
    work_dir: Path,
    include_dirs: list[Path] | None = None,
    strict_dual_compiler: bool = False,
) -> tuple[CompileResult, SymbolCheckResult]:
    """Compile C sources and verify undefined symbols against allowed list."""
    inc_flags: list[str] = []
    for d in include_dirs or [work_dir]:
        inc_flags.extend(["-I", str(d)])

    from .grader import _run_isolated

    for cfile in user_c_files:
        if cfile.is_symlink():
            return (
                CompileResult(True, "", 0, "", ""),
                SymbolCheckResult(
                    False,
                    reason="Cheating (-42): Symbolic links are forbidden",
                ),
            )
        if cfile.suffix in {".c", ".h"} and cfile.exists():
            try:
                fsize = cfile.stat().st_size
            except OSError:
                fsize = 0
            if fsize > MAX_SOURCE_FILE_BYTES:
                return (
                    CompileResult(False, "", 1, "", "Source file exceeds 1 MB limit"),
                    SymbolCheckResult(False, reason="Does not compile"),
                )
            raw_code = cfile.read_text(encoding="utf-8", errors="replace")
            clean_code = strip_c_comments_and_strings(raw_code)
            if _FORBIDDEN_ATTR_RE.search(clean_code):
                return (
                    CompileResult(True, "", 0, "", ""),
                    SymbolCheckResult(
                        False,
                        reason="Cheating (-42): Constructor/destructor attributes or custom init sections are strictly forbidden",
                    ),
                )
            if _ASM_KEYWORD_RE.search(clean_code):
                return (
                    CompileResult(True, "", 0, "", ""),
                    SymbolCheckResult(
                        False,
                        reason="Cheating (-42): Inline assembly is strictly forbidden",
                    ),
                )
            if "##" in clean_code or "#define" in clean_code:
                try:
                    pp = _run_isolated(
                        ["cc", "-E", "-D__NO_CTYPE", "-x", "c", *inc_flags, str(cfile)],
                        cwd=work_dir,
                        timeout=5.0,
                    )
                    if pp.returncode == 0:
                        pp_clean = strip_c_comments_and_strings(
                            extract_user_preprocessed_code(pp.stdout)
                        )
                        if _FORBIDDEN_ATTR_RE.search(pp_clean):
                            return (
                                CompileResult(True, "", 0, "", ""),
                                SymbolCheckResult(
                                    False,
                                    reason="Cheating (-42): Constructor/destructor attributes or custom init sections are strictly forbidden",
                                ),
                            )
                        if _ASM_KEYWORD_RE.search(pp_clean):
                            return (
                                CompileResult(True, "", 0, "", ""),
                                SymbolCheckResult(
                                    False,
                                    reason="Cheating (-42): Inline assembly is strictly forbidden",
                                ),
                            )
                except (OSError, subprocess.SubprocessError):
                    pass

    obj_files: list[Path] = []
    cmds_run: list[str] = []
    dual_warnings: list[str] = []

    for idx, cfile in enumerate(user_c_files):
        if cfile.suffix != ".c":
            continue
        obj = work_dir / f"dt_obj_{idx}_{cfile.stem}.o"
        cmd = [
            "cc",
            *FLAGS_COMPILE_SAFE,
            "-fno-builtin",
            "-fno-stack-protector",
            *inc_flags,
            "-c",
            str(cfile),
            "-o",
            str(obj),
        ]

        cmds_run.append(
            " ".join(["cc", *FLAGS_DEFAULT, "-c", cfile.name, "-o", obj.name])
        )
        proc = _run_isolated(cmd, cwd=work_dir, timeout=5.0)
        if proc.returncode != 0:
            return (
                CompileResult(
                    False,
                    "\n".join(cmds_run),
                    proc.returncode,
                    proc.stdout,
                    proc.stderr,
                ),
                SymbolCheckResult(False, reason="Does not compile"),
            )
        obj_files.append(obj)

        if strict_dual_compiler:
            for alt_cc in ["gcc", "clang"]:
                if not shutil.which(alt_cc):
                    dual_warnings.append(
                        f"[Dual-Compiler Gate]: {alt_cc} not found in PATH — skipped"
                    )
                else:
                    cc_flags = [
                        f
                        for f in FLAGS_COMPILE_SAFE
                        if not (
                            alt_cc == "clang"
                            and f == "-Wno-builtin-declaration-mismatch"
                        )
                        and not (alt_cc == "gcc" and f == "-Wno-unknown-warning-option")
                    ]
                    alt_proc = subprocess.run(
                        [alt_cc, *cc_flags, *inc_flags, "-fsyntax-only", str(cfile)],
                        cwd=work_dir,
                        capture_output=True,
                        text=True,
                        errors="replace",
                    )
                    if alt_proc.returncode != 0:
                        return (
                            CompileResult(
                                False,
                                f"{alt_cc} {' '.join(FLAGS_DEFAULT)} -c {cfile.name}",
                                alt_proc.returncode,
                                alt_proc.stdout,
                                f"[Dual-Compiler Gate: {alt_cc} rejected code under -Werror]\n{alt_proc.stderr}",
                            ),
                            SymbolCheckResult(
                                False, reason=f"Does not compile under {alt_cc} -Werror"
                            ),
                        )

    compile_res = CompileResult(True, "\n".join(cmds_run), 0, "", "", dual_warnings)

    if _has_forbidden_init_sections(obj_files):
        return (
            compile_res,
            SymbolCheckResult(
                ok=False,
                reason="Cheating (-42): Constructor/destructor attributes or custom init sections are strictly forbidden",
            ),
        )

    return compile_res, _evaluate_symbol_tables(obj_files, allowed_functions)


def _evaluate_symbol_tables(
    targets: Sequence[Path],
    allowed_functions: list[str] | None,
) -> SymbolCheckResult:
    """Validate undefined external symbols from compiled objects or linked binaries."""
    if _has_raw_syscall_insn(targets):
        return SymbolCheckResult(
            ok=False,
            reason="Cheating (-42): Inline assembly / direct syscall instruction is strictly forbidden",
        )

    # Fail closed if nm is unavailable (GRD-006).
    if shutil.which("nm") is None:
        return SymbolCheckResult(
            ok=False,
            reason="Configuration Error: nm binary not available for symbol verification",
        )

    defined, undefined, exported_text, raw_nm = _parse_nm_symbols(list(targets))
    external_calls = sorted(undefined - defined - INTRINSIC_SYMBOLS)

    # Reject dynamic linker resolution and GNU ld --wrap bypasses regardless of whitelist.
    cheat_symbols = {"dlopen", "dlsym", "dlvsym", "dlmopen"}
    cheating_hits = [
        sym
        for sym in external_calls
        if sym in cheat_symbols
        or sym.startswith("__real_")
        or sym.startswith("___real_")
    ]
    if cheating_hits:
        return SymbolCheckResult(
            ok=False,
            undefined_symbols=external_calls,
            forbidden_called=cheating_hits,
            defined_symbols=sorted(exported_text),
            raw_nm_output=raw_nm,
            reason=f"Cheating (-42): Forbidden function(s) called: {', '.join(cheating_hits)} (Dynamic linking bypass detected)",
        )

    if allowed_functions is None or any(
        str(fn).lower() in {"anything", "all", "*"} for fn in allowed_functions
    ):
        return SymbolCheckResult(
            True,
            defined_symbols=sorted(exported_text),
            raw_nm_output=raw_nm,
            reason="Unrestricted",
        )

    whitelist = {
        str(fn).strip().lstrip("_")
        for fn in allowed_functions
        if fn and str(fn).lower() != "none"
    }
    # Compilers fold constant printf("%c", c) / printf("...\n") calls into
    # putchar / puts when student Makefiles omit -fno-builtin.
    if "printf" in whitelist:
        whitelist.update({"putchar", "puts"})
    if "socket" in whitelist or "bind" in whitelist:
        whitelist.update({"htonl", "htons", "ntohl", "ntohs"})
    if "strerror" in whitelist or "perror" in whitelist or "errno" in whitelist:
        whitelist.add("errno")

    forbidden_hits = [sym for sym in external_calls if sym not in whitelist]
    if forbidden_hits:
        return SymbolCheckResult(
            ok=False,
            undefined_symbols=external_calls,
            forbidden_called=forbidden_hits,
            defined_symbols=sorted(exported_text),
            raw_nm_output=raw_nm,
            reason=f"Cheating (-42): Forbidden function(s) called: {', '.join(forbidden_hits)} (Allowed: {', '.join(sorted(whitelist)) or 'None'})",
        )

    return SymbolCheckResult(
        ok=True,
        undefined_symbols=external_calls,
        forbidden_called=[],
        defined_symbols=sorted(exported_text),
        raw_nm_output=raw_nm,
        reason="OK",
    )


def verify_binary_symbols(
    binary_path: Path,
    allowed_functions: list[str] | None,
) -> SymbolCheckResult:
    """Verify undefined symbols and disassembly of a Makefile-built binary or archive."""
    if not binary_path.exists():
        return SymbolCheckResult(
            ok=False,
            reason=f"Configuration Error: target binary '{binary_path.name}' missing",
        )
    return _evaluate_symbol_tables([binary_path], allowed_functions)

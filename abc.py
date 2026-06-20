#!/usr/bin/env python3
"""
java_logger_migrator.py
========================
Scans a Java project (recursively) and replaces console print statements
(System.out.println, System.out.print, System.err.println, e.printStackTrace())
with proper SLF4J logger calls.

For each .java file that is modified, the script:
  1. Detects the top-level class/interface/enum name
  2. Adds the SLF4J imports if not already present
  3. Adds a private static final Logger field if not already present
  4. Replaces System.out.* / System.err.* / printStackTrace() calls with
     the appropriate logger.info / logger.error / logger.debug calls
  5. Preserves the original code as a .bak file (unless --no-backup is passed)

USAGE
-----
  # Dry run — show what would change, write nothing
  python java_logger_migrator.py /path/to/project --dry-run

  # Apply changes (creates .bak backups by default)
  python java_logger_migrator.py /path/to/project

  # Apply changes without creating backups
  python java_logger_migrator.py /path/to/project --no-backup

  # Use a different logging facade (default: slf4j)
  python java_logger_migrator.py /path/to/project --logger-type log4j2

  # Exclude folders (e.g. generated code, test resources)
  python java_logger_migrator.py /path/to/project --exclude build,target,generated

  # Verbose per-file change report
  python java_logger_migrator.py /path/to/project --verbose
"""

import argparse
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional


# ─────────────────────────────────────────────────────────────────────────────
# LOGGER FACADE DEFINITIONS
# ─────────────────────────────────────────────────────────────────────────────

LOGGER_PROFILES = {
    "slf4j": {
        "placeholder_style": "slf4j",
        "imports": [
            "org.slf4j.Logger",
            "org.slf4j.LoggerFactory",
        ],
        "field_template": "private static final Logger logger = LoggerFactory.getLogger({class_name}.class);",
        "info":  "logger.info({args});",
        "warn":  "logger.warn({args});",
        "error": "logger.error({args});",
        "debug": "logger.debug({args});",
    },
    "log4j2": {
        "placeholder_style": "slf4j",
        "imports": [
            "org.apache.logging.log4j.LogManager",
            "org.apache.logging.log4j.Logger",
        ],
        "field_template": "private static final Logger logger = LogManager.getLogger({class_name}.class);",
        "info":  "logger.info({args});",
        "warn":  "logger.warn({args});",
        "error": "logger.error({args});",
        "debug": "logger.debug({args});",
    },
    "jul": {  # java.util.logging
        "placeholder_style": "jul",
        "imports": [
            "java.util.logging.Logger",
            "java.util.logging.Level",
        ],
        "field_template": "private static final Logger logger = Logger.getLogger({class_name}.class.getName());",
        # NOTE: java.util.logging only applies {0},{1}... MessageFormat
        # substitution when log(Level, String, Object[]) is called with an
        # actual array — the single-Object overload does NOT format.
        # The {args} placeholder below is filled with EITHER a single
        # quoted message (no array needed) OR "msg", new Object[]{a, b}
        # depending on how many variables are present — see
        # build_jul_call_args() for the logic that decides which.
        "info":  "logger.log(Level.INFO, {args});",
        "warn":  "logger.log(Level.WARNING, {args});",
        "error": "logger.log(Level.SEVERE, {args});",
        "debug": "logger.log(Level.FINE, {args});",
    },
}

DEFAULT_EXCLUDED_DIRS = {".git", "build", "target", "out", "node_modules", ".idea", ".gradle"}


# ─────────────────────────────────────────────────────────────────────────────
# DATA STRUCTURES
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class FileChangeReport:
    path: str
    class_name: Optional[str] = None
    replacements: int = 0
    added_import: bool = False
    added_logger_field: bool = False
    skipped_reason: Optional[str] = None
    replaced_lines: list = field(default_factory=list)  # (line_no, before, after)


@dataclass
class MigrationSummary:
    files_scanned: int = 0
    files_modified: int = 0
    files_skipped: int = 0
    total_replacements: int = 0
    reports: list = field(default_factory=list)


# ─────────────────────────────────────────────────────────────────────────────
# REGEX PATTERNS
# ─────────────────────────────────────────────────────────────────────────────

# Matches: System.out.println(...) / System.out.print(...)
# Captures the full argument expression (handles nested parens reasonably
# via a non-greedy match up to the matching closing paren on the same
# logical statement — see balance_parens() for full correctness).
PATTERN_SYSTEM_OUT = re.compile(
    r'System\s*\.\s*out\s*\.\s*(println|print)\s*\('
)

PATTERN_SYSTEM_ERR = re.compile(
    r'System\s*\.\s*err\s*\.\s*(println|print)\s*\('
)

# Matches: someException.printStackTrace()  or  someException.printStackTrace(stream)
PATTERN_PRINT_STACK_TRACE = re.compile(
    r'(\b[\w.]+)\s*\.\s*printStackTrace\s*\(\s*\)'
)

# Matches existing package declaration
PATTERN_PACKAGE = re.compile(r'^\s*package\s+[\w.]+\s*;', re.MULTILINE)

# Matches existing import statements (to find insertion point + dedupe)
PATTERN_IMPORT = re.compile(r'^\s*import\s+([\w.]+)\s*;', re.MULTILINE)

# Matches top-level class / interface / enum / record declaration
PATTERN_CLASS_DECL = re.compile(
    r'(?:public\s+|final\s+|abstract\s+)*\s*'
    r'(class|interface|enum|record)\s+'
    r'([A-Za-z_][A-Za-z0-9_]*)'
)

# Matches an existing logger field declaration (any common naming pattern)
PATTERN_EXISTING_LOGGER = re.compile(
    r'\b(?:private|protected|public)?\s*(?:static\s+)?(?:final\s+)?'
    r'(?:Logger|org\.slf4j\.Logger|org\.apache\.logging\.log4j\.Logger)\s+'
    r'(\w+)\s*=',
)

# Matches single-line and block comments — used to avoid touching commented-out code
PATTERN_LINE_COMMENT = re.compile(r'//.*$', re.MULTILINE)
PATTERN_BLOCK_COMMENT = re.compile(r'/\*.*?\*/', re.DOTALL)

# Matches string literals — used to avoid false matches inside strings like
# "System.out.println example" shown in documentation strings.
PATTERN_STRING_LITERAL = re.compile(r'"(?:[^"\\]|\\.)*"')


# ─────────────────────────────────────────────────────────────────────────────
# CORE HELPERS
# ─────────────────────────────────────────────────────────────────────────────

def strip_comments_and_strings_mask(code: str) -> str:
    """
    Produce a 'masked' version of the source where comment and string
    literal content is replaced with spaces of the same length (preserving
    line/column positions). This mask is used ONLY to detect whether a
    regex match falls inside a comment/string — never used as output.
    """
    mask = list(code)

    for m in PATTERN_BLOCK_COMMENT.finditer(code):
        for i in range(m.start(), m.end()):
            if mask[i] != "\n":
                mask[i] = " "

    for m in PATTERN_LINE_COMMENT.finditer(code):
        for i in range(m.start(), m.end()):
            if mask[i] != "\n":
                mask[i] = " "

    for m in PATTERN_STRING_LITERAL.finditer(code):
        for i in range(m.start(), m.end()):
            if mask[i] != "\n":
                mask[i] = " "

    return "".join(mask)


def find_matching_paren(code: str, open_paren_index: int) -> int:
    """
    Given the index of an opening '(' character, return the index of its
    matching closing ')' — correctly handling nested parens, strings, and
    char literals within the argument expression.
    """
    depth = 0
    i = open_paren_index
    in_string = False
    in_char = False
    escape = False

    while i < len(code):
        c = code[i]

        if escape:
            escape = False
        elif c == "\\":
            escape = True
        elif in_string:
            if c == '"':
                in_string = False
        elif in_char:
            if c == "'":
                in_char = False
        elif c == '"':
            in_string = True
        elif c == "'":
            in_char = True
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return i

        i += 1

    return -1  # unbalanced — should not happen in valid Java


def extract_call_statement(code: str, match_start: int, open_paren_index: int) -> tuple[str, int, int]:
    """
    Given the start index of a method call (e.g. start of 'System') and the
    index of its opening paren, return:
      (full_statement_text, statement_start, statement_end_exclusive)
    where the statement spans from match_start through the closing ';'
    that terminates this call (handling the common case of a single
    expression statement ending in ';').
    """
    close_paren = find_matching_paren(code, open_paren_index)
    if close_paren == -1:
        return code[match_start:open_paren_index + 1], match_start, open_paren_index + 1

    # Find the terminating semicolon after the closing paren (skip whitespace)
    j = close_paren + 1
    while j < len(code) and code[j] in " \t":
        j += 1
    if j < len(code) and code[j] == ";":
        end = j + 1
    else:
        end = close_paren + 1  # fallback — no semicolon found immediately

    return code[match_start:end], match_start, end


def classify_replacement_level(call_text: str, is_stderr: bool, is_stack_trace: bool) -> str:
    """
    Decide which logger level (info/warn/error/debug) a given print
    statement should be migrated to, based on simple heuristics:
      - printStackTrace()        -> error
      - System.err.*             -> error
      - System.out.* containing words like 'warn', 'warning'  -> warn
      - System.out.* containing words like 'debug'            -> debug
      - everything else on System.out                          -> info
    """
    if is_stack_trace:
        return "error"
    if is_stderr:
        return "error"

    lowered = call_text.lower()
    if "warn" in lowered:
        return "warn"
    if "debug" in lowered:
        return "debug"
    return "info"


def convert_println_args_to_logger_args(inner_args: str, placeholder_style: str = "slf4j") -> str:
    """
    Convert the argument list of a System.out.println(...) / print(...) call
    into a valid logger.X(...) argument list.

    Handles the common cases:
      println()                          -> info("")
      println("text")                    -> info("text")
      println(variable)                  -> info("{}", variable)
      println("text " + variable)        -> info("text {}", variable)   [best-effort]
      println("a=" + a + " b=" + b)      -> info("a={} b={}", a, b)     [best-effort]

    For complex concatenation expressions that can't be safely parsed,
    falls back to wrapping the original expression as a single placeholder:
      info("{}", (a + b + c))

    Args:
        inner_args:        Raw text between the println(...)'s parentheses.
        placeholder_style: "slf4j" uses {} for every placeholder (works for
                            both SLF4J and Log4j2, which share this syntax).
                            "jul" uses indexed {0}, {1}, ... MessageFormat
                            placeholders, required for java.util.logging,
                            which does NOT support bare {} substitution.
    """
    inner_args = inner_args.strip()

    if inner_args == "":
        return '""'

    def placeholder(index: int) -> str:
        return "{}" if placeholder_style == "slf4j" else f"{{{index}}}"

    # Try to detect a simple string-concatenation chain: "literal" + expr + "literal" + expr ...
    parts = split_top_level_plus(inner_args)

    if len(parts) == 1:
        single = parts[0].strip()
        if is_string_literal(single):
            return single
        else:
            # Single non-literal expression -> use a placeholder
            return f'"{placeholder(0)}", {single}'

    # Multiple parts: build a format string + ordered variable list
    format_pieces = []
    variables = []

    for part in parts:
        part = part.strip()
        if is_string_literal(part):
            # Strip quotes, embed literally into the format string
            format_pieces.append(part[1:-1])
        else:
            format_pieces.append(placeholder(len(variables)))
            variables.append(part)

    format_string = '"' + "".join(format_pieces) + '"'
    if variables:
        return format_string + ", " + ", ".join(variables)
    return format_string


def split_top_level_plus(expr: str) -> list[str]:
    """
    Split a Java expression on '+' operators that are NOT inside parens,
    brackets, or string/char literals. Used to break apart string
    concatenation chains like "a=" + a + " b=" + b.
    """
    parts = []
    depth = 0
    in_string = False
    in_char = False
    escape = False
    current = []

    i = 0
    while i < len(expr):
        c = expr[i]

        if escape:
            current.append(c)
            escape = False
            i += 1
            continue

        if c == "\\":
            current.append(c)
            escape = True
            i += 1
            continue

        if in_string:
            current.append(c)
            if c == '"':
                in_string = False
            i += 1
            continue

        if in_char:
            current.append(c)
            if c == "'":
                in_char = False
            i += 1
            continue

        if c == '"':
            in_string = True
            current.append(c)
        elif c == "'":
            in_char = True
            current.append(c)
        elif c in "([{":
            depth += 1
            current.append(c)
        elif c in ")]}":
            depth -= 1
            current.append(c)
        elif c == "+" and depth == 0:
            parts.append("".join(current))
            current = []
        else:
            current.append(c)

        i += 1

    parts.append("".join(current))
    return [p for p in parts if p.strip() != ""]


def is_string_literal(expr: str) -> bool:
    expr = expr.strip()
    return len(expr) >= 2 and expr.startswith('"') and expr.endswith('"')


def build_jul_call_args(format_and_vars: str) -> str:
    """
    Given a string like '"fmt {0} {1}", var1, var2', convert it into the
    form java.util.logging actually needs to perform substitution:

      0 variables:  "fmt"                              (no change needed)
      1 variable:   "fmt {0}", var1                     (single-Object
                     overload DOES format correctly with exactly one arg)
      2+ variables: "fmt {0} {1}", new Object[]{var1, var2}
                     (MUST use the Object[] overload — log(Level, String,
                     Object) with a single argument that happens to be a
                     comma list does NOT compile, and log(Level, String,
                     Object...) varargs resolution still requires this
                     form to be unambiguous and correct across JDK versions)
    """
    # Split on top-level commas (not inside parens/strings) to separate the
    # leading format string from the trailing variable list.
    pieces = split_top_level_commas(format_and_vars)
    if len(pieces) <= 2:
        return format_and_vars  # 0 or 1 variable — no array needed

    fmt = pieces[0]
    variables = pieces[1:]
    return f'{fmt}, new Object[]{{{", ".join(v.strip() for v in variables)}}}'


def split_top_level_commas(expr: str) -> list[str]:
    """
    Split a string on commas that are NOT inside parens, brackets, or
    string/char literals. Used to separate a logger format string from
    its trailing variable arguments.
    """
    parts = []
    depth = 0
    in_string = False
    in_char = False
    escape = False
    current = []

    for c in expr:
        if escape:
            current.append(c)
            escape = False
            continue
        if c == "\\":
            current.append(c)
            escape = True
            continue
        if in_string:
            current.append(c)
            if c == '"':
                in_string = False
            continue
        if in_char:
            current.append(c)
            if c == "'":
                in_char = False
            continue
        if c == '"':
            in_string = True
            current.append(c)
        elif c == "'":
            in_char = True
            current.append(c)
        elif c in "([{":
            depth += 1
            current.append(c)
        elif c in ")]}":
            depth -= 1
            current.append(c)
        elif c == "," and depth == 0:
            parts.append("".join(current))
            current = []
        else:
            current.append(c)

    parts.append("".join(current))
    return parts


def convert_print_stack_trace(exception_var: str, level: str, profile: dict) -> str:
    """
    Build a logger call that preserves the exception for proper stack
    trace logging:  logger.error("Exception occurred", e);
    """
    template = profile[level]
    if level == "error" and "Level." in template:
        # java.util.logging needs a slightly different call signature
        return f'logger.log(Level.SEVERE, "Exception occurred", {exception_var});'
    return template.format(args=f'"Exception occurred", {exception_var}')


# ─────────────────────────────────────────────────────────────────────────────
# CLASS / IMPORT DETECTION
# ─────────────────────────────────────────────────────────────────────────────

def detect_primary_class_name(code: str, filename: str) -> str:
    """
    Find the public top-level class/interface/enum/record name.
    Falls back to the filename (without .java) if no match is found,
    which matches Java's own convention.
    """
    mask = strip_comments_and_strings_mask(code)

    # Prefer the FIRST top-level type declaration that matches "public ..."
    for m in PATTERN_CLASS_DECL.finditer(mask):
        decl_start = m.start()
        # crude top-level check: ensure brace depth before this point is 0
        depth = mask[:decl_start].count("{") - mask[:decl_start].count("}")
        if depth == 0:
            return m.group(2)

    return Path(filename).stem


def has_logger_field(code: str) -> bool:
    return bool(PATTERN_EXISTING_LOGGER.search(strip_comments_and_strings_mask(code)))


def get_existing_imports(code: str) -> set[str]:
    return set(PATTERN_IMPORT.findall(code))


def insert_imports(code: str, needed_imports: list[str]) -> tuple[str, bool]:
    """
    Insert missing import statements right after the package declaration
    (or at the top of the file if no package declaration exists).
    Returns (new_code, did_insert_any).
    """
    existing = get_existing_imports(code)
    missing = [imp for imp in needed_imports if imp not in existing]

    if not missing:
        return code, False

    import_block = "\n".join(f"import {imp};" for imp in missing)

    pkg_match = PATTERN_PACKAGE.search(code)
    if pkg_match:
        insert_at = pkg_match.end()
        new_code = (
            code[:insert_at]
            + "\n\n"
            + import_block
            + code[insert_at:]
        )
    else:
        new_code = import_block + "\n\n" + code

    return new_code, True


def insert_logger_field(code: str, class_name: str, profile: dict) -> tuple[str, bool]:
    """
    Insert a logger field declaration as the first member inside the
    primary class body. Returns (new_code, did_insert).
    Skips insertion if a logger-like field already exists anywhere in the file.
    """
    if has_logger_field(code):
        return code, False

    mask = strip_comments_and_strings_mask(code)

    # Find the class declaration, then the FIRST '{' after it — that is
    # the opening brace of the class body where we will insert the field.
    decl_match = None
    for m in PATTERN_CLASS_DECL.finditer(mask):
        decl_start = m.start()
        depth = mask[:decl_start].count("{") - mask[:decl_start].count("}")
        if depth == 0:
            decl_match = m
            break

    if not decl_match:
        return code, False  # could not safely locate insertion point

    brace_index = mask.find("{", decl_match.end())
    if brace_index == -1:
        return code, False

    field_decl = profile["field_template"].format(class_name=class_name)
    insertion = f"\n\n    {field_decl}\n"

    new_code = code[: brace_index + 1] + insertion + code[brace_index + 1 :]
    return new_code, True


# ─────────────────────────────────────────────────────────────────────────────
# MAIN REPLACEMENT ENGINE
# ─────────────────────────────────────────────────────────────────────────────

def replace_print_statements(code: str, profile: dict, report: FileChangeReport) -> str:
    """
    Find and replace all System.out / System.err / printStackTrace calls
    in the given source code, skipping any matches that fall inside
    comments or string literals. Returns the modified code.
    """
    mask = strip_comments_and_strings_mask(code)

    # We process matches from LAST to FIRST in the string so that earlier
    # replacements don't shift the indices of matches we haven't handled yet.
    all_matches = []

    for m in PATTERN_SYSTEM_OUT.finditer(mask):
        all_matches.append(("system_out", m))
    for m in PATTERN_SYSTEM_ERR.finditer(mask):
        all_matches.append(("system_err", m))
    for m in PATTERN_PRINT_STACK_TRACE.finditer(mask):
        all_matches.append(("stack_trace", m))

    # Sort by position descending (process rightmost match first)
    all_matches.sort(key=lambda pair: pair[1].start(), reverse=True)

    for kind, m in all_matches:
        if kind in ("system_out", "system_err"):
            method_call_start = m.start()
            # PATTERN_SYSTEM_OUT / PATTERN_SYSTEM_ERR end their match exactly
            # at the opening "(" character, so m.end() - 1 IS that paren.
            open_paren_index = m.end() - 1
            full_stmt, stmt_start, stmt_end = extract_call_statement(
                code, method_call_start, open_paren_index
            )

            inner_args = code[open_paren_index + 1 : find_matching_paren(code, open_paren_index)]
            level = classify_replacement_level(full_stmt, is_stderr=(kind == "system_err"), is_stack_trace=False)
            placeholder_style = profile.get("placeholder_style", "slf4j")
            logger_args = convert_println_args_to_logger_args(inner_args, placeholder_style)
            if placeholder_style == "jul":
                logger_args = build_jul_call_args(logger_args)
            replacement = profile[level].format(args=logger_args)

        else:  # stack_trace
            method_call_start = m.start()
            exception_var = m.group(1)
            # The PATTERN_PRINT_STACK_TRACE regex already consumes both the
            # opening and closing parens (it matches "printStackTrace()"
            # in full, since the call always takes zero arguments here).
            # So m.end() is already PAST the closing paren — do not search
            # forward for "(" from there, or we will find an unrelated
            # paren later in the file. Instead, locate the statement's
            # terminating ';' directly after the match.
            stmt_start = method_call_start
            j = m.end()
            while j < len(code) and code[j] in " \t":
                j += 1
            if j < len(code) and code[j] == ";":
                stmt_end = j + 1
            else:
                stmt_end = m.end()
            full_stmt = code[stmt_start:stmt_end]
            level = "error"
            replacement = convert_print_stack_trace(exception_var, level, profile)

        # Preserve original leading indentation
        line_start = code.rfind("\n", 0, stmt_start) + 1
        indentation = code[line_start:stmt_start]
        indentation = indentation if indentation.strip() == "" else ""

        before_snippet = code[stmt_start:stmt_end].strip()
        code = code[:stmt_start] + replacement + code[stmt_end:]

        report.replacements += 1
        report.replaced_lines.append(
            (
                code[:stmt_start].count("\n") + 1,
                before_snippet,
                replacement,
            )
        )

    return code


# ─────────────────────────────────────────────────────────────────────────────
# FILE PROCESSING
# ─────────────────────────────────────────────────────────────────────────────

def process_file(
    filepath: Path,
    profile: dict,
    dry_run: bool,
    make_backup: bool,
) -> FileChangeReport:
    report = FileChangeReport(path=str(filepath))

    try:
        original_code = filepath.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        try:
            original_code = filepath.read_text(encoding="latin-1")
        except Exception as exc:
            report.skipped_reason = f"Could not read file: {exc}"
            return report

    mask = strip_comments_and_strings_mask(original_code)
    has_system_out = bool(PATTERN_SYSTEM_OUT.search(mask))
    has_system_err = bool(PATTERN_SYSTEM_ERR.search(mask))
    has_stack_trace = bool(PATTERN_PRINT_STACK_TRACE.search(mask))

    if not (has_system_out or has_system_err or has_stack_trace):
        report.skipped_reason = "No console print statements found"
        return report

    class_name = detect_primary_class_name(original_code, filepath.name)
    report.class_name = class_name

    code = replace_print_statements(original_code, profile, report)

    if report.replacements == 0:
        report.skipped_reason = "No replaceable statements matched"
        return report

    code, added_logger = insert_logger_field(code, class_name, profile)
    report.added_logger_field = added_logger

    code, added_import = insert_imports(code, profile["imports"])
    report.added_import = added_import

    if not dry_run:
        if make_backup:
            backup_path = filepath.with_suffix(filepath.suffix + ".bak")
            backup_path.write_text(original_code, encoding="utf-8")
        filepath.write_text(code, encoding="utf-8")

    return report


def should_skip_dir(dirname: str, excluded_dirs: set[str]) -> bool:
    return dirname in excluded_dirs


def find_java_files(root: Path, excluded_dirs: set[str]) -> list[Path]:
    java_files = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not should_skip_dir(d, excluded_dirs)]
        for fname in filenames:
            if fname.endswith(".java"):
                java_files.append(Path(dirpath) / fname)
    return sorted(java_files)


# ─────────────────────────────────────────────────────────────────────────────
# REPORTING
# ─────────────────────────────────────────────────────────────────────────────

def print_report(summary: MigrationSummary, verbose: bool, dry_run: bool) -> None:
    mode_label = "DRY RUN — no files were modified" if dry_run else "APPLIED"

    print(f"\n{'═' * 70}")
    print(f"  Java Logger Migration Report  [{mode_label}]")
    print(f"{'═' * 70}\n")

    for report in summary.reports:
        if report.skipped_reason:
            if verbose:
                print(f"  ⏭  {report.path}")
                print(f"      Skipped: {report.skipped_reason}\n")
            continue

        print(f"  ✅ {report.path}")
        print(f"      Class: {report.class_name}")
        print(f"      Replacements: {report.replacements}")
        print(f"      Logger field added: {'Yes' if report.added_logger_field else 'No (already existed)'}")
        print(f"      Imports added:      {'Yes' if report.added_import else 'No (already existed)'}")

        if verbose:
            for line_no, before, after in report.replaced_lines:
                before_trunc = (before[:60] + "…") if len(before) > 60 else before
                after_trunc = (after[:60] + "…") if len(after) > 60 else after
                print(f"        L{line_no:<5} {before_trunc}")
                print(f"               → {after_trunc}")
        print()

    print(f"{'─' * 70}")
    print(f"  Files scanned:    {summary.files_scanned}")
    print(f"  Files modified:   {summary.files_modified}")
    print(f"  Files skipped:    {summary.files_skipped}")
    print(f"  Total replacements: {summary.total_replacements}")
    print(f"{'═' * 70}\n")


# ─────────────────────────────────────────────────────────────────────────────
# MAIN
# ─────────────────────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Replace System.out/err prints and printStackTrace() in Java files with proper logger calls.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python java_logger_migrator.py ./src --dry-run
  python java_logger_migrator.py ./src --verbose
  python java_logger_migrator.py ./src --logger-type log4j2
  python java_logger_migrator.py ./src --exclude build,target,generated --no-backup
        """,
    )
    parser.add_argument("root", help="Root folder of the Java project to scan")
    parser.add_argument(
        "--logger-type",
        choices=list(LOGGER_PROFILES.keys()),
        default="slf4j",
        help="Logging facade to migrate to (default: slf4j)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would change without writing any files",
    )
    parser.add_argument(
        "--no-backup",
        action="store_true",
        help="Do not create .bak backup files before modifying",
    )
    parser.add_argument(
        "--exclude",
        default="",
        help="Comma-separated list of additional directory names to exclude",
    )
    parser.add_argument(
        "--verbose", "-v",
        action="store_true",
        help="Show line-by-line before/after for every replacement",
    )

    args = parser.parse_args()

    root = Path(args.root).resolve()
    if not root.is_dir():
        print(f"ERROR: '{root}' is not a valid directory.")
        sys.exit(1)

    excluded_dirs = set(DEFAULT_EXCLUDED_DIRS)
    if args.exclude:
        excluded_dirs.update(d.strip() for d in args.exclude.split(",") if d.strip())

    profile = LOGGER_PROFILES[args.logger_type]

    print(f"\nScanning: {root}")
    print(f"Logger type: {args.logger_type}")
    print(f"Mode: {'DRY RUN' if args.dry_run else 'APPLY CHANGES'}")
    print(f"Backups: {'disabled' if args.no_backup else 'enabled (.bak files)'}")
    print(f"Excluded dirs: {', '.join(sorted(excluded_dirs))}\n")

    java_files = find_java_files(root, excluded_dirs)
    print(f"Found {len(java_files)} .java file(s)\n")

    summary = MigrationSummary(files_scanned=len(java_files))

    for filepath in java_files:
        report = process_file(
            filepath,
            profile=profile,
            dry_run=args.dry_run,
            make_backup=not args.no_backup,
        )
        summary.reports.append(report)

        if report.skipped_reason:
            summary.files_skipped += 1
        else:
            summary.files_modified += 1
            summary.total_replacements += report.replacements

    print_report(summary, verbose=args.verbose, dry_run=args.dry_run)


if __name__ == "__main__":
    main()

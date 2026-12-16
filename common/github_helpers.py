"""Pure helpers for GitHub write guardrails, syntax checks, patch matching, and change receipts.

Extracted from `servers/github_personal.py` to keep the MCP tool surface readable
while preserving full backward compatibility via re-exports.
"""

from __future__ import annotations

import ast
import asyncio
import difflib
import json
import os
import re
import shutil
import tomllib
from typing import Any
from urllib.parse import quote

from common.utils import truncate_text

try:
    import yaml as _pyyaml
except ImportError:  # pragma: no cover
    _pyyaml = None

LARGE_FILE_BLOCK_BYTES = 50_000
LARGE_FILE_SHRINK_BYTES = 20_000
LARGE_FILE_SHRINK_LINES = 400
LARGE_FILE_SHRINK_RATIO = 0.6

_TRUNCATION_SENTINEL_RE = re.compile(
    r"(?i)(?://|#|/\*)\s*\.\.\.\s*(?:rest of|existing|unchanged|omitted|remaining|truncated)"
)
_LINE_PREFIX_RE = re.compile(r"(?m)^\d+:\s")
_SINGLE_LINE_PREFIX_RE = re.compile(r"^(\d+): (.*)$")
_JSONC_FILENAMES = {
    "tsconfig.json",
    "jsconfig.json",
    ".eslintrc.json",
    "devcontainer.json",
    "cspell.json",
    "biome.json",
}


def build_delete_tree_entries(
    clean_deletes: list[str],
    tree_index: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Build Git Data API tree entries (`sha: None`) for batch file deletions."""
    return [
        {
            "path": clean_del,
            "mode": tree_index.get(clean_del, {}).get("mode", "100644"),
            "type": "blob",
            "sha": None,
        }
        for clean_del in clean_deletes
    ]


def _preview_tail_item(val: str, max_len: int = 60) -> str:
    compact = val.replace("\r", "\\r").replace("\n", "\\n")
    if len(compact) > max_len:
        return compact[: max_len - 3] + "..."
    return compact


def _format_array_length_mismatch(arrays: list[tuple[str, list[str]]]) -> dict[str, Any]:
    lengths = {name: len(arr) for name, arr in arrays}
    last_items = {name: (_preview_tail_item(arr[-1]) if arr else "<empty>") for name, arr in arrays}
    len_parts = ", ".join(f"{name}={n}" for name, n in lengths.items())
    tail_parts = ", ".join(f"{name}[-1]={v!r}" for name, v in last_items.items())
    return {
        "isError": True,
        "error": (
            f"Parallel list length mismatch ({len_parts}); all lists must have equal length. Last items: {tail_parts}."
        ),
        "array_lengths": lengths,
        "last_items": last_items,
    }


def _try_strip_line_number_prefixes(target_old: str, target_new: str, buf: str) -> tuple[str, str, bool]:
    """Safely auto-strip display-only 'N: ' prefixes copied from gh_get_file_contents when uniquely verified."""
    old_lines = target_old.splitlines(keepends=True)
    if not old_lines:
        return target_old, target_new, False
    parsed_nums: list[int] = []
    stripped_old_parts: list[str] = []
    for raw_ln in old_lines:
        if raw_ln in {"\n", "\r\n", ""}:
            stripped_old_parts.append(raw_ln)
            continue
        eol = "\r\n" if raw_ln.endswith("\r\n") else ("\n" if raw_ln.endswith("\n") else "")
        body = raw_ln[: -len(eol)] if eol else raw_ln
        m = _SINGLE_LINE_PREFIX_RE.match(body)
        if not m:
            return target_old, target_new, False
        parsed_nums.append(int(m.group(1)))
        stripped_old_parts.append(m.group(2) + eol)
    if len(parsed_nums) < 2:
        return target_old, target_new, False
    if not all(b == a + 1 for a, b in zip(parsed_nums, parsed_nums[1:], strict=False)):
        return target_old, target_new, False
    stripped_old = "".join(stripped_old_parts)
    if not stripped_old or buf.count(stripped_old) != 1:
        return target_old, target_new, False

    stripped_new = target_new
    if target_new:
        new_lines = target_new.splitlines(keepends=True)
        new_parts: list[str] = []
        all_new_numbered = True
        saw_new_num = False
        for raw_ln in new_lines:
            if raw_ln in {"\n", "\r\n", ""}:
                new_parts.append(raw_ln)
                continue
            eol = "\r\n" if raw_ln.endswith("\r\n") else ("\n" if raw_ln.endswith("\n") else "")
            body = raw_ln[: -len(eol)] if eol else raw_ln
            m = _SINGLE_LINE_PREFIX_RE.match(body)
            if not m:
                all_new_numbered = False
                break
            saw_new_num = True
            new_parts.append(m.group(2) + eol)
        if all_new_numbered and saw_new_num:
            stripped_new = "".join(new_parts)
    return stripped_old, stripped_new, True


def _is_jsonc_path(clean_path: str) -> bool:
    norm = clean_path.replace("\\", "/").lower()
    parts = norm.split("/")
    if ".vscode" in parts:
        return True
    base = parts[-1]
    if base in _JSONC_FILENAMES:
        return True
    return base.startswith(("tsconfig.", "jsconfig.")) and base.endswith(".json")


def _extract_error_line_snippet(text: str, lineno: int | None) -> str:
    if lineno is None or lineno < 1:
        return ""
    lines = text.splitlines()
    if lineno <= len(lines):
        snippet = lines[lineno - 1].strip()
        return snippet[:160] + ("..." if len(snippet) > 160 else "")
    return ""


async def _check_file_syntax(clean_path: str, text: str) -> dict[str, Any] | None:
    """Run zero-heavy-dependency syntax pre-checks for .py, .json, .toml, .yml/.yaml, and .sh files."""
    lower = clean_path.lower()
    if lower.endswith(".py"):
        try:
            ast.parse(text, filename=clean_path)
        except SyntaxError as exc:
            return {
                "path": clean_path,
                "language": "python",
                "line": exc.lineno,
                "column": exc.offset,
                "message": exc.msg or str(exc),
                "snippet": _extract_error_line_snippet(text, exc.lineno),
            }
        return None

    if lower.endswith(".json") and not _is_jsonc_path(clean_path):
        try:
            json.loads(text)
        except json.JSONDecodeError as exc:
            return {
                "path": clean_path,
                "language": "json",
                "line": exc.lineno,
                "column": exc.colno,
                "message": exc.msg,
                "snippet": _extract_error_line_snippet(text, exc.lineno),
            }
        return None

    if lower.endswith(".toml"):
        try:
            tomllib.loads(text)
        except tomllib.TOMLDecodeError as exc:
            return {
                "path": clean_path,
                "language": "toml",
                "line": None,
                "column": None,
                "message": str(exc),
                "snippet": "",
            }
        return None

    if lower.endswith((".yml", ".yaml")) and _pyyaml is not None:
        if "{{" in text and "${{" not in text:
            return None
        try:
            list(_pyyaml.safe_load_all(text))
        except _pyyaml.YAMLError as exc:
            mark = getattr(exc, "problem_mark", None)
            lineno = (int(mark.line) + 1) if mark is not None else None
            colno = (int(mark.column) + 1) if mark is not None else None
            return {
                "path": clean_path,
                "language": "yaml",
                "line": lineno,
                "column": colno,
                "message": str(getattr(exc, "problem", None) or exc),
                "snippet": _extract_error_line_snippet(text, lineno),
            }
        return None

    if lower.endswith(".sh"):
        bash_bin = shutil.which("bash")
        if not bash_bin:
            return None
        try:
            proc = await asyncio.create_subprocess_exec(
                bash_bin,
                "-n",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            _, stderr_bytes = await asyncio.wait_for(
                proc.communicate(input=text.encode("utf-8")),
                timeout=2.0,
            )
            if proc.returncode != 0:
                err_msg = stderr_bytes.decode("utf-8", errors="replace").strip()
                m_line = re.search(r"line\s+(\d+):", err_msg)
                lineno = int(m_line.group(1)) if m_line else None
                return {
                    "path": clean_path,
                    "language": "shell",
                    "line": lineno,
                    "column": None,
                    "message": err_msg[:240] or "bash -n syntax check failed",
                    "snippet": _extract_error_line_snippet(text, lineno),
                }
        except Exception:
            return None
    return None


async def _validate_files_syntax(files: list[tuple[str, str]]) -> dict[str, Any] | None:
    errors: list[dict[str, Any]] = []
    for clean_path, text in files:
        err = await _check_file_syntax(clean_path, text)
        if err is not None:
            errors.append(err)
    if not errors:
        return None
    first = errors[0]
    loc = f" (line {first['line']})" if first.get("line") else ""
    return {
        "isError": True,
        "error": (
            f"Syntax pre-check failed for '{first['path']}'{loc} [{first['language']}]: {first['message']}. "
            "Fix the syntax error or pass skip_syntax_check=True to override."
        ),
        "syntax_errors": errors,
    }


def _validate_repo_path(raw_path: str) -> tuple[str, str | None]:
    clean = raw_path.strip().lstrip("/")
    if not clean:
        return "", "File path must not be empty."
    if ".." in clean.split("/"):
        return "", f"Invalid file path '{raw_path}': '..' path segments are not allowed."
    return clean, None


def _detect_newline_style(text: str) -> str:
    if "\r\n" in text and "\n" not in text.replace("\r\n", ""):
        return "\r\n"
    if "\r\n" not in text:
        return "\n"
    return "mixed"


def _diagnose_patch_miss(buf: str, target_old: str, *, max_candidates: int = 2) -> list[dict]:
    """Find closest matching line windows when gh_patch_files fails with 0 exact matches."""
    buf_lines = buf.splitlines()
    target_lines = target_old.splitlines()
    if not buf_lines or not target_lines:
        return []

    def _format_window(start_idx: int, end_idx: int, score: float, reason: str) -> dict:
        display_end = min(len(buf_lines), start_idx + min(len(target_lines), 40))
        effective_end = max(end_idx, display_end)
        snippet = "\n".join(f"{i + 1}: {buf_lines[i]}" for i in range(start_idx, effective_end))
        out: dict = {
            "start_line": start_idx + 1,
            "end_line": effective_end,
            "similarity": round(score, 2),
            "reason": reason,
            "snippet": truncate_text(snippet, max_chars=2000),
        }
        compare_len = min(len(target_lines), effective_end - start_idx)
        for offset in range(compare_len):
            if buf_lines[start_idx + offset] != target_lines[offset]:
                out["first_mismatch_line"] = start_idx + offset + 1
                out["expected_line"] = truncate_text(target_lines[offset], max_chars=160)
                out["actual_line"] = truncate_text(buf_lines[start_idx + offset], max_chars=160)
                break
        return out

    # Fast O(n) pass: exact line match after stripping leading/trailing whitespace
    stripped_target = [ln.strip() for ln in target_lines]
    if any(stripped_target):
        win = len(stripped_target)
        trimmed_hits: list[dict] = []
        for idx in range(len(buf_lines) - win + 1):
            if [buf_lines[j].strip() for j in range(idx, idx + win)] == stripped_target:
                trimmed_hits.append(_format_window(idx, idx + win, 0.99, "whitespace_or_indent_mismatch"))
                if len(trimmed_hits) >= max_candidates:
                    return trimmed_hits
        if trimmed_hits:
            return trimmed_hits

    # Bounded fuzzy pass for small/medium files to avoid blocking the event loop
    if len(buf_lines) > 3000:
        return []
    win = min(len(target_lines), 25)
    target_sample = "\n".join(target_lines[:win])
    scored: list[tuple[float, int, int]] = []
    matcher = difflib.SequenceMatcher(None, target_sample, "")
    for idx in range(max(1, len(buf_lines) - win + 1)):
        end_idx = min(len(buf_lines), idx + win)
        cand = "\n".join(buf_lines[idx:end_idx])
        matcher.set_seq2(cand)
        if matcher.quick_ratio() < 0.45:
            continue
        ratio = matcher.ratio()
        if ratio >= 0.45:
            scored.append((ratio, idx, end_idx))
    scored.sort(key=lambda item: item[0], reverse=True)

    selected: list[dict] = []
    used_ranges: list[tuple[int, int]] = []
    for ratio, s_idx, e_idx in scored:
        if any(not (e_idx <= us or s_idx >= ue) for us, ue in used_ranges):
            continue
        selected.append(_format_window(s_idx, e_idx, ratio, "closest_fuzzy_match"))
        used_ranges.append((s_idx, e_idx))
        if len(selected) >= max_candidates:
            break
    return selected


def _locate_patch_matches(buf: str, target_old: str, *, max_locations: int = 10) -> list[dict]:
    """Return 1-based line numbers and compact surrounding context for ambiguous multi-match patches."""
    buf_lines = buf.splitlines()
    locations: list[dict] = []
    pos = 0
    while len(locations) < max_locations:
        idx = buf.find(target_old, pos)
        if idx == -1:
            break
        line_no = buf.count("\n", 0, idx) + 1
        ctx_start = max(0, line_no - 2)
        ctx_end = min(len(buf_lines), line_no + 1)
        ctx = "\n".join(f"{i + 1}: {buf_lines[i]}" for i in range(ctx_start, ctx_end))
        locations.append({"line": line_no, "context": truncate_text(ctx, max_chars=300)})
        pos = idx + max(1, len(target_old))
    return locations


def _check_large_overwrite_guard(
    path: str,
    *,
    orig_bytes: int,
    orig_text: str | None,
    new_content: str,
) -> str | None:
    new_bytes = len(new_content.encode("utf-8"))
    if orig_bytes >= LARGE_FILE_BLOCK_BYTES:
        return (
            f"Overwrite blocked for large file '{path}' ({orig_bytes:,} bytes >= {LARGE_FILE_BLOCK_BYTES:,} bytes): "
            "use gh_patch_files for targeted edits to prevent LLM output truncation, "
            "or pass allow_large_overwrite=True if intentionally replacing the entire file."
        )
    orig_lines = len(orig_text.splitlines()) if orig_text is not None else 0
    new_lines = len(new_content.splitlines())
    if orig_bytes >= LARGE_FILE_SHRINK_BYTES or orig_lines >= LARGE_FILE_SHRINK_LINES:
        if new_bytes < int(orig_bytes * LARGE_FILE_SHRINK_RATIO) or (
            orig_lines > 0 and new_lines < int(orig_lines * LARGE_FILE_SHRINK_RATIO)
        ):
            return (
                f"Overwrite blocked for '{path}': replacement shrinks file excessively "
                f"({orig_bytes:,} -> {new_bytes:,} bytes, {orig_lines} -> {new_lines} lines). "
                "Use gh_patch_files for partial edits, or pass allow_large_overwrite=True to confirm."
            )
        if _TRUNCATION_SENTINEL_RE.search(new_content) and (
            orig_text is None or not _TRUNCATION_SENTINEL_RE.search(orig_text)
        ):
            return (
                f"Overwrite blocked for '{path}': truncation placeholder comment detected in replacement content. "
                "Use gh_patch_files for partial edits, or pass allow_large_overwrite=True to confirm."
            )
    return None


def _default_diff_chars() -> int:
    return int(os.getenv("DEFAULT_DIFF_CHARS", "15000"))


def _apply_diff_budget(files: list[dict], max_chars: int | None) -> list[dict]:
    effective_max = _default_diff_chars() if (max_chars is None or max_chars <= 0) else max(1000, min(max_chars, 64000))
    files_out = []
    remaining = effective_max
    for f in files:
        patch = f.get("patch") or ""
        if effective_max > 0 and remaining <= 0 and patch:
            patch = "[TRUNCATED: diff budget exhausted]"
        elif patch and effective_max > 0:
            if len(patch) > remaining:
                patch = truncate_text(patch, max_chars=max(200, remaining))
            remaining -= len(patch)
        files_out.append(
            {
                "filename": f["filename"],
                "status": f["status"],
                "additions": f.get("additions", 0),
                "deletions": f.get("deletions", 0),
                "patch": patch,
            }
        )
    return files_out


def _build_change_receipt(
    *,
    action: str,
    owner: str,
    repo: str,
    summary_line: str,
    html_url: str = "",
    branch: str = "",
    commit_sha: str = "",
    base_commit_sha: str = "",
    files_changed: int | None = None,
    additions: int | None = None,
    deletions: int | None = None,
    number: int | None = None,
    comment_id: int | None = None,
) -> dict:
    receipt: dict = {
        "action": action,
        "repo": f"{owner}/{repo}",
        "summary_line": summary_line,
        "html_url": html_url,
    }
    if branch:
        receipt["branch"] = branch
    if commit_sha:
        receipt["commit_sha"] = commit_sha
        receipt["short_sha"] = commit_sha[:7]
    if base_commit_sha and commit_sha:
        receipt["compare_url"] = f"https://github.com/{owner}/{repo}/compare/{base_commit_sha[:7]}...{commit_sha[:7]}"
    if branch and branch not in {"main", "master"} and action != "delete_branch":
        receipt["new_pr_url"] = f"https://github.com/{owner}/{repo}/compare/{quote(branch, safe='/')}?expand=1"
    if files_changed is not None:
        receipt["files_changed"] = files_changed
    if additions is not None:
        receipt["additions"] = additions
    if deletions is not None:
        receipt["deletions"] = deletions
    if number is not None:
        receipt["number"] = number
    if comment_id is not None:
        receipt["comment_id"] = comment_id
    return receipt

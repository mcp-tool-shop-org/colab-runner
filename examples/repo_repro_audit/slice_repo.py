"""Deterministic hotspot slicer for open-weight repo repro audits.

Scans a target repository (Python, JS/TS, or Rust), skips tests and generated
trees, prioritizes untested hotspots from `atlas/structure.json` when present,
splits large modules into bounded windows with preserved headers, and extracts
exported/defined symbol names for downstream anti-cheese verification.
"""

from __future__ import annotations

import argparse
import ast
import json
import re
from pathlib import Path
from typing import Any

SKIP_DIRS = frozenset({
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "dist",
    "build",
    "target",
    "coverage",
    "fixtures",
    "site",
    "atlas",
    "docs",
})

LANG_BY_SUFFIX = {
    ".py": "python",
    ".js": "javascript",
    ".mjs": "javascript",
    ".ts": "typescript",
    ".rs": "rust",
}

JS_EXPORT_RE = re.compile(
    r"^\s*export\s+(?:default\s+)?(?:async\s+)?(?:function|class|const|let)\s+([A-Za-z_][A-Za-z0-9_]*)"
)
RUST_PUB_RE = re.compile(
    r"^\s*pub(?:\([^)]*\))?\s+(?:async\s+)?(?:fn|struct|enum)\s+([A-Za-z_][A-Za-z0-9_]*)"
)


def is_test_path(rel_posix: str) -> bool:
    low = rel_posix.lower()
    parts = low.split("/")
    name = parts[-1]
    if any(p in ("test", "tests", "__tests__", "spec", "specs") for p in parts[:-1]):
        return True
    if name.startswith("test_") or name.endswith("_test.py") or name.endswith("_test.rs"):
        return True
    if ".test." in name or ".spec." in name or name == "conftest.py":
        return True
    return False


def _load_atlas_untested(repo_root: Path) -> set[str]:
    struct_path = repo_root / "atlas" / "structure.json"
    if not struct_path.is_file():
        return set()
    try:
        data = json.loads(struct_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    untested: set[str] = set()
    for key in ("untested", "untestedFiles", "untested_files"):
        raw = data.get(key)
        if isinstance(raw, list):
            for item in raw:
                if isinstance(item, str):
                    untested.add(item.replace("\\", "/"))
                elif isinstance(item, dict) and isinstance(item.get("path"), str):
                    untested.add(item["path"].replace("\\", "/"))
    return untested


def extract_symbols(lang: str, text: str) -> list[str]:
    syms: list[str] = []
    if lang == "python":
        try:
            tree = ast.parse(text)
            for node in tree.body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    if not node.name.startswith("_"):
                        syms.append(node.name)
        except SyntaxError:
            for ln in text.splitlines():
                m = re.match(r"^(?:async\s+)?(?:def|class)\s+([A-Za-z][A-Za-z0-9_]*)", ln)
                if m:
                    syms.append(m.group(1))
    elif lang in ("javascript", "typescript"):
        for ln in text.splitlines():
            m = JS_EXPORT_RE.match(ln)
            if m:
                syms.append(m.group(1))
    elif lang == "rust":
        for ln in text.splitlines():
            m = RUST_PUB_RE.match(ln)
            if m:
                syms.append(m.group(1))
    seen: set[str] = set()
    out: list[str] = []
    for s in syms:
        if s not in seen:
            seen.add(s)
            out.append(s)
    return out


def _first_doc_line(node: ast.AST) -> str:
    doc = ast.get_docstring(node) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Module)) else None
    if not doc:
        return ""
    first = doc.strip().splitlines()[0].strip()
    return first[:120]


def _format_py_func_sig(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    prefix = "async def " if isinstance(node, ast.AsyncFunctionDef) else "def "
    args_str = ast.unparse(node.args)
    ret_str = f" -> {ast.unparse(node.returns)}" if node.returns is not None else ""
    doc = _first_doc_line(node)
    suffix = f"  # {doc}" if doc else ""
    return f"{prefix}{node.name}({args_str}){ret_str}{suffix}"


def extract_signatures(lang: str, text: str, max_entries: int = 24) -> list[str]:
    """Extract exact public API signatures and 1-line docstrings to prevent API hallucination."""
    sigs: list[str] = []
    if lang == "python":
        try:
            tree = ast.parse(text)
            for node in tree.body:
                if len(sigs) >= max_entries:
                    break
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if not node.name.startswith("_"):
                        sigs.append(_format_py_func_sig(node))
                elif isinstance(node, ast.ClassDef) and not node.name.startswith("_"):
                    bases = ", ".join(ast.unparse(b) for b in node.bases)
                    cls_hdr = f"class {node.name}({bases}):" if bases else f"class {node.name}:"
                    doc = _first_doc_line(node)
                    if doc:
                        cls_hdr += f"  # {doc}"
                    sigs.append(cls_hdr)
                    for item in node.body:
                        if len(sigs) >= max_entries:
                            break
                        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                            if item.name == "__init__" or not item.name.startswith("_"):
                                sigs.append("  " + _format_py_func_sig(item))
        except SyntaxError:
            pass
    elif lang in ("javascript", "typescript"):
        for ln in text.splitlines():
            if JS_EXPORT_RE.match(ln):
                sigs.append(ln.strip()[:140])
                if len(sigs) >= max_entries:
                    break
    elif lang == "rust":
        for ln in text.splitlines():
            if RUST_PUB_RE.match(ln):
                sigs.append(ln.strip()[:140])
                if len(sigs) >= max_entries:
                    break
    return sigs


def _find_sibling_test_excerpt(repo_root: Path, rel_posix: str, max_lines: int = 35, max_chars: int = 1800) -> str:
    """Return a short excerpt of a matching sibling unit test so models see real input contracts."""
    rel = Path(rel_posix)
    stem = rel.stem
    candidates = [
        repo_root / "tests" / f"test_{stem}.py",
        repo_root / "test" / f"test_{stem}.py",
        repo_root / "tests" / f"{stem}_test.py",
        repo_root / rel.parent / f"test_{stem}.py",
        repo_root / rel.parent / f"{stem}.test.ts",
        repo_root / rel.parent / f"{stem}.test.js",
        repo_root / "test" / f"{stem}.test.ts",
    ]
    for cand in candidates:
        if cand.is_file():
            try:
                raw_lines = cand.read_text(encoding="utf-8").splitlines()[:max_lines]
            except (OSError, UnicodeDecodeError):
                continue
            excerpt = "\n".join(raw_lines).strip()
            if excerpt:
                return f"# From {cand.relative_to(repo_root).as_posix()}\n{excerpt}"[:max_chars]
    return ""


def _header_lines(lang: str, lines: list[str], limit: int = 35) -> list[str]:
    hdr: list[str] = []
    for ln in lines[:limit]:
        s = ln.strip()
        if not s or s.startswith(("#", "//", "/*", "*")):
            continue
        if lang == "python" and (s.startswith("import ") or s.startswith("from ")):
            hdr.append(ln)
        elif lang in ("javascript", "typescript") and (s.startswith("import ") or "require(" in s):
            hdr.append(ln)
        elif lang == "rust" and (s.startswith("use ") or s.startswith("mod ")):
            hdr.append(ln)
    return hdr


def slice_repository(
    repo_root: Path,
    *,
    languages: set[str] | None = None,
    max_lines: int = 240,
    overlap_lines: int = 20,
    max_slices: int = 24,
    min_lines: int = 12,
) -> list[dict[str, Any]]:
    """Return deterministically prioritized source slices for `repo_root`."""
    root = repo_root.resolve()
    untested = _load_atlas_untested(root)
    allowed_langs = languages or set(LANG_BY_SUFFIX.values())

    candidates: list[tuple[tuple[int, int, str], Path, str, list[str]]] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root)
        if any(part in SKIP_DIRS or part.startswith(".") for part in rel.parts[:-1]):
            continue
        lang = LANG_BY_SUFFIX.get(path.suffix.lower())
        if lang is None or lang not in allowed_langs:
            continue
        rel_posix = rel.as_posix()
        if is_test_path(rel_posix):
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        lines = text.splitlines()
        if len(lines) < min_lines:
            continue
        untested_flag = 0 if rel_posix in untested else 1
        # Prioritize atlas-untested files, then richer logic modules (bounded so huge blobs don't monopolize).
        complexity_rank = -min(len(lines), 1200)
        candidates.append(((untested_flag, complexity_rank, rel_posix), path, lang, lines))

    candidates.sort(key=lambda row: row[0])
    slices: list[dict[str, Any]] = []
    step = max(40, max_lines - overlap_lines)

    for (untested_flag, _, rel_posix), _, lang, lines in candidates:
        full_text = "\n".join(lines)
        file_symbols = extract_symbols(lang, full_text)
        file_signatures = extract_signatures(lang, full_text)
        sibling_test = _find_sibling_test_excerpt(root, rel_posix)
        header = _header_lines(lang, lines)
        total = len(lines)
        chunk_idx = 0
        start = 0
        while start < total and len(slices) < max_slices:
            end = min(total, start + max_lines)
            body_lines = lines[start:end]
            snippet = "\n".join(body_lines)
            local_syms = extract_symbols(lang, snippet)
            symbols = local_syms or file_symbols[:12]
            slice_id = f"s{len(slices) + 1:03d}"
            slices.append({
                "slice_id": slice_id,
                "path": rel_posix,
                "language": lang,
                "start_line": start + 1,
                "end_line": end,
                "total_lines": total,
                "chunk_index": chunk_idx,
                "atlas_untested": untested_flag == 0,
                "symbols": symbols,
                "signatures": file_signatures,
                "sibling_test_excerpt": sibling_test,
                "header": "\n".join(header),
                "code": snippet,
            })
            if end >= total:
                break
            start += step
            chunk_idx += 1
        if len(slices) >= max_slices:
            break
    return slices


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Deterministically slice a repo for open-weight repro auditing")
    p.add_argument("--repo", required=True, help="Target repository directory")
    p.add_argument("--out", required=True, help="Output JSONL path")
    p.add_argument("--lang", action="append", default=None, help="Filter language (python, javascript, typescript, rust)")
    p.add_argument("--max-lines", type=int, default=240)
    p.add_argument("--max-slices", type=int, default=24)
    args = p.parse_args(argv)

    langs = {x.strip().lower() for x in args.lang} if args.lang else None
    rows = slice_repository(
        Path(args.repo),
        languages=langs,
        max_lines=args.max_lines,
        max_slices=args.max_slices,
    )
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, sort_keys=True) + "\n")
    print(f"SLICED repo={args.repo} slices={len(rows)} out={out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""L1 committed-Git-snapshot reader (blocks uncommitted draft read leakage)."""
from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional

from core.contracts import canonical_json, sha256_bytes


def _run_git(repo: Path, args: List[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "--no-optional-locks", "-C", str(repo), *args],
        capture_output=True,
    )


def resolve_commit_sha(repo: Path, ref: str = "HEAD") -> str:
    """Resolve a Git ref strictly to a commit OID."""
    proc = _run_git(repo, ["rev-parse", "--verify", "-q", f"{ref}^{{commit}}"])
    if proc.returncode != 0:
        raise ValueError(f"Cannot resolve commit ref {ref!r} in {repo}: {proc.stderr.decode(errors='replace').strip()}")
    return proc.stdout.decode().strip()


def read_committed_snapshot(
    repo: Path,
    ref: str = "HEAD",
    prefix: str = "",
    *,
    include_bytes: bool = True,
) -> Dict[str, Any]:
    """Read ONLY committed blobs from Git tree; ignores working tree edits, untracked files, symlinks, and submodules."""
    repo = Path(repo)
    commit_sha = resolve_commit_sha(repo, ref)

    ls_args = ["--literal-pathspecs", "ls-tree", "-r", "-z", commit_sha]
    if prefix:
        ls_args.extend(["--", prefix])
    ls_proc = _run_git(repo, ls_args)
    if ls_proc.returncode != 0:
        raise RuntimeError(f"git ls-tree failed: {ls_proc.stderr.decode(errors='replace').strip()}")

    files: Dict[str, Dict[str, Any]] = {}
    manifest_rows: List[Dict[str, str]] = []

    raw_records = ls_proc.stdout.split(b"\x00")
    for rec in raw_records:
        if not rec:
            continue
        meta_bytes, _, path_bytes = rec.partition(b"\t")
        if not path_bytes:
            continue
        meta_parts = meta_bytes.decode("utf-8", errors="strict").split()
        if len(meta_parts) < 3:
            continue
        mode, obj_type, oid = meta_parts[0], meta_parts[1], meta_parts[2]
        # Exclude symlinks (120000), submodules/gitlinks (160000), and non-blobs.
        if obj_type != "blob" or mode == "120000":
            continue
        rel_path = path_bytes.decode("utf-8", errors="strict")

        blob_proc = _run_git(repo, ["cat-file", "blob", oid])
        if blob_proc.returncode != 0:
            raise RuntimeError(f"git cat-file blob {oid} failed: {blob_proc.stderr.decode(errors='replace').strip()}")
        content = blob_proc.stdout
        digest = sha256_bytes(content)

        entry: Dict[str, Any] = {
            "oid": oid,
            "sha256": digest,
            "size": len(content),
        }
        if include_bytes:
            entry["bytes"] = content
        files[rel_path] = entry
        manifest_rows.append({"path": rel_path, "oid": oid, "sha256": digest})

    manifest_rows.sort(key=lambda r: r["path"])
    bundle_sha256 = sha256_bytes(canonical_json(manifest_rows).encode("utf-8"))
    return {
        "commit_sha": commit_sha,
        "ref": ref,
        "files": files,
        "bundle_sha256": bundle_sha256,
    }


def read_committed_text(repo: Path, rel_path: str, ref: str = "HEAD") -> Optional[str]:
    """Read a single committed regular file as UTF-8 text, or None if missing/non-blob."""
    snap = read_committed_snapshot(repo, ref=ref, prefix=rel_path, include_bytes=True)
    item = snap["files"].get(rel_path)
    if item is None:
        return None
    return item["bytes"].decode("utf-8")

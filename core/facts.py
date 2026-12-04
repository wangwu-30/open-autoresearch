"""L1 append-only Fact v2 ledger verifier and isolated stream writer."""
from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from core.contracts import UTC_TS_RE, check_fact_schema

EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
ZERO_OID = "0" * 40
FACT_FILE_RE = re.compile(r"^(facts/.+)/(\d{4})/(\d{2})/(\d{2})\.jsonl$")
STREAM_RACE_MARKERS = (
    "non-fast-forward",
    "fetch first",
    "rejected",
    "stale info",
    "cannot lock ref",
    "failed to lock",
)

PROTECTED_CONTROL_PLANE_PATTERNS = (
    "missions/*/evaluators/*",
    "missions/*/evaluators/**/*",
    "core/budget.py",
    "core/verify_gate.py",
    "core/facts.py",
    "core/contracts.py",
    "definitions/actors.json",
    "definitions/scopes.json",
    ".github/*",
    ".github/**/*",
)


def _git(repo: Path, args: List[str], *, env: Optional[Dict[str, str]] = None, check: bool = True) -> subprocess.CompletedProcess:
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    return subprocess.run(
        ["git", "--no-optional-locks", "-C", str(repo), *args],
        capture_output=True,
        check=check,
        env=merged_env,
    )


def _blob(repo: Path, rev: str, path: str) -> Optional[bytes]:
    proc = _git(repo, ["show", f"{rev}:{path}"], check=False)
    return proc.stdout if proc.returncode == 0 else None


def parse_jsonl_bytes(raw: bytes, label: str) -> Tuple[List[Tuple[int, Dict[str, Any]]], List[str]]:
    facts: List[Tuple[int, Dict[str, Any]]] = []
    errs: List[str] = []
    for line_no, line_bytes in enumerate(raw.splitlines(), 1):
        line = line_bytes.decode("utf-8", errors="replace")
        if not line.strip():
            errs.append(f"{label}:{line_no}: blank line")
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError as exc:
            errs.append(f"{label}:{line_no}: invalid JSON: {exc}")
            continue
        facts.append((line_no, obj))
    return facts, errs


def validate_files(paths: List[Path]) -> Tuple[int, List[str], int]:
    """Validate whole JSONL fact files."""
    seen_ids = set()
    errs: List[str] = []
    count = 0
    for p in paths:
        raw = Path(p).read_bytes()
        if raw and not raw.endswith(b"\n"):
            errs.append(f"{p}: file must end with a newline")
        facts, perrs = parse_jsonl_bytes(raw, str(p))
        errs.extend(perrs)
        for line_no, entry in facts:
            count += 1
            for err in check_fact_schema(entry):
                errs.append(f"{p}:{line_no}: {err}")
            fid = entry.get("id")
            if fid in seen_ids:
                errs.append(f"{p}:{line_no}: duplicate id {fid}")
            seen_ids.add(fid)
    return len(errs), errs, count


def load_registry(repo: Path, rev: str) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    actors_raw = _blob(repo, rev, "definitions/actors.json") or b"{}"
    scopes_raw = _blob(repo, rev, "definitions/scopes.json") or b"{}"
    return json.loads(actors_raw), json.loads(scopes_raw)


def _resolve_registry_rev(repo: Path, ref: str, head: str, explicit_rev: Optional[str]) -> str:
    if explicit_rev:
        return explicit_rev
    if ref.startswith("streams/"):
        for candidate in ("origin/main", "main", "HEAD"):
            proc = _git(repo, ["rev-parse", "--verify", "-q", f"{candidate}^{{commit}}"], check=False)
            if proc.returncode == 0:
                return candidate
    return head


def check_diff(
    repo: Path,
    base: str,
    head: str,
    ref: str,
    *,
    registry_rev: Optional[str] = None,
) -> Tuple[int, List[str], int]:
    """Enforce append-only, single-writer, date/path match, and schema rules on git diff."""
    repo = Path(repo)
    if base in ("", ZERO_OID):
        base = EMPTY_TREE
        if not ref.startswith("streams/"):
            mb = _git(repo, ["merge-base", head, "origin/main"], check=False)
            if mb.returncode == 0 and mb.stdout.decode().strip():
                base = mb.stdout.decode().strip()
        else:
            # For stream branches, find merge-base if forked from main; otherwise EMPTY_TREE for orphan stream.
            for main_ref in ("origin/main", "main"):
                mb = _git(repo, ["merge-base", head, main_ref], check=False)
                if mb.returncode == 0 and mb.stdout.decode().strip():
                    base = mb.stdout.decode().strip()
                    break

    reg_rev = _resolve_registry_rev(repo, ref, head, registry_rev)
    actors, scopes = load_registry(repo, reg_rev)
    by_stream = {a["stream"]: name for name, a in actors.items() if a.get("stream")}

    errs: List[str] = []
    stream_mode = ref.startswith("streams/")
    if stream_mode and ref not in by_stream:
        errs.append(f"{ref}: no actor registered for this stream branch")

    diff_proc = _git(repo, ["diff", "--name-status", "--no-renames", base, head])
    changes = [line for line in diff_proc.stdout.decode().splitlines() if line.strip()]

    for line in changes:
        status, path = line.split("\t", 1)
        if stream_mode:
            owner_name = by_stream.get(ref, "")
            owner = actors.get(owner_name, {})
            if not owner or not path.startswith(owner["path"]):
                errs.append(f"{path}: stream {ref} may only write under {owner.get('path')}")
                continue
        elif path.startswith("facts/") and not path.startswith("facts/human/"):
            errs.append(f"{path}: only facts/human/ may change outside stream branches")
            continue

        if not path.startswith("facts/"):
            continue

        m = FACT_FILE_RE.match(path)
        if not m:
            errs.append(f"{path}: fact files must be facts/<actor path>/YYYY/MM/DD.jsonl")
            continue
        if status not in ("A", "M"):
            errs.append(f"{path}: status {status} not allowed; facts are append-only")
            continue

        old = _blob(repo, base, path) or b""
        new = _blob(repo, head, path) or b""
        if not new.startswith(old):
            errs.append(f"{path}: existing facts were changed or removed")
            continue
        if new and not new.endswith(b"\n"):
            errs.append(f"{path}: file must end with a newline")

        owner_name = next((n for n, a in actors.items() if path.startswith(a["path"])), None)
        owner = actors.get(owner_name) if owner_name else None
        if not owner:
            errs.append(f"{path}: no registered actor owns this path")
            continue

        appended_bytes = new[len(old):]
        facts, perrs = parse_jsonl_bytes(appended_bytes, path)
        errs.extend(perrs)
        file_date = "-".join((m.group(2), m.group(3), m.group(4)))

        for line_no, entry in facts:
            label = f"{path}:+{line_no}"
            for err in check_fact_schema(entry):
                errs.append(f"{label}: {err}")
            if entry.get("actor") != owner_name:
                errs.append(f"{label}: actor {entry.get('actor')!r} does not own this path ({owner_name})")
            if entry.get("kind") not in owner.get("kinds", []):
                errs.append(f"{label}: kind {entry.get('kind')!r} not allowed for {owner_name}")
            scope = entry.get("scope")
            if scope not in scopes:
                errs.append(f"{label}: scope {scope!r} is not registered")
            elif "*" not in owner.get("scopes", []) and scope not in owner.get("scopes", []):
                errs.append(f"{label}: scope {scope!r} not allowed for {owner_name}")
            ts_m = UTC_TS_RE.match(str(entry.get("timestamp", "")))
            if ts_m and "-".join((ts_m.group(1), ts_m.group(2), ts_m.group(3))) != file_date:
                errs.append(f"{label}: timestamp date differs from file date {file_date}")

    return len(errs), errs, len(changes)


def check_protected_paths(repo: Path, base: str, head: str) -> List[str]:
    """Return any protected evaluator/guardrail paths modified between base and head."""
    repo = Path(repo)
    mb = _git(repo, ["merge-base", base, head], check=False)
    effective_base = mb.stdout.decode().strip() if mb.returncode == 0 and mb.stdout.decode().strip() else base
    proc = _git(repo, ["diff", "--name-only", "--no-renames", effective_base, head])
    changed = [p for p in proc.stdout.decode().splitlines() if p.strip()]
    hits: List[str] = []
    for path in changed:
        if any(fnmatch.fnmatch(path, pat) for pat in PROTECTED_CONTROL_PLANE_PATTERNS):
            hits.append(path)
    return hits


def _build_stream_commit(
    repo: Path,
    parent_oid: Optional[str],
    rel_path: str,
    fact: Dict[str, Any],
    *,
    author_name: str,
    author_email: str,
) -> str:
    old_bytes = _blob(repo, parent_oid, rel_path) or b"" if parent_oid else b""
    new_line = (json.dumps(fact, ensure_ascii=False) + "\n").encode("utf-8")
    new_bytes = old_bytes + new_line

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_index = Path(tmpdir) / "git-index"
        idx_env = {
            "GIT_INDEX_FILE": str(tmp_index),
            "GIT_AUTHOR_NAME": author_name,
            "GIT_AUTHOR_EMAIL": author_email,
            "GIT_COMMITTER_NAME": author_name,
            "GIT_COMMITTER_EMAIL": author_email,
        }
        if parent_oid:
            _git(repo, ["read-tree", parent_oid], env=idx_env)

        hash_proc = subprocess.run(
            ["git", "--no-optional-locks", "-C", str(repo), "hash-object", "-w", "--stdin"],
            input=new_bytes,
            capture_output=True,
            check=True,
        )
        blob_oid = hash_proc.stdout.decode().strip()
        _git(repo, ["update-index", "--add", "--cacheinfo", f"100644,{blob_oid},{rel_path}"], env=idx_env)
        tree_oid = _git(repo, ["write-tree"], env=idx_env).stdout.decode().strip()

        ct_args = ["commit-tree", tree_oid]
        if parent_oid:
            ct_args.extend(["-p", parent_oid])
        ct_args.extend(["-m", f"fact: {fact['type']} ({fact['id']})"])
        return _git(repo, ct_args, env=idx_env).stdout.decode().strip()


def append_fact_to_stream(
    repo: Path,
    stream_branch: str,
    fact: Dict[str, Any],
    *,
    remote: Optional[str] = None,
    author_name: str = "open-autoresearch",
    author_email: str = "worker@open-autoresearch.local",
    max_retries: int = 4,
    _before_push_hook: Optional[Callable[[], None]] = None,
) -> Dict[str, Any]:
    """Atomically append a Fact v2 line to a stream branch using an isolated temp GIT_INDEX_FILE."""
    if max_retries < 1:
        raise ValueError("max_retries must be >= 1")
    repo = Path(repo)
    errs = check_fact_schema(fact)
    if errs:
        raise ValueError("Refusing invalid fact: " + "; ".join(errs))

    actors, scopes = load_registry(repo, "HEAD")
    actor_name = fact["actor"]
    actor_cfg = actors.get(actor_name)
    if not actor_cfg:
        raise ValueError(f"Actor {actor_name!r} is not registered in definitions/actors.json")
    if actor_cfg.get("stream") != stream_branch:
        raise ValueError(f"Actor {actor_name!r} is registered for stream {actor_cfg.get('stream')!r}, not {stream_branch!r}")
    if fact["kind"] not in actor_cfg.get("kinds", []):
        raise ValueError(f"Kind {fact['kind']!r} not allowed for {actor_name!r}")
    if fact["scope"] not in scopes:
        raise ValueError(f"Scope {fact['scope']!r} is not registered")

    ts_m = UTC_TS_RE.match(fact["timestamp"])
    if not ts_m:
        raise ValueError(f"Invalid UTC timestamp: {fact['timestamp']!r}")
    rel_path = f"{actor_cfg['path']}{ts_m.group(1)}/{ts_m.group(2)}/{ts_m.group(3)}.jsonl"

    ref = f"refs/heads/{stream_branch}"
    if not remote:
        p = _git(repo, ["rev-parse", "--verify", "-q", ref], check=False)
        parent_oid = p.stdout.decode().strip() if p.returncode == 0 and p.stdout.decode().strip() else None
        commit_oid = _build_stream_commit(
            repo, parent_oid, rel_path, fact, author_name=author_name, author_email=author_email
        )
        update_args = ["update-ref", ref, commit_oid]
        if parent_oid:
            update_args.append(parent_oid)
        _git(repo, update_args)
        return {
            "fact_id": fact["id"],
            "stream": stream_branch,
            "path": rel_path,
            "commit": commit_oid,
            "pushed_remote": None,
            "attempts": 1,
        }

    remote_ref = f"refs/remotes/{remote}/{stream_branch}"
    for attempt in range(1, max_retries + 1):
        _git(repo, ["fetch", "--no-tags", remote, f"{ref}:{remote_ref}"], check=False)
        parent_oid = None
        for candidate_ref in (remote_ref, ref):
            p = _git(repo, ["rev-parse", "--verify", "-q", candidate_ref], check=False)
            if p.returncode == 0 and p.stdout.decode().strip():
                parent_oid = p.stdout.decode().strip()
                break

        commit_oid = _build_stream_commit(
            repo, parent_oid, rel_path, fact, author_name=author_name, author_email=author_email
        )
        if _before_push_hook is not None and attempt == 1:
            _before_push_hook()

        push_proc = _git(repo, ["push", remote, f"{commit_oid}:{ref}"], check=False)
        if push_proc.returncode == 0:
            _git(repo, ["update-ref", ref, commit_oid])
            return {
                "fact_id": fact["id"],
                "stream": stream_branch,
                "path": rel_path,
                "commit": commit_oid,
                "pushed_remote": remote,
                "attempts": attempt,
            }

        stderr_text = push_proc.stderr.decode(errors="replace")
        stderr_lower = stderr_text.lower()
        if attempt < max_retries and any(marker in stderr_lower for marker in STREAM_RACE_MARKERS):
            continue
        raise RuntimeError(f"git push {ref} failed after {attempt} attempt(s): {stderr_text.strip()}")

    raise RuntimeError(f"git push {ref} exhausted {max_retries} attempt(s)")


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Fact v2 validator and diff checker")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_val = sub.add_parser("validate", help="Validate whole JSONL fact files")
    p_val.add_argument("files", nargs="+", type=Path)

    p_diff = sub.add_parser("check-diff", help="Check append-only and single-writer rules between two commits")
    p_diff.add_argument("base")
    p_diff.add_argument("head")
    p_diff.add_argument("--ref", required=True)
    p_diff.add_argument("--repo", type=Path, default=Path("."))
    p_diff.add_argument("--registry-rev", default=None)

    p_prot = sub.add_parser("check-protected", help="List protected control-plane files touched in diff")
    p_prot.add_argument("base")
    p_prot.add_argument("head")
    p_prot.add_argument("--repo", type=Path, default=Path("."))
    p_prot.add_argument("--fail-on-hit", action="store_true")

    args = parser.parse_args(argv)
    if args.cmd == "validate":
        n_err, errs, count = validate_files(args.files)
        for e in errs:
            print(e)
        print(f"checked {count} facts, problems={n_err}")
        return 1 if n_err else 0

    if args.cmd == "check-diff":
        n_err, errs, n_changes = check_diff(
            args.repo, args.base, args.head, args.ref, registry_rev=args.registry_rev
        )
        for e in errs:
            print(e)
        print(f"check-diff {args.base[:12]}..{args.head[:12]} ref={args.ref}: {n_changes} changed paths, problems={n_err}")
        return 1 if n_err else 0

    if args.cmd == "check-protected":
        hits = check_protected_paths(args.repo, args.base, args.head)
        print(json.dumps({"protected_hits": hits}, ensure_ascii=False))
        return 1 if (args.fail_on_hit and hits) else 0

    return 2


if __name__ == "__main__":
    sys.exit(main())

# Mission: `oss-bug-hunter`

Find, reproduce, minimally fix, and prepare high-signal bug fixes or maintainability improvements for open-source repositories (such as `sgl-project/sglang` and `vllm-project/vllm`).

## Hard Quality Bar

1. **Real Impact Only**: Every candidate must have a real caller, valid input, independent expected contract, and observable deviation. Zero typo-only PRs, zero speculative defensive branches without callers, zero unverified perf claims.
2. **Mandatory Dedup Before Coding**: Search open, draft, closed, and recently merged PRs/issues and inspect actual diffs. If an open PR already fixes the same root cause, record a `dead_end_recorded` with revisit conditions instead of opening a duplicate PR.
3. **Baseline Failure First**: Capture the unmodified baseline failing (`baseline_exit_code != 0`) in `baseline.log` before applying the minimal causal diff (`fix.patch`), then prove the exact same entrypoint passes (`after_exit_code == 0`) in `after.log`.
4. **Required Candidate Bundle (`artifact_dir`)**:
   - `candidate.json`: metadata (`target_repo`, `base_commit`, `baseline_exit_code`, `after_exit_code`, `patch_sha256`, `dedup: {checked_at_utc, searched_queries, related_prs}`, `unverified_scope`).
   - `fix.patch`: minimal unified diff touching only target repo source/tests/docs.
   - `baseline.log` and `after.log`: raw command outputs.
5. **Human Submission Gate**: Never open an upstream PR automatically. After a distinct-vendor independent verifier passes the bundle, the claiming contributor reviews the diff line-by-line and submits under their own GitHub account.

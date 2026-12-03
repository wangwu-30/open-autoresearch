"""CLI, OAR, and deterministic offline mock runtime adapter."""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from adapters.base import AdapterResult

SAFE_ENV_KEYS = (
    "PATH",
    "HOME",
    "TMPDIR",
    "LANG",
    "LC_ALL",
    "TERM",
    "SSL_CERT_FILE",
    "REQUESTS_CA_BUNDLE",
    "NODE_PATH",
    "OAR_RUNTIME",
    "OAR_CODEX_SANDBOX",
    "OAR_KILL_GRACE_MS",
)


def _scrubbed_env(extra_env: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    env: Dict[str, str] = {}
    for key in SAFE_ENV_KEYS:
        if key in os.environ:
            env[key] = os.environ[key]
    if extra_env:
        env.update(extra_env)
    return env


def _terminate_process_group(proc: subprocess.Popen, grace_seconds: float = 5.0) -> None:
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except OSError:
        proc.terminate()
    deadline = time.monotonic() + grace_seconds
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return
        time.sleep(0.1)
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        proc.kill()
    proc.wait()


def run_adapter(
    *,
    driver: str,
    vendor: str,
    resolved_model: str,
    role: str,
    workspace: Path,
    artifact_dir: Path,
    prompt: str,
    timeout_seconds: int = 600,
    executable: Optional[str] = None,
    extra_env: Optional[Dict[str, str]] = None,
    mock_handler: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
    context: Optional[Dict[str, Any]] = None,
) -> AdapterResult:
    """Execute one bounded session via mock, OAR Node bridge, or external coding CLI."""
    workspace = Path(workspace)
    artifact_dir = Path(artifact_dir)
    workspace.mkdir(parents=True, exist_ok=True)
    artifact_dir.mkdir(parents=True, exist_ok=True)

    req = {
        "driver": driver,
        "vendor": vendor,
        "resolved_model": resolved_model,
        "role": role,
        "workspace": str(workspace),
        "artifact_dir": str(artifact_dir),
        "prompt": prompt,
        "timeout_seconds": timeout_seconds,
        "context": context or {},
    }

    if driver == "mock":
        if mock_handler is None:
            raise ValueError("driver='mock' requires a mock_handler callback")
        raw = mock_handler(req)
        return AdapterResult.from_dict(raw)

    if driver == "oar":
        node_bin = executable or shutil.which("node") or "/opt/homebrew/bin/node"
        oar_script = Path(__file__).resolve().parent / "oar_runner.mjs"
        env = _scrubbed_env(extra_env)
        env["OAR_CODEX_SANDBOX"] = "read-only" if role == "verify" else "workspace-write"
        env.setdefault("OAR_KILL_GRACE_MS", "5000")
        proc = subprocess.Popen(
            [node_bin, str(oar_script)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(workspace),
            env=env,
            text=True,
            start_new_session=True,
        )
        try:
            stdout, stderr = proc.communicate(input=json.dumps(req), timeout=timeout_seconds)
        except subprocess.TimeoutExpired:
            _terminate_process_group(proc, grace_seconds=5.0)
            return AdapterResult(
                status="aborted",
                deliverable_complete=False,
                outcome_kind="blocked",
                vendor=vendor,
                resolved_model=resolved_model,
                isolation_tier="os_sandbox",
                usage={"status": "unknown"},
                blocker_fingerprint="timeout",
                artifact_dir=str(artifact_dir),
                summary=f"OAR session timed out after {timeout_seconds}s",
            )
        if not stdout.strip():
            return AdapterResult(
                status="failed",
                deliverable_complete=False,
                outcome_kind="blocked",
                vendor=vendor,
                resolved_model=resolved_model,
                isolation_tier="prompt_and_git_guard",
                usage={"status": "unknown"},
                blocker_fingerprint="empty_oar_output",
                artifact_dir=str(artifact_dir),
                summary=f"OAR exited {proc.returncode}: {stderr.strip()[:300]}",
            )
        parsed = json.loads(stdout.strip().splitlines()[-1])
        return AdapterResult.from_dict(parsed)

    # Generic local CLI invocation (codex / claude / kimi / command).
    # Prompt and request metadata travel via stdin JSON or prompt file, never secrets in argv.
    cmd: List[str]
    isolation_tier = "prompt_and_git_guard"
    if driver == "codex":
        exe = executable or shutil.which("codex") or "codex"
        sandbox = "read-only" if role == "verify" else "workspace-write"
        isolation_tier = "os_sandbox"
        cmd = [exe, "exec", "--sandbox", sandbox, "--model", resolved_model, "-"]
    elif driver == "claude":
        exe = executable or shutil.which("claude") or "claude"
        isolation_tier = "disallowed_tools" if role == "verify" else "prompt_and_git_guard"
        cmd = [exe, "-p", "--model", resolved_model, "--output-format", "json"]
        if role == "verify":
            cmd.extend(["--disallowedTools", "Edit,Write"])
    elif driver == "kimi":
        exe = executable or shutil.which("kimi") or "kimi"
        cmd = [exe, "--print", "--model", resolved_model]
    elif driver == "command":
        if not executable:
            raise ValueError("driver='command' requires executable path")
        cmd = [executable]
    else:
        raise ValueError(f"Unsupported adapter driver: {driver!r}")

    env = _scrubbed_env(extra_env)
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=str(workspace),
        env=env,
        text=True,
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(input=prompt, timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        _terminate_process_group(proc, grace_seconds=5.0)
        return AdapterResult(
            status="aborted",
            deliverable_complete=False,
            outcome_kind="blocked",
            vendor=vendor,
            resolved_model=resolved_model,
            isolation_tier=isolation_tier,
            usage={"status": "unknown"},
            blocker_fingerprint="timeout",
            artifact_dir=str(artifact_dir),
            summary=f"CLI {driver} timed out after {timeout_seconds}s",
        )

    if proc.returncode != 0:
        return AdapterResult(
            status="failed",
            deliverable_complete=False,
            outcome_kind="blocked",
            vendor=vendor,
            resolved_model=resolved_model,
            isolation_tier=isolation_tier,
            usage={"status": "unknown"},
            blocker_fingerprint=f"cli_exit_{proc.returncode}",
            artifact_dir=str(artifact_dir),
            summary=f"CLI {driver} failed ({proc.returncode}): {stderr.strip()[:300]}",
        )

    return AdapterResult(
        status="completed",
        deliverable_complete=False,
        outcome_kind="candidate",
        vendor=vendor,
        resolved_model=resolved_model,
        isolation_tier=isolation_tier,
        usage={"status": "unknown"},
        artifact_dir=str(artifact_dir),
        summary=f"CLI {driver} finished",
        payload={"stdout": stdout},
    )

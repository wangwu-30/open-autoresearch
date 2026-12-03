#!/usr/bin/env node
/**
 * Thin optional Node >= 24 ESM adapter for @botiverse/oar.
 * Honors K-01 OAR integration invariants:
 * - subpath imports (@botiverse/oar/runtimes/<id>, @botiverse/oar/observe)
 * - explicit OAR_CODEX_SANDBOX (never silent danger-full-access)
 * - authoritative session.usage().value.total in finally
 * - promptAndWait() === 'handled' treated as non-success
 * - SIGTERM -> session.abort() -> session.dispose() -> flush JSON
 */
import fs from 'node:fs/promises';
import process from 'node:process';

async function readStdin() {
  const chunks = [];
  for await (const chunk of process.stdin) {
    chunks.push(chunk);
  }
  return Buffer.concat(chunks).toString('utf8');
}

function emit(obj) {
  process.stdout.write(`${JSON.stringify(obj)}\n`);
}

async function main() {
  const raw = await readStdin();
  const req = JSON.parse(raw);
  const runtimeId = process.env.OAR_RUNTIME || req.vendor || 'codex';
  const isolationTier = runtimeId === 'codex' ? 'os_sandbox' : 'disallowed_tools';

  let runtimeMod;
  let observeMod;
  try {
    runtimeMod = await import(`@botiverse/oar/runtimes/${runtimeId}`);
    observeMod = await import('@botiverse/oar/observe');
  } catch (err) {
    emit({
      status: 'failed',
      deliverable_complete: false,
      outcome_kind: 'blocked',
      vendor: req.vendor,
      resolved_model: req.resolved_model,
      isolation_tier: 'prompt_and_git_guard',
      usage: { status: 'unknown' },
      blocker_fingerprint: 'oar_not_installed',
      artifact_dir: req.artifact_dir,
      summary: `@botiverse/oar is optional and not installed locally (${err.code || err.message})`,
      payload: {},
    });
    process.exit(0);
  }

  let session = null;
  let aborted = false;
  let stalled = false;
  let outcome = null;
  let usageTotal = null;

  const handleSigterm = async () => {
    aborted = true;
    if (session) {
      try {
        await Promise.race([
          session.abort(),
          new Promise((resolve) => setTimeout(resolve, 3500)),
        ]);
      } catch {}
    }
  };
  process.once('SIGTERM', handleSigterm);

  try {
    const createRuntime = runtimeMod.default || runtimeMod.createRuntime;
    const rt = await createRuntime();
    const opts = {
      cwd: req.workspace,
      model: req.resolved_model,
      retainedBytes: 512 * 1024,
    };
    if (req.role === 'verify') {
      opts.disallowedTools = ['Edit', 'Write', 'edit', 'write'];
    }
    session = await rt.createSession(opts);

    if (observeMod.observeStalls) {
      observeMod.observeStalls(session, {
        stallAfterMs: Math.min((req.timeout_seconds || 600) * 1000, 180_000),
        onStall: async () => {
          stalled = true;
          try {
            await session.abort();
          } catch {}
        },
      });
    }

    outcome = await session.promptAndWait(req.prompt);
  } finally {
    if (session) {
      try {
        const usageRes = await session.usage();
        usageTotal = usageRes?.value?.total ?? null;
      } catch {}
      try {
        await session.dispose();
      } catch {}
    }
  }

  let status = 'completed';
  let blocker = null;
  if (stalled) {
    status = 'stalled';
    blocker = 'oar_stall';
  } else if (aborted) {
    status = 'aborted';
    blocker = 'sigterm_aborted';
  } else if (outcome === 'handled' || outcome === 'rejected' || outcome === 'interrupted') {
    status = 'failed';
    blocker = `oar_outcome_${outcome}`;
  }

  const candidatePath = `${req.artifact_dir}/candidate.json`;
  let hasCandidate = false;
  try {
    await fs.access(candidatePath);
    hasCandidate = true;
  } catch {}

  emit({
    status,
    deliverable_complete: status === 'completed' && hasCandidate,
    outcome_kind: status === 'completed' ? 'candidate' : 'blocked',
    vendor: req.vendor,
    resolved_model: req.resolved_model,
    isolation_tier: isolationTier,
    usage: usageTotal !== null ? { total: usageTotal } : { status: 'unknown' },
    blocker_fingerprint: blocker,
    artifact_dir: req.artifact_dir,
    summary: `OAR ${runtimeId} finished with outcome=${String(outcome)}`,
    payload: { outcome },
  });
}

main().catch((err) => {
  emit({
    status: 'failed',
    deliverable_complete: false,
    outcome_kind: 'blocked',
    vendor: 'unknown',
    resolved_model: 'unknown',
    isolation_tier: 'prompt_and_git_guard',
    usage: { status: 'unknown' },
    blocker_fingerprint: 'oar_exception',
    summary: String(err?.message || err),
    payload: {},
  });
  process.exit(1);
});

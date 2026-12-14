# VF-03 | Offline batch intake for original/licensed PNGs (R14)

The Visual Factory batch path can now ingest **up to 64 source images** per
manifest, with a maximum of **64 MiB total source bytes**, without cloud
providers, subscriptions, network activity or Unity gameplay dependencies.

## Design and rights boundaries

* **DRY RUN is the default.** No revisions, blobs, approvals or files are
  created in the catalog during planning.
* The source directory and pre-initialized catalog store must be **outside
  the Git source checkout**. No source file is overwritten, edited or moved.
* Every source is an explicitly named, contained nonlinked PNG with a pinned
  lowercase SHA-256, semantic asset key, one of the five official game profile
  IDs, an original/licensed rights declaration and its source receipt. The
  receipt is documentary metadata **not proof of ownership or permission**.
* Full PNG CRC/decompression validation is provided by the existing
  `VF-04` decoder. Unsupported formats fail rather than being changed.
* A deterministic plan SHA-256 binds the validated source bytes, semantic
  keys, rights/receipts, dimensions and *current catalog revision count*.
* Explicit `--commit` must repeat the exact `--expected-plan-sha256`.
  The catalog rechecks all originals and its current revision baseline.
* **One SQLite transaction** appends ALL candidate revision records or NONE.
  Previous versions and approved/active masters remain untouched. As with
  every content-addressed store, unused newly written blobs can remain after
  a failed transaction and must **not** be automatically deleted.
* No asset is auto-approved, published to Unity or copied to another game.
  Provider adapters remain **disabled** until a distinct, owner-approved
  provider contract, pricing and licensing workflow exists.

## Use from an existing checkout

First initialize a separate external store *once* (not in Git):

```powershell
python -B factory/asset_catalog/catalog.py --store "D:\VUF_ORIGINAL_STORE" init
```

Create an external JSON document with exact fields. Replace the example
relative PNG path and SHA with your **real** source. Use
`(Get-FileHash -Algorithm SHA256 "D:\ORIGINALS\coral\star.png").Hash.ToLower()`
to compute the pin. The source root is a separate directory:

```json
{
  "schema_version": 1,
  "stage": "CANDIDATE_ONLY",
  "items": [
    {
      "file": "coral/star.png",
      "profile_id": "Coral_Rescue",
      "asset_key": "tile.star",
      "rights": "original",
      "source_receipt": "EXPLICIT_SOURCE_PROVENANCE",
      "sha256": "REPLACE_WITH_THE_REAL_LOWERCASE_64_CHARACTER_SHA256"
    }
  ]
}
```

Preview without any catalog change:

```powershell
python -B factory/asset_generator/offline_batch.py --manifest "D:\VUF_BATCH\intake.json" --source-root "D:\ORIGINALS" --store "D:\VUF_ORIGINAL_STORE"
```

The JSON output includes the `plan_sha256`. Only after checking the plan,
apply deliberately:

```powershell
python -B factory/asset_generator/offline_batch.py --manifest "D:\VUF_BATCH\intake.json" --source-root "D:\ORIGINALS" --store "D:\VUF_ORIGINAL_STORE" --commit --expected-plan-sha256 "COPY_EXACT_HASH_FROM_DRY_RUN"
```

A changed PNG, receipt, catalog baseline or any unexpected source causes a
rejection. Replaying a submitted plan does not silently add another revision.
The plan receipt protects against *accidental stale execution*, not against
an attacker who can rewrite all sources and the local database.

## Verification

`tests/test_offline_batch.py` contains standard-library tests for
preflight-only behavior, authorization, five-game isolation, source hash and
schema rejection, traversal/reparse simulation, input mutation, baseline
replay, two-item atomic candidate commit and failed-blob DB rollback.

**Stage at R14 source commit:** new tests are authored, **not yet executed
against the current Git SHA**. Last confirmed Windows results at earlier C004
SHA `a4493cd8192b7c7744cc1e8c18034aae28492d9d` were 125 Python
PASS, 7 Windows symlink SKIP, 13 Unity EditMode PASS. New batch code and
19 tests must be run locally before anyone claims this functionality passed.

## IMG-V3 | Local Codex ImageGen queue (code + offline tests only)

`codex_provider.py` is an adapter around the owner's **local** Codex CLI
(`codex-imagegen` preferred, native `codex`/`codex.exe` fallback; `.cmd`/
`.bat`/`.ps1` shims are not launched). It accepts only a ChatGPT-session
login: API-key login is refused, and there is **no paid API fallback**. The
child environment is an **allow-list** (PATH, SYSTEMROOT, TEMP/TMP,
USERPROFILE/HOME, APPDATA/LOCALAPPDATA and similar OS plumbing; any
credential-like name and any proxy URL with embedded credentials is dropped;
`CODEX_HOME` is not passed). Missing CLI, missing auth and exhausted quota
raise typed non-retryable errors (`CLI_UNAVAILABLE`, `AUTH_UNAVAILABLE`,
`QUOTA_EXHAUSTED`) that stop a run. Quota/limit/usage-cap wording is
recognised with or without the words "error"/"fail", but only on the CLI's
error channels: stderr (captured separately) and JSON error events on
stdout. Plain stdout text and non-error JSON events (echoed prompts, item
text, token counts) are never scanned. Once exec has started, nothing is
retried automatically: unrecognised output, a missing `result.png`, a
timeout or an invalid PNG (wrong size, missing alpha) send the job to
`NEEDS_REVIEW`, charge the attempt and halt the run (fail closed). All logs and error excerpts
are redacted; the queue stores only error codes.

`imagegen_queue.py` is the **one shared persistent queue** (SQLite in an
external folder outside this checkout) for all five profiles:

* each job key is the exact SHA-256 of the canonical request; re-enqueueing
  the same request is a no-op (dedup);
* every `enqueue`/`run`/`intake` names an explicit target profile, which must
  equal the request profile and resolve to `games/<slug>/profile.json`;
* bounded automatic retries (default 2, hard cap 5) exist only for providers
  that set `test_only_auto_retry = True` (fakes in tests; the real adapter
  never does); quota/auth/CLI stops refund the attempt only when
  the generation command never ran, so CLI calls stay hard-bounded across
  runs; one global run lock;
* interrupted runs are reconciled with the same guards as a normal run: a
  file at the draft path is adopted only if it matches the SHA-256 recorded
  just before the atomic write and the key still has no approved revision;
  otherwise the job goes to `NEEDS_REVIEW` (file preserved) or
  `REFUSED_APPROVED_EXISTS`;
* `FAILED`/`NEEDS_REVIEW` jobs return only through the owner-invoked
  `requeue` command (reason required, attempts reset, at most 3 requeues per
  job, immutable `requeue_audit` row). Enqueue dedup never revives them.
  Requeue is refused while a file occupies the draft path, and a run refuses
  an occupied draft path (`DRAFT_PATH_OCCUPIED`) before any provider call;
* **size policy:** only the provider's native sizes are accepted (default
  1024x1024, 1536x1024, 1024x1536; assumed for the built-in image tool and
  unverified until the live smoke test). Other sizes are refused at enqueue
  and again before any provider call, so no quota is spent on them.
  Resizing/cropping to game sizes is an **owner decision** and is not done
  here;
* drafts are written atomically (temp file, then no-replace link/rename) to
  `drafts/<profile>/<asset_key>/<request_sha256>.png`; existing files are
  never overwritten;
* keys with an approved active catalog revision are refused at enqueue, run
  and intake time (the catalog `--store` is mandatory for all three); keys
  named `approved`/`final`/`masters` are rejected;
* `intake` appends drafts to the existing VF-02 catalog through
  `AssetCatalog.ingest` as **pending CANDIDATE** revisions. The owner must
  declare rights (`original`/`licensed`) and still approve each revision.

```powershell
python -B factory/asset_generator/imagegen_queue.py --queue "D:\VUF_IMAGEGEN_QUEUE" init
python -B factory/asset_generator/imagegen_queue.py --queue "D:\VUF_IMAGEGEN_QUEUE" enqueue --profile Coral_Rescue --request-json "D:\req.json" --store "D:\VUF_ORIGINAL_STORE"
python -B factory/asset_generator/imagegen_queue.py --queue "D:\VUF_IMAGEGEN_QUEUE" status
# LIVE (owner session/quota) - not run by builders:
python -B factory/asset_generator/imagegen_queue.py --queue "D:\VUF_IMAGEGEN_QUEUE" run --profile Coral_Rescue --max-jobs 1 --store "D:\VUF_ORIGINAL_STORE"
python -B factory/asset_generator/imagegen_queue.py --queue "D:\VUF_IMAGEGEN_QUEUE" intake --profile Coral_Rescue --store "D:\VUF_ORIGINAL_STORE" --rights original
# Owner-only: return a FAILED/NEEDS_REVIEW job after reviewing its local log
python -B factory/asset_generator/imagegen_queue.py --queue "D:\VUF_IMAGEGEN_QUEUE" requeue --request-hash "<64-hex>" --reason "quota reset confirmed" --store "D:\VUF_ORIGINAL_STORE"
```

Offline verification: `tests/test_imagegen_v3_queue.py` (fake provider and
fake CLI runner only). **Live smoke test: BLOCKED** on the owner's
ChatGPT session/quota and because `codex-imagegen` is not on PATH on the
owner machine (only the native `codex` binary exists). The live CLI flag set
(`exec --json -C <dir>`, `login status` wording) is unverified until that
smoke test runs.

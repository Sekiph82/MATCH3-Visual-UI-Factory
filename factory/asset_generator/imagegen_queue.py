"""IMG-V3-01/02: one shared persistent ImageGen queue and catalog intake bridge.

* ONE SQLite queue per external queue root (outside the Git checkout) shared by
  all five game profiles. Every job is keyed by the exact SHA-256 of its
  canonical request, so re-enqueueing the same request is idempotent.
* Explicit project routing: every enqueue/run/intake call names its target
  profile, which must equal the request's profile and resolve to one of the
  five ``games/<slug>/profile.json`` adapters. Anything else is rejected.
* Bounded retries (default 2 attempts, hard cap 5). Missing CLI, missing auth
  and exhausted quota are non-retryable: the run stops and the job stays
  PENDING. The attempt is refunded only when the generation command never ran
  (``ProviderError.attempt_consumed``), so CLI calls per job stay hard-bounded.
* Outputs are written atomically (temp file in the same folder, then a
  no-replace link/rename). Existing files are never overwritten.
* Unrecognised or ambiguous provider outcomes after exec started, including an
  invalid PNG (wrong size, missing alpha), park the job in NEEDS_REVIEW and
  halt the run (fail closed). Automatic retry exists only for providers that
  set ``test_only_auto_retry = True`` (fakes in tests); the real adapter never
  does. An occupied draft path is refused before any provider call. FAILED/NEEDS_REVIEW jobs
  come back only through the owner-invoked ``requeue`` (capped, audited);
  enqueue dedup never revives them.
* Size policy: only provider-native sizes are accepted (default
  ``CODEX_NATIVE_SIZES``); other sizes are refused at enqueue and again before
  any provider call. Resizing is an owner decision, not done here.
* A global non-blocking run lock allows one runner at a time; an interrupted
  run is reconciled on the next run. A file at the draft path is adopted only
  if its SHA-256 equals the hash recorded just before the atomic write and the
  key still has no approved revision; anything else goes to NEEDS_REVIEW.
* The intake bridge appends PENDING candidate revisions to the existing VF-02
  SHA-256 catalog via ``AssetCatalog.ingest``. It never approves, never
  activates and refuses keys that already have an approved active revision.

Python 3.11+ standard library only. No network or paid API in this module.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import sqlite3
import sys
import tempfile
from contextlib import closing
from dataclasses import dataclass, asdict, fields
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from factory.asset_catalog.catalog import (  # noqa: E402
    AssetCatalog, CatalogError, PROFILES, required_text,
)
from factory.asset_generator.providers import VisualRequest  # noqa: E402
from factory.asset_generator.codex_provider import (  # noqa: E402
    CODEX_NATIVE_SIZES, ProviderError, ProviderOutputError, redact,
)
from factory.image_processor.png_pipeline import decode_png, ImageError  # noqa: E402

SCHEMA_VERSION = 1
DEFAULT_MAX_ATTEMPTS = 2
HARD_MAX_ATTEMPTS = 5
MAX_PROMPT_CHARS = 4000
MAX_JOBS_PER_RUN = 100
MAX_REQUEUES_PER_JOB = 3
MAX_REASON_CHARS = 500
REQUEUEABLE = ("FAILED", "NEEDS_REVIEW")
ROUTES = {
    "Coral_Rescue": "coral_rescue",
    "Garage_Legends": "garage_legends",
    "Dino_Islands": "dino_islands",
    "The_Fractured_Realms": "the_fractured_realms",
    "Wonder_Pop": "wonder_pop",
}
FORBIDDEN_OUTPUT_PARTS = frozenset(("approved", "final", "masters", ".git"))
STATUSES = ("PENDING", "RUNNING", "GENERATED", "INTAKEN", "FAILED",
            "NEEDS_REVIEW", "REFUSED_APPROVED_EXISTS")
QUEUE_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
 request_hash TEXT PRIMARY KEY CHECK(length(request_hash)=64),
 profile TEXT NOT NULL,
 asset_key TEXT NOT NULL,
 request_json TEXT NOT NULL,
 status TEXT NOT NULL,
 attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts >= 0),
 max_attempts INTEGER NOT NULL CHECK(max_attempts BETWEEN 1 AND 5),
 last_error TEXT,
 output_relpath TEXT,
 output_sha256 TEXT,
 catalog_revision_id INTEGER,
 created_utc TEXT NOT NULL,
 updated_utc TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS jobs_profile_status ON jobs(profile, status, created_utc);
CREATE TABLE IF NOT EXISTS requeue_audit (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 request_hash TEXT NOT NULL REFERENCES jobs(request_hash),
 from_status TEXT NOT NULL,
 prior_attempts INTEGER NOT NULL,
 prior_last_error TEXT,
 new_max_attempts INTEGER NOT NULL,
 actor TEXT NOT NULL,
 reason TEXT NOT NULL,
 created_utc TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS freeze_requeue_audit_update
 BEFORE UPDATE ON requeue_audit BEGIN SELECT RAISE(ABORT, 'immutable audit'); END;
CREATE TRIGGER IF NOT EXISTS freeze_requeue_audit_delete
 BEFORE DELETE ON requeue_audit BEGIN SELECT RAISE(ABORT, 'immutable audit'); END;
"""


class QueueError(ValueError):
    code = "QUEUE_ERROR"


class RoutingError(QueueError):
    code = "ROUTING_REJECTED"


class ApprovedAssetError(QueueError):
    code = "APPROVED_ASSET_PROTECTED"


class QueueBusyError(QueueError):
    code = "QUEUE_BUSY"


class SizePolicyError(QueueError):
    code = "SIZE_NOT_NATIVE"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def load_route(profile_id: str) -> dict:
    """Resolve an explicit target to one of the five checked-in profile adapters."""
    if not isinstance(profile_id, str) or profile_id not in ROUTES or profile_id not in PROFILES:
        raise RoutingError("unknown or non-Match3 target profile: " + repr(profile_id)[:80])
    path = ROOT / "games" / ROUTES[profile_id] / "profile.json"
    try:
        profile = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RoutingError("profile adapter unreadable for " + profile_id) from exc
    if profile.get("profile_id") != profile_id:
        raise RoutingError("profile adapter identity mismatch for " + profile_id)
    return {"profile_id": profile_id, "slug": ROUTES[profile_id],
            "production_export_enabled": bool(profile.get("production_export_enabled"))}


@dataclass(frozen=True)
class GenerationRequest:
    profile_id: str
    asset_key: str
    style_version: str
    width: int
    height: int
    prompt: str
    require_alpha: bool = False

    def validate(self) -> "GenerationRequest":
        for name in ("width", "height"):
            if type(getattr(self, name)) is not int:
                raise QueueError(name + " must be an integer")
        if type(self.require_alpha) is not bool:
            raise QueueError("require_alpha must be boolean")
        if not isinstance(self.prompt, str) or len(self.prompt) > MAX_PROMPT_CHARS:
            raise QueueError("prompt required (max %d characters)" % MAX_PROMPT_CHARS)
        if self.profile_id not in ROUTES:
            raise RoutingError("unknown game profile")
        if isinstance(self.asset_key, str) and self.asset_key.lower() in FORBIDDEN_OUTPUT_PARTS:
            raise QueueError("asset key collides with a reserved approved/final folder name")
        try:
            VisualRequest(self.profile_id, self.asset_key, self.style_version,
                          self.width, self.height, self.prompt).validate()
        except CatalogError as exc:
            raise QueueError(str(exc)) from exc
        return self

    def canonical(self) -> dict:
        return {"schema_version": SCHEMA_VERSION, **asdict(self)}

    def request_hash(self) -> str:
        blob = json.dumps(self.canonical(), sort_keys=True, ensure_ascii=True,
                          separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(blob).hexdigest()

    @classmethod
    def from_dict(cls, data: dict) -> "GenerationRequest":
        if not isinstance(data, dict):
            raise QueueError("request must be a JSON object")
        names = {f.name for f in fields(cls)}
        payload = dict(data)
        payload.pop("schema_version", None)
        if not set(payload) <= names or not {
                "profile_id", "asset_key", "style_version", "width", "height",
                "prompt"} <= set(payload):
            raise QueueError("request has missing/unknown fields")
        if data.get("schema_version", SCHEMA_VERSION) != SCHEMA_VERSION:
            raise QueueError("unsupported request schema version")
        return cls(**payload).validate()


def png_has_alpha(rgba: bytes) -> bool:
    return any(rgba[i] != 255 for i in range(3, len(rgba), 4))


def atomic_write_new(dest: Path, data: bytes) -> str:
    """Write bytes to ``dest`` via temp+link/rename. Never replaces an existing file.

    Returns "WRITTEN" or "EXISTS_IDENTICAL". Raises QueueError when a different
    file already occupies the path.
    """
    dest = Path(dest)
    digest = hashlib.sha256(data).hexdigest()
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.is_symlink():
        raise QueueError("refusing linked output path")
    if dest.exists():
        if dest.is_file() and hashlib.sha256(dest.read_bytes()).hexdigest() == digest:
            return "EXISTS_IDENTICAL"
        raise QueueError("refusing to overwrite existing output " + dest.name)
    handle, temp_name = tempfile.mkstemp(prefix=".tmp-", suffix=".part", dir=dest.parent)
    temp = Path(temp_name)
    try:
        with os.fdopen(handle, "wb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        try:
            os.link(temp, dest)  # fails if dest exists on every platform
        except FileExistsError:
            raise QueueError("refusing to overwrite existing output " + dest.name) from None
        except (OSError, NotImplementedError):
            if os.name != "nt":
                raise
            try:
                os.rename(temp, dest)  # Windows rename never replaces an existing file
            except FileExistsError:
                raise QueueError("refusing to overwrite existing output " + dest.name) from None
    finally:
        if temp.exists():
            temp.unlink()
    if hashlib.sha256(dest.read_bytes()).hexdigest() != digest:
        raise QueueError("output verification failed after atomic write")
    return "WRITTEN"


def _require_catalog(catalog) -> None:
    """The approved-asset guard is mandatory: no catalog, no enqueue/run/intake."""
    if not isinstance(catalog, AssetCatalog):
        raise QueueError("an initialized asset catalog is required (approved-asset guard)")


def _approved_active(catalog: AssetCatalog, profile: str, key: str):
    _require_catalog(catalog)
    return catalog.history(profile, key)["active_revision_id"]


def _size_policy(sizes) -> frozenset:
    try:
        policy = frozenset((int(w), int(h)) for w, h in sizes)
    except (TypeError, ValueError):
        raise QueueError("allowed_sizes must be (width, height) pairs") from None
    if not policy or any(w <= 0 or h <= 0 or w > 8192 or h > 8192 for w, h in policy):
        raise QueueError("allowed_sizes must be a non-empty set of valid sizes")
    return policy


class ImageGenQueue:
    def __init__(self, root: Path, *, allowed_sizes=CODEX_NATIVE_SIZES):
        self.allowed_sizes = _size_policy(allowed_sizes)
        self._schema_checked = False
        self.root = Path(root)
        self.db_path = self.root / "imagegen_queue.sqlite3"
        self.drafts = self.root / "drafts"
        self.logs = self.root / "logs"
        self.lock_path = self.root / "run.lock"

    # -- storage ---------------------------------------------------------
    def _check_root(self):
        if self.root.is_symlink() or self.db_path.is_symlink():
            raise QueueError("queue root/database must not be a symlink")
        if self.root.resolve().is_relative_to(ROOT):
            raise QueueError("queue root must be outside the Git source checkout")

    def init(self) -> "ImageGenQueue":
        self._check_root()
        self.root.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(str(self.db_path))) as con:
            con.executescript(QUEUE_SCHEMA)
        return self

    def _connect(self):
        self._check_root()
        if not self.db_path.is_file():
            raise QueueError("queue missing: run init first")
        con = sqlite3.connect(str(self.db_path), timeout=10)
        con.row_factory = sqlite3.Row
        if not self._schema_checked:  # adds new tables to queues made by older code
            con.executescript(QUEUE_SCHEMA)
            self._schema_checked = True
        return con

    def check_size(self, request: GenerationRequest, provider=None) -> None:
        size = (request.width, request.height)
        if size not in self.allowed_sizes:
            raise SizePolicyError("size %dx%d is not in the queue's native-size policy %s; "
                                  "resizing is an owner decision"
                                  % (size[0], size[1], sorted(self.allowed_sizes)))
        native = getattr(provider, "native_sizes", None)
        if native is not None and size not in native:
            raise SizePolicyError("size %dx%d is not native for provider %s"
                                  % (size[0], size[1], getattr(provider, "provider_id", "?")))

    def output_path(self, profile: str, asset_key: str, request_hash: str) -> Path:
        path = self.drafts / profile / asset_key / (request_hash + ".png")
        if FORBIDDEN_OUTPUT_PARTS & {p.lower() for p in path.relative_to(self.root).parts}:
            raise QueueError("draft output path collides with an approved/final folder")
        return path

    @contextlib.contextmanager
    def run_lock(self):
        self._check_root()
        if not self.db_path.is_file():
            raise QueueError("queue missing: run init first")
        handle = open(self.lock_path, "a+b")
        try:
            handle.seek(0, 2)
            if handle.tell() == 0:
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            try:
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise QueueBusyError("another ImageGen run holds the shared queue lock") from None
            try:
                yield
            finally:
                handle.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle, fcntl.LOCK_UN)
        finally:
            handle.close()

    def _update(self, request_hash: str, **values):
        values["updated_utc"] = _now()
        cols = ", ".join(k + "=?" for k in values)
        with closing(self._connect()) as con, con:
            con.execute("UPDATE jobs SET " + cols + " WHERE request_hash=?",
                        (*values.values(), request_hash))

    def _load(self, row) -> GenerationRequest:
        try:
            request = GenerationRequest.from_dict(json.loads(row["request_json"]))
        except (ValueError, TypeError) as exc:
            if isinstance(exc, QueueError):
                raise
            raise QueueError("queued request JSON is corrupt") from None
        if request.request_hash() != row["request_hash"] or request.profile_id != row["profile"]:
            raise RoutingError("queued job integrity/routing mismatch")
        return request

    def get(self, request_hash: str) -> dict | None:
        with closing(self._connect()) as con:
            row = con.execute("SELECT * FROM jobs WHERE request_hash=?",
                              (request_hash,)).fetchone()
        return dict(row) if row else None

    # -- enqueue ---------------------------------------------------------
    def enqueue(self, request: GenerationRequest, *, route_profile: str,
                catalog: AssetCatalog,
                max_attempts: int = DEFAULT_MAX_ATTEMPTS) -> dict:
        load_route(route_profile)
        _require_catalog(catalog)
        request.validate()
        if request.profile_id != route_profile:
            raise RoutingError("request profile %s does not match explicit route %s"
                               % (request.profile_id, route_profile))
        if type(max_attempts) is not int or not 1 <= max_attempts <= HARD_MAX_ATTEMPTS:
            raise QueueError("max_attempts must be 1..%d" % HARD_MAX_ATTEMPTS)
        self.check_size(request)
        if _approved_active(catalog, request.profile_id, request.asset_key) is not None:
            raise ApprovedAssetError("asset %s/%s already has an approved active revision; "
                                     "owner must choose a new key or replacement workflow"
                                     % (request.profile_id, request.asset_key))
        digest = request.request_hash()
        stamp = _now()
        with closing(self._connect()) as con, con:
            con.execute("BEGIN IMMEDIATE")
            existing = con.execute("SELECT status FROM jobs WHERE request_hash=?",
                                   (digest,)).fetchone()
            if existing:
                return {"request_hash": digest, "status": existing["status"],
                        "deduplicated": True}
            con.execute(
                """INSERT INTO jobs (request_hash, profile, asset_key, request_json, status,
                attempts, max_attempts, created_utc, updated_utc)
                VALUES (?,?,?,?, 'PENDING', 0, ?, ?, ?)""",
                (digest, request.profile_id, request.asset_key,
                 json.dumps(request.canonical(), sort_keys=True), max_attempts, stamp, stamp))
        return {"request_hash": digest, "status": "PENDING", "deduplicated": False}

    # -- run -------------------------------------------------------------
    def _validated_png(self, request: GenerationRequest, data: bytes) -> bytes:
        if not isinstance(data, bytes):
            raise ProviderOutputError("provider returned no PNG bytes")
        try:
            width, height, rgba = decode_png(data)
        except ImageError as exc:
            raise ProviderOutputError("provider output is not a valid PNG: " + str(exc)) from None
        if (width, height) != (request.width, request.height):
            raise ProviderOutputError("provider PNG is %dx%d, expected %dx%d"
                                      % (width, height, request.width, request.height))
        if request.require_alpha and not png_has_alpha(rgba):
            raise ProviderOutputError("transparency required but PNG is fully opaque")
        return data

    def _reconcile_interrupted(self, catalog: AssetCatalog) -> list[dict]:
        """Resolve RUNNING rows left by a crashed/interrupted run (lock is held).

        Applies the same guards as a normal run before adopting anything: the
        file must be exactly the bytes this queue recorded before its atomic
        write (otherwise it is foreign) and the key must not have an approved
        catalog revision.
        """
        outcomes = []
        with closing(self._connect()) as con:
            rows = con.execute("SELECT * FROM jobs WHERE status='RUNNING'").fetchall()
        for row in rows:
            digest = row["request_hash"]

            def resolve(resolution, **values):
                self._update(digest, **values)
                outcomes.append({"request_hash": digest, "resolution": resolution})
            try:
                request = self._load(row)
                path = self.output_path(request.profile_id, request.asset_key, digest)
            except QueueError as exc:
                resolve("FAILED", status="FAILED", last_error=exc.code)
                continue
            if path.exists() or path.is_symlink():
                expected = row["output_sha256"]
                data = path.read_bytes() if path.is_file() and not path.is_symlink() else None
                ours = (data is not None and expected is not None
                        and hashlib.sha256(data).hexdigest() == expected)
                if ours:
                    try:
                        self._validated_png(request, data)
                    except ProviderError:
                        ours = False
                if not ours:
                    resolve("NEEDS_REVIEW", status="NEEDS_REVIEW",
                            last_error="FOREIGN_OR_UNVERIFIED_DRAFT_OUTPUT")
                elif _approved_active(catalog, request.profile_id, request.asset_key) is not None:
                    resolve("REFUSED_APPROVED_EXISTS", status="REFUSED_APPROVED_EXISTS",
                            last_error=ApprovedAssetError.code)
                else:
                    resolve("ADOPTED_OUTPUT", status="GENERATED", last_error=None,
                            output_relpath=path.relative_to(self.root).as_posix())
            elif row["attempts"] >= row["max_attempts"]:
                resolve("FAILED", status="FAILED", last_error="INTERRUPTED_ATTEMPTS_EXHAUSTED",
                        output_relpath=None, output_sha256=None)
            else:
                resolve("REQUEUED", status="PENDING", last_error="INTERRUPTED_REQUEUED",
                        output_relpath=None, output_sha256=None)
        return outcomes

    def run(self, provider, *, route_profile: str, catalog: AssetCatalog,
            max_jobs: int = 10) -> dict:
        """Process PENDING jobs for exactly one explicitly routed profile."""
        load_route(route_profile)
        _require_catalog(catalog)
        if type(max_jobs) is not int or not 1 <= max_jobs <= MAX_JOBS_PER_RUN:
            raise QueueError("max_jobs must be 1..%d" % MAX_JOBS_PER_RUN)
        summary = {"profile": route_profile, "generated": 0, "failed": 0, "requeued": 0,
                   "needs_review": 0, "refused_approved": 0, "refused_size": 0,
                   "provider_calls": 0, "reconciled": [], "stopped_reason": None}
        with self.run_lock():
            summary["reconciled"] = self._reconcile_interrupted(catalog)
            try:
                provider.preflight()
            except ProviderError as exc:
                summary["stopped_reason"] = exc.code
                return summary
            with closing(self._connect()) as con:
                rows = con.execute(
                    """SELECT * FROM jobs WHERE profile=? AND status='PENDING'
                    ORDER BY created_utc, request_hash LIMIT ?""",
                    (route_profile, max_jobs)).fetchall()
            for row in rows:
                stop = self._process(provider, row, catalog, summary)
                if stop:
                    summary["stopped_reason"] = stop
                    break
        return summary

    def _process(self, provider, row, catalog, summary) -> str | None:
        digest = row["request_hash"]
        try:
            request = self._load(row)
        except QueueError as exc:
            self._update(digest, status="FAILED", last_error=exc.code)
            summary["failed"] += 1
            return None
        try:
            self.check_size(request, provider)
        except SizePolicyError as exc:
            self._update(digest, status="FAILED", last_error=exc.code)
            summary["refused_size"] += 1
            return None
        if _approved_active(catalog, request.profile_id, request.asset_key) is not None:
            self._update(digest, status="REFUSED_APPROVED_EXISTS", last_error=ApprovedAssetError.code)
            summary["refused_approved"] += 1
            return None
        try:
            path = self.output_path(request.profile_id, request.asset_key, digest)
        except QueueError as exc:
            self._update(digest, status="FAILED", last_error=exc.code)
            summary["failed"] += 1
            return None
        if path.exists() or path.is_symlink():
            # Refuse up front: the write would fail after spending quota.
            self._update(digest, status="NEEDS_REVIEW", last_error="DRAFT_PATH_OCCUPIED")
            summary["needs_review"] += 1
            return None
        auto_retry = getattr(provider, "test_only_auto_retry", False) is True
        attempts = row["attempts"]
        while attempts < row["max_attempts"]:
            attempts += 1
            self._update(digest, status="RUNNING", attempts=attempts)
            summary["provider_calls"] += 1
            try:
                data = self._validated_png(request, provider.generate(request, digest))
            except ProviderError as exc:
                if exc.retryable and not auto_retry:
                    # Real providers never auto-retry: an invalid PNG (wrong size,
                    # no alpha) or other retryable outcome already spent quota.
                    self._update(digest, status="NEEDS_REVIEW", attempts=attempts,
                                 last_error=exc.code)
                    summary["needs_review"] += 1
                    return exc.code
                if exc.needs_review:
                    # Exec started, outcome unrecognised: park for owner review, halt.
                    self._update(digest, status="NEEDS_REVIEW",
                                 attempts=attempts if exc.attempt_consumed else attempts - 1,
                                 last_error=exc.code)
                    summary["needs_review"] += 1
                    return exc.code
                if not exc.retryable:
                    # Provider unavailable: stop safely. The attempt is refunded only
                    # when the generation command never ran (hard bound on CLI calls).
                    charged = attempts if exc.attempt_consumed else attempts - 1
                    if charged >= row["max_attempts"]:
                        self._update(digest, status="FAILED", attempts=charged,
                                     last_error=exc.code)
                        summary["failed"] += 1
                    else:
                        self._update(digest, status="PENDING", attempts=charged,
                                     last_error=exc.code)
                        summary["requeued"] += 1
                    return exc.code
                # Test/fake providers only (explicit test_only_auto_retry flag).
                self._update(digest, status="PENDING", last_error=exc.code)
                continue
            # Record the exact bytes before writing, so recovery can tell our
            # completed write apart from a foreign file at the same path.
            self._update(digest, output_relpath=path.relative_to(self.root).as_posix(),
                         output_sha256=hashlib.sha256(data).hexdigest())
            try:
                atomic_write_new(path, data)
            except QueueError as exc:
                self._update(digest, status="FAILED", last_error=exc.code,
                             output_relpath=None, output_sha256=None)
                summary["failed"] += 1
                return None
            self._mark_generated(digest, path, data)
            summary["generated"] += 1
            return None
        self._update(digest, status="FAILED")
        summary["failed"] += 1
        return None

    def _mark_generated(self, digest: str, path: Path, data: bytes):
        self._update(digest, status="GENERATED", last_error=None,
                     output_relpath=path.relative_to(self.root).as_posix(),
                     output_sha256=hashlib.sha256(data).hexdigest())

    # -- owner requeue ---------------------------------------------------
    def requeue(self, request_hash: str, *, reason: str, catalog: AssetCatalog,
                actor: str = "owner", max_attempts: int | None = None) -> dict:
        """Owner-invoked return of a FAILED/NEEDS_REVIEW job to PENDING.

        Resets attempts to 0 (max_attempts capped at HARD_MAX_ATTEMPTS), allows at
        most MAX_REQUEUES_PER_JOB requeues per job and appends an immutable
        audit row. Approved-asset and size guards are re-checked.
        """
        _require_catalog(catalog)
        if not isinstance(reason, str) or not 3 <= len(reason.strip()) <= MAX_REASON_CHARS:
            raise QueueError("requeue reason required (3..%d characters)" % MAX_REASON_CHARS)
        if not isinstance(actor, str) or not re.fullmatch(r"[A-Za-z0-9_.@-]{1,64}", actor):
            raise QueueError("requeue actor must be a short identifier")
        if max_attempts is not None and (type(max_attempts) is not int
                                         or not 1 <= max_attempts <= HARD_MAX_ATTEMPTS):
            raise QueueError("max_attempts must be 1..%d" % HARD_MAX_ATTEMPTS)
        with self.run_lock():
            row = self.get(request_hash) if isinstance(request_hash, str) else None
            if row is None:
                raise QueueError("unknown queued job")
            if row["status"] not in REQUEUEABLE:
                raise QueueError("only FAILED or NEEDS_REVIEW jobs can be requeued (status %s)"
                                 % row["status"])
            request = self._load(row)
            self.check_size(request)
            if _approved_active(catalog, request.profile_id, request.asset_key) is not None:
                raise ApprovedAssetError("asset already has an approved active revision")
            path = self.output_path(request.profile_id, request.asset_key, request_hash)
            if path.exists() or path.is_symlink():
                raise QueueError("draft output path is occupied (foreign or unverified file); "
                                 "owner must move it aside before requeue")
            new_max = row["max_attempts"] if max_attempts is None else max_attempts
            stamp = _now()
            with closing(self._connect()) as con, con:
                con.execute("BEGIN IMMEDIATE")
                current = con.execute("SELECT status FROM jobs WHERE request_hash=?",
                                      (request_hash,)).fetchone()
                if current["status"] != row["status"]:
                    raise QueueError("job changed concurrently; retry requeue")
                used = con.execute("SELECT COUNT(*) FROM requeue_audit WHERE request_hash=?",
                                   (request_hash,)).fetchone()[0]
                if used >= MAX_REQUEUES_PER_JOB:
                    raise QueueError("requeue cap (%d) reached for this job; change the request"
                                     % MAX_REQUEUES_PER_JOB)
                con.execute(
                    """INSERT INTO requeue_audit (request_hash, from_status, prior_attempts,
                    prior_last_error, new_max_attempts, actor, reason, created_utc)
                    VALUES (?,?,?,?,?,?,?,?)""",
                    (request_hash, row["status"], row["attempts"], row["last_error"], new_max,
                     actor, redact(reason.strip()), stamp))
                con.execute(
                    """UPDATE jobs SET status='PENDING', attempts=0, max_attempts=?,
                    last_error='OWNER_REQUEUED', output_relpath=NULL, output_sha256=NULL,
                    updated_utc=? WHERE request_hash=?""", (new_max, stamp, request_hash))
        return {"request_hash": request_hash, "status": "PENDING", "from_status": row["status"],
                "requeues_used": used + 1, "requeues_left": MAX_REQUEUES_PER_JOB - used - 1}

    def requeue_audit(self, request_hash: str) -> list[dict]:
        with closing(self._connect()) as con:
            rows = con.execute("SELECT * FROM requeue_audit WHERE request_hash=? ORDER BY id",
                               (request_hash,)).fetchall()
        return [dict(r) for r in rows]

    # -- intake bridge ---------------------------------------------------
    def intake(self, catalog: AssetCatalog, *, route_profile: str, rights: str,
               provider_id: str = "codex_cli_chatgpt") -> list[dict]:
        """Append GENERATED drafts as PENDING catalog candidates (never approved)."""
        load_route(route_profile)
        _require_catalog(catalog)
        if rights not in ("original", "licensed"):
            raise QueueError("owner must declare rights as original or licensed")
        results = []
        with self.run_lock():
            with closing(self._connect()) as con:
                rows = con.execute(
                    "SELECT * FROM jobs WHERE profile=? AND status='GENERATED' ORDER BY created_utc",
                    (route_profile,)).fetchall()
            for row in rows:
                results.append(self._intake_one(catalog, row, rights, provider_id))
        return results

    def _intake_one(self, catalog, row, rights, provider_id) -> dict:
        digest = row["request_hash"]
        try:
            request = self._load(row)
            path = self.output_path(request.profile_id, request.asset_key, digest)
        except QueueError as exc:
            self._update(digest, status="FAILED", last_error=exc.code)
            return {"request_hash": digest, "status": "FAILED"}
        if (row["output_relpath"] != path.relative_to(self.root).as_posix()
                or not path.is_file() or path.is_symlink()
                or hashlib.sha256(path.read_bytes()).hexdigest() != row["output_sha256"]):
            self._update(digest, status="FAILED", last_error="DRAFT_OUTPUT_MODIFIED_OR_MISSING")
            return {"request_hash": digest, "status": "FAILED"}
        history = catalog.history(request.profile_id, request.asset_key)
        if history["active_revision_id"] is not None:
            self._update(digest, status="REFUSED_APPROVED_EXISTS",
                         last_error=ApprovedAssetError.code)
            return {"request_hash": digest, "status": "REFUSED_APPROVED_EXISTS"}
        # Crash-resume idempotency: identical bytes already appended for this key.
        prior = [r for r in history["revisions"] if r["sha256"] == row["output_sha256"]]
        if prior:
            revision_id = prior[0]["id"]
        else:
            receipt = required_text(
                "codex-imagegen draft | request_sha256:%s | provider:%s | style:%s | "
                "AI_GENERATED_PENDING_OWNER_RIGHTS_AND_ART_APPROVAL"
                % (digest, provider_id, request.style_version), "source receipt")
            revision_id = catalog.ingest(path, request.profile_id, request.asset_key,
                                         rights, receipt)["revision_id"]
        self._update(digest, status="INTAKEN", catalog_revision_id=revision_id)
        return {"request_hash": digest, "status": "INTAKEN",
                "catalog_revision_id": revision_id, "catalog_stage": "CANDIDATE",
                "owner_approval": "REQUIRED"}

    # -- reporting -------------------------------------------------------
    def summary(self) -> dict:
        with closing(self._connect()) as con:
            rows = con.execute(
                "SELECT profile, status, COUNT(*) AS n FROM jobs GROUP BY profile, status"
            ).fetchall()
        counts = {p: {s: 0 for s in STATUSES} for p in sorted(ROUTES)}
        for row in rows:
            counts.setdefault(row["profile"], {s: 0 for s in STATUSES})[row["status"]] = row["n"]
        text = "; ".join(
            "%s: %s" % (p, ", ".join("%s=%d" % (s, n) for s, n in c.items() if n))
            for p, c in counts.items() if any(c.values())) or "queue empty"
        return {"schema_version": SCHEMA_VERSION, "counts": counts,
                "text": redact(text), "stage": "DRAFTS_PENDING_OWNER_APPROVAL"}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--queue", type=Path, required=True)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init")
    sub.add_parser("status")
    enq = sub.add_parser("enqueue")
    enq.add_argument("--profile", required=True)
    enq.add_argument("--request-json", type=Path, required=True)
    enq.add_argument("--store", type=Path, required=True)
    run = sub.add_parser("run", help="LIVE: invokes the owner's local Codex CLI")
    run.add_argument("--profile", required=True)
    run.add_argument("--max-jobs", type=int, default=1)
    run.add_argument("--store", type=Path, required=True)
    run.add_argument("--codex-cli")
    req = sub.add_parser("requeue", help="owner-invoked requeue of a FAILED/NEEDS_REVIEW job")
    req.add_argument("--request-hash", required=True)
    req.add_argument("--reason", required=True)
    req.add_argument("--store", type=Path, required=True)
    req.add_argument("--actor", default="owner")
    intake = sub.add_parser("intake")
    intake.add_argument("--profile", required=True)
    intake.add_argument("--store", type=Path, required=True)
    intake.add_argument("--rights", choices=("original", "licensed"), required=True)
    args = parser.parse_args(argv)
    queue = ImageGenQueue(args.queue)
    try:
        if args.command == "init":
            queue.init()
            result = {"initialized": str(queue.db_path)}
        elif args.command == "status":
            result = queue.summary()
        elif args.command == "enqueue":
            data = json.loads(args.request_json.read_text(encoding="utf-8"))
            catalog = AssetCatalog(args.store)
            result = queue.enqueue(GenerationRequest.from_dict(data),
                                   route_profile=args.profile, catalog=catalog)
        elif args.command == "run":
            from factory.asset_generator.codex_provider import CodexCliProvider
            provider = CodexCliProvider(args.codex_cli, log_dir=queue.logs)
            catalog = AssetCatalog(args.store)
            result = queue.run(provider, route_profile=args.profile,
                               max_jobs=args.max_jobs, catalog=catalog)
        elif args.command == "requeue":
            result = queue.requeue(args.request_hash, reason=args.reason,
                                   catalog=AssetCatalog(args.store), actor=args.actor)
        else:
            result = queue.intake(AssetCatalog(args.store), route_profile=args.profile,
                                  rights=args.rights)
        print(json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2))
        return 0
    except (QueueError, CatalogError, ProviderError, OSError, ValueError) as exc:
        print("VUF_IMAGEGEN_REJECTED: " + redact(str(exc)), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

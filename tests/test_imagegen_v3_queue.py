"""IMG-V3-01/02/03 (offline part): ImageGen queue, Codex adapter and intake bridge.

Every test uses a FAKE provider or an injected fake CLI runner. No live Codex,
ImageGen, network or paid API call is made. The live smoke test stays BLOCKED.
"""
import hashlib
import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from factory.asset_catalog.catalog import AssetCatalog  # noqa: E402
from factory.asset_generator import codex_provider as cp  # noqa: E402
from factory.asset_generator.codex_provider import (  # noqa: E402
    CODEX_NATIVE_SIZES, AuthUnavailableError, CliUnavailableError, CodexCliProvider,
    ProviderReviewRequiredError, ProviderTransientError, QuotaExhaustedError, RunResult,
    SizeNotNativeError, redact,
)
from factory.asset_generator.imagegen_queue import (  # noqa: E402
    MAX_REQUEUES_PER_JOB, ApprovedAssetError, GenerationRequest, ImageGenQueue,
    QueueBusyError, QueueError, ROUTES, RoutingError, SizePolicyError, atomic_write_new,
    load_route,
)
from factory.image_processor.png_pipeline import encode_png  # noqa: E402

FIVE = ("Coral_Rescue", "Garage_Legends", "Dino_Islands", "The_Fractured_Realms", "Wonder_Pop")
SECRET = "sk-THISISAFAKETESTSECRET0123456789"
# Small test-only size policy keeps the pure-Python PNG codec fast; the default
# (native Codex sizes) policy is exercised explicitly in SizePolicyTests.
TEST_SIZES = frozenset({(4, 4)})


def png(width=4, height=4, alpha=255, red=40):
    return encode_png(width, height, bytes((red, 120, 200, alpha)) * (width * height))


def req(profile="Coral_Rescue", key="tile.shell", prompt="ocean shell tile", **kw):
    values = dict(style_version="0.1.0", width=4, height=4)
    values.update(kw)
    return GenerationRequest(profile, key, values["style_version"], values["width"],
                             values["height"], prompt, values.get("require_alpha", False))


class FakeProvider:
    """Scripted provider: each script item is bytes, an exception, or a callable."""
    provider_id = "fake_offline"
    test_only_auto_retry = True  # fakes only; the real adapter never sets this

    def __init__(self, script=None, preflight_error=None):
        self.script = list(script or [])
        self.preflight_error = preflight_error
        self.calls = []

    def preflight(self):
        if self.preflight_error:
            raise self.preflight_error
        return {"provider_id": self.provider_id}

    def generate(self, request, request_hash):
        self.calls.append((request.profile_id, request.asset_key, request_hash))
        item = self.script.pop(0) if self.script else png(request.width, request.height)
        if isinstance(item, BaseException):
            raise item
        if callable(item):
            return item(request)
        return item


class QueueTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.queue = ImageGenQueue(self.base / "queue", allowed_sizes=TEST_SIZES).init()
        self.catalog = AssetCatalog(self.base / "store")
        self.catalog.init()

    def rows(self):
        with closing(sqlite3.connect(str(self.queue.db_path))) as con, con:
            return con.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]


class RoutingTests(QueueTestBase):
    def test_wrong_project_route_rejected_and_nothing_queued(self):
        with self.assertRaises(RoutingError):
            self.queue.enqueue(req("Wonder_Pop"), catalog=self.catalog, route_profile="Coral_Rescue")
        self.assertEqual(self.rows(), 0)

    def test_non_match3_or_unknown_route_rejected(self):
        for bad in ("Scrubbots", "coral_rescue", "", None, "MATCH3_ENGINE"):
            with self.assertRaises(RoutingError):
                self.queue.enqueue(req(), catalog=self.catalog, route_profile=bad)
            with self.assertRaises(RoutingError):
                self.queue.run(FakeProvider(), catalog=self.catalog, route_profile=bad)
        with self.assertRaises(RoutingError):
            req(profile="Scrubbots").validate()
        self.assertEqual(self.rows(), 0)

    def test_all_five_profiles_resolve_to_checked_in_adapters(self):
        self.assertEqual(set(ROUTES), set(FIVE))
        for profile in FIVE:
            route = load_route(profile)
            self.assertEqual(route["profile_id"], profile)
            self.assertFalse(route["production_export_enabled"])

    def test_run_only_processes_explicitly_routed_profile(self):
        coral = self.queue.enqueue(req("Coral_Rescue"), catalog=self.catalog, route_profile="Coral_Rescue")
        wonder = self.queue.enqueue(req("Wonder_Pop"), catalog=self.catalog, route_profile="Wonder_Pop")
        fake = FakeProvider()
        summary = self.queue.run(fake, catalog=self.catalog, route_profile="Coral_Rescue")
        self.assertEqual(summary["generated"], 1)
        self.assertEqual([c[0] for c in fake.calls], ["Coral_Rescue"])
        self.assertEqual(self.queue.get(coral["request_hash"])["status"], "GENERATED")
        self.assertEqual(self.queue.get(wonder["request_hash"])["status"], "PENDING")
        rel = self.queue.get(coral["request_hash"])["output_relpath"]
        self.assertTrue(rel.startswith("drafts/Coral_Rescue/tile.shell/"))

    def test_tampered_job_profile_is_rejected_before_provider_call(self):
        job = self.queue.enqueue(req("Coral_Rescue"), catalog=self.catalog, route_profile="Coral_Rescue")
        with closing(sqlite3.connect(str(self.queue.db_path))) as con, con:
            data = json.loads(con.execute("SELECT request_json FROM jobs").fetchone()[0])
            data["profile_id"] = "Wonder_Pop"
            con.execute("UPDATE jobs SET request_json=?", (json.dumps(data),))
        fake = FakeProvider()
        summary = self.queue.run(fake, catalog=self.catalog, route_profile="Coral_Rescue")
        self.assertEqual(fake.calls, [])
        self.assertEqual(summary["failed"], 1)
        row = self.queue.get(job["request_hash"])
        self.assertEqual((row["status"], row["last_error"]), ("FAILED", "ROUTING_REJECTED"))

    def test_end_to_end_all_five_profiles_land_as_pending_candidates(self):
        for profile in FIVE:
            self.queue.enqueue(req(profile, key="hud.badge"), catalog=self.catalog, route_profile=profile)
        for profile in FIVE:
            self.assertEqual(self.queue.run(FakeProvider(), catalog=self.catalog, route_profile=profile)["generated"], 1)
            out = self.queue.intake(self.catalog, route_profile=profile, rights="original")
            self.assertEqual([r["status"] for r in out], ["INTAKEN"])
        report = self.catalog.portfolio_report()
        for row in report["profiles"]:
            self.assertEqual(row["pending_review_count"], 1)
            self.assertEqual(row["active_asset_count"], 0)

    def test_queue_root_inside_checkout_rejected(self):
        with self.assertRaises(QueueError):
            ImageGenQueue(ROOT / "tests" / "_should_not_exist_queue").init()
        self.assertFalse((ROOT / "tests" / "_should_not_exist_queue").exists())


class DedupTests(QueueTestBase):
    def test_exact_duplicate_request_is_idempotent(self):
        first = self.queue.enqueue(req(), catalog=self.catalog, route_profile="Coral_Rescue")
        second = self.queue.enqueue(req(), catalog=self.catalog, route_profile="Coral_Rescue")
        self.assertFalse(first["deduplicated"])
        self.assertTrue(second["deduplicated"])
        self.assertEqual(first["request_hash"], second["request_hash"])
        self.assertEqual(self.rows(), 1)

    def test_request_hash_is_exact_and_canonical(self):
        base = req()
        self.assertEqual(base.request_hash(), req().request_hash())
        self.assertRegex(base.request_hash(), r"^[0-9a-f]{64}$")
        variants = [req(prompt="ocean shell tile "), req(key="tile.shell2"),
                    req(style_version="0.1.1"), req(width=8), req(require_alpha=True),
                    req("Dino_Islands")]
        self.assertEqual(len({v.request_hash() for v in variants} | {base.request_hash()}), 7)
        round_trip = GenerationRequest.from_dict(base.canonical())
        self.assertEqual(round_trip.request_hash(), base.request_hash())

    def test_generated_duplicate_not_regenerated(self):
        job = self.queue.enqueue(req(), catalog=self.catalog, route_profile="Coral_Rescue")
        fake = FakeProvider()
        self.queue.run(fake, catalog=self.catalog, route_profile="Coral_Rescue")
        again = self.queue.enqueue(req(), catalog=self.catalog, route_profile="Coral_Rescue")
        self.assertEqual((again["deduplicated"], again["status"]), (True, "GENERATED"))
        self.queue.run(fake, catalog=self.catalog, route_profile="Coral_Rescue")
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(again["request_hash"], job["request_hash"])

    def test_unknown_request_fields_rejected(self):
        data = req().canonical()
        data["api_key"] = "x"
        with self.assertRaises(QueueError):
            GenerationRequest.from_dict(data)


class RetryAndFailureTests(QueueTestBase):
    def test_transient_failure_then_success_within_bound(self):
        job = self.queue.enqueue(req(), catalog=self.catalog, route_profile="Coral_Rescue")
        fake = FakeProvider([ProviderTransientError("hiccup")])
        summary = self.queue.run(fake, catalog=self.catalog, route_profile="Coral_Rescue")
        row = self.queue.get(job["request_hash"])
        self.assertEqual((row["status"], row["attempts"]), ("GENERATED", 2))
        self.assertEqual(summary["provider_calls"], 2)

    def test_retries_are_bounded_and_failed_job_not_retried(self):
        job = self.queue.enqueue(req(), catalog=self.catalog, route_profile="Coral_Rescue", max_attempts=3)
        fake = FakeProvider([ProviderTransientError("x")] * 10)
        summary = self.queue.run(fake, catalog=self.catalog, route_profile="Coral_Rescue")
        self.assertEqual(len(fake.calls), 3)
        self.assertEqual(summary["failed"], 1)
        row = self.queue.get(job["request_hash"])
        self.assertEqual((row["status"], row["attempts"], row["last_error"]),
                         ("FAILED", 3, "PROVIDER_TRANSIENT"))
        self.queue.run(fake, catalog=self.catalog, route_profile="Coral_Rescue")
        self.assertEqual(len(fake.calls), 3)

    def test_max_attempts_hard_cap(self):
        for bad in (0, 6, 100, "2"):
            with self.assertRaises(QueueError):
                self.queue.enqueue(req(), catalog=self.catalog, route_profile="Coral_Rescue", max_attempts=bad)

    def test_invalid_outputs_count_as_bounded_attempts(self):
        job = self.queue.enqueue(req(), catalog=self.catalog, route_profile="Coral_Rescue")
        fake = FakeProvider([b"not a png", png(8, 8)])
        self.queue.run(fake, catalog=self.catalog, route_profile="Coral_Rescue")
        row = self.queue.get(job["request_hash"])
        self.assertEqual((row["status"], row["last_error"]), ("FAILED", "PROVIDER_OUTPUT_INVALID"))
        self.assertFalse(any(self.queue.drafts.rglob("*.png")))

    def test_require_alpha_rejects_opaque_output(self):
        job = self.queue.enqueue(req(require_alpha=True), catalog=self.catalog, route_profile="Coral_Rescue",
                                 max_attempts=2)
        fake = FakeProvider([png(alpha=255), png(alpha=0)])
        self.queue.run(fake, catalog=self.catalog, route_profile="Coral_Rescue")
        row = self.queue.get(job["request_hash"])
        self.assertEqual((row["status"], row["attempts"]), ("GENERATED", 2))

    def test_quota_exhaustion_stops_run_without_consuming_attempt(self):
        a = self.queue.enqueue(req(key="tile.a"), catalog=self.catalog, route_profile="Coral_Rescue")
        b = self.queue.enqueue(req(key="tile.b"), catalog=self.catalog, route_profile="Coral_Rescue")
        fake = FakeProvider([QuotaExhaustedError("usage limit reached")])
        summary = self.queue.run(fake, catalog=self.catalog, route_profile="Coral_Rescue")
        self.assertEqual(summary["stopped_reason"], "QUOTA_EXHAUSTED")
        self.assertEqual(len(fake.calls), 1)
        for job in (a, b):
            row = self.queue.get(job["request_hash"])
            self.assertEqual((row["status"], row["attempts"]), ("PENDING", 0))
        self.assertEqual(self.queue.get(a["request_hash"])["last_error"], "QUOTA_EXHAUSTED")
        # Owner restores quota later: the same queue resumes.
        self.assertEqual(self.queue.run(FakeProvider(), catalog=self.catalog, route_profile="Coral_Rescue")["generated"], 2)

    def test_missing_cli_or_auth_at_preflight_changes_nothing(self):
        job = self.queue.enqueue(req(), catalog=self.catalog, route_profile="Coral_Rescue")
        for error in (CliUnavailableError("no cli"), AuthUnavailableError("no auth"),
                      QuotaExhaustedError("quota")):
            fake = FakeProvider(preflight_error=error)
            summary = self.queue.run(fake, catalog=self.catalog, route_profile="Coral_Rescue")
            self.assertEqual(summary["stopped_reason"], error.code)
            self.assertEqual(fake.calls, [])
            row = self.queue.get(job["request_hash"])
            self.assertEqual((row["status"], row["attempts"]), ("PENDING", 0))

    def test_auth_lost_mid_run_stops_safely(self):
        job = self.queue.enqueue(req(), catalog=self.catalog, route_profile="Coral_Rescue")
        summary = self.queue.run(FakeProvider([AuthUnavailableError("401")]),
                                 catalog=self.catalog, route_profile="Coral_Rescue")
        self.assertEqual(summary["stopped_reason"], "AUTH_UNAVAILABLE")
        self.assertEqual(self.queue.get(job["request_hash"])["status"], "PENDING")


class QaRegressionTests(QueueTestBase):
    """Regression tests for independent QA findings on 9bbd167."""

    def _insert_raw(self, key, request_json, digest=None):
        digest = digest or hashlib.sha256(key.encode()).hexdigest()
        with closing(sqlite3.connect(str(self.queue.db_path))) as con, con:
            con.execute(
                """INSERT INTO jobs (request_hash, profile, asset_key, request_json, status,
                attempts, max_attempts, created_utc, updated_utc)
                VALUES (?, 'Coral_Rescue', ?, ?, 'PENDING', 0, 2, '0000', '0000')""",
                (digest, key, request_json))
        return digest

    def test_reserved_folder_keys_rejected_at_enqueue(self):
        for key in ("approved", "final", "masters"):
            with self.assertRaises(QueueError):
                self.queue.enqueue(req(key=key), catalog=self.catalog,
                                   route_profile="Coral_Rescue")
        self.assertEqual(self.rows(), 0)

    def test_bad_legacy_rows_fail_without_blocking_profile_queue(self):
        legacy = GenerationRequest(**{k: v for k, v in req(key="approved").canonical().items()
                                      if k != "schema_version"})
        # Correct hash, so only the reserved-key check can reject this legacy row.
        reserved = self._insert_raw("approved", json.dumps(legacy.canonical()),
                                    digest=legacy.request_hash())
        corrupt = self._insert_raw("tile.corrupt", "{not json")
        good = self.queue.enqueue(req(key="tile.good"), catalog=self.catalog,
                                  route_profile="Coral_Rescue")
        fake = FakeProvider()
        summary = self.queue.run(fake, catalog=self.catalog, route_profile="Coral_Rescue")
        self.assertEqual(self.queue.get(reserved)["status"], "FAILED")
        self.assertEqual(self.queue.get(corrupt)["status"], "FAILED")
        self.assertEqual(self.queue.get(good["request_hash"])["status"], "GENERATED")
        self.assertEqual((summary["generated"], len(fake.calls)), (1, 1))

    def test_catalog_guard_is_mandatory(self):
        with self.assertRaises(QueueError):
            self.queue.enqueue(req(), catalog=None, route_profile="Coral_Rescue")
        with self.assertRaises(QueueError):
            self.queue.run(FakeProvider(), catalog=None, route_profile="Coral_Rescue")
        with self.assertRaises(QueueError):
            self.queue.intake(None, route_profile="Coral_Rescue", rights="original")
        with self.assertRaises(TypeError):
            self.queue.run(FakeProvider(), route_profile="Coral_Rescue")
        self.assertEqual(self.rows(), 0)

    def test_consumed_quota_errors_are_bounded_across_runs(self):
        job = self.queue.enqueue(req(), catalog=self.catalog, route_profile="Coral_Rescue",
                                 max_attempts=2)
        fake = FakeProvider([QuotaExhaustedError("q", attempt_consumed=True)] * 10)
        for _ in range(5):
            self.queue.run(fake, catalog=self.catalog, route_profile="Coral_Rescue")
        self.assertEqual(len(fake.calls), 2)
        row = self.queue.get(job["request_hash"])
        self.assertEqual((row["status"], row["attempts"]), ("FAILED", 2))

    def test_lock_not_created_for_rejected_root(self):
        bad = ImageGenQueue(ROOT / "tests" / "_should_not_exist_lock")
        with self.assertRaises(QueueError):
            with bad.run_lock():
                pass
        self.assertFalse((ROOT / "tests" / "_should_not_exist_lock").exists())


class ResumeTests(QueueTestBase):
    def test_interrupt_during_provider_call_is_requeued_and_resumed(self):
        job = self.queue.enqueue(req(), catalog=self.catalog, route_profile="Coral_Rescue", max_attempts=2)
        with self.assertRaises(KeyboardInterrupt):
            self.queue.run(FakeProvider([KeyboardInterrupt()]), catalog=self.catalog, route_profile="Coral_Rescue")
        self.assertEqual(self.queue.get(job["request_hash"])["status"], "RUNNING")
        summary = self.queue.run(FakeProvider(), catalog=self.catalog, route_profile="Coral_Rescue")
        self.assertEqual(summary["reconciled"][0]["resolution"], "REQUEUED")
        row = self.queue.get(job["request_hash"])
        self.assertEqual((row["status"], row["attempts"]), ("GENERATED", 2))

    def test_interrupt_after_atomic_write_adopts_output_without_regeneration(self):
        job = self.queue.enqueue(req(), catalog=self.catalog, route_profile="Coral_Rescue")
        original = self.queue._mark_generated

        def crash(*args, **kwargs):
            raise KeyboardInterrupt()
        self.queue._mark_generated = crash
        with self.assertRaises(KeyboardInterrupt):
            self.queue.run(FakeProvider(), catalog=self.catalog, route_profile="Coral_Rescue")
        self.queue._mark_generated = original
        fake = FakeProvider()
        summary = self.queue.run(fake, catalog=self.catalog, route_profile="Coral_Rescue")
        self.assertEqual(fake.calls, [])
        self.assertEqual(summary["reconciled"][0]["resolution"], "ADOPTED_OUTPUT")
        row = self.queue.get(job["request_hash"])
        self.assertEqual(row["status"], "GENERATED")
        path = self.queue.root / row["output_relpath"]
        self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), row["output_sha256"])

    def test_interrupt_with_exhausted_attempts_fails_closed(self):
        job = self.queue.enqueue(req(), catalog=self.catalog, route_profile="Coral_Rescue", max_attempts=1)
        with self.assertRaises(KeyboardInterrupt):
            self.queue.run(FakeProvider([KeyboardInterrupt()]), catalog=self.catalog, route_profile="Coral_Rescue")
        fake = FakeProvider()
        self.queue.run(fake, catalog=self.catalog, route_profile="Coral_Rescue")
        self.assertEqual(fake.calls, [])
        self.assertEqual(self.queue.get(job["request_hash"])["status"], "FAILED")

    def test_single_shared_run_lock(self):
        self.queue.enqueue(req(), catalog=self.catalog, route_profile="Coral_Rescue")
        with self.queue.run_lock():
            with self.assertRaises(QueueBusyError):
                self.queue.run(FakeProvider(), catalog=self.catalog, route_profile="Wonder_Pop")
            other = ImageGenQueue(self.queue.root)
            with self.assertRaises(QueueBusyError):
                other.intake(self.catalog, route_profile="Coral_Rescue", rights="original")
        self.assertEqual(self.queue.run(FakeProvider(), catalog=self.catalog, route_profile="Coral_Rescue")["generated"], 1)


class ApprovedAssetProtectionTests(QueueTestBase):
    def _approve(self, profile, key):
        source = self.base / ("approved-" + key + ".png")
        source.write_bytes(png(red=7))
        revision = self.catalog.ingest(source, profile, key, "original", "owner art")
        self.catalog.approve(revision["revision_id"], "owner approval receipt")
        return revision["revision_id"]

    def test_enqueue_refused_for_approved_asset(self):
        self._approve("Coral_Rescue", "tile.shell")
        with self.assertRaises(ApprovedAssetError):
            self.queue.enqueue(req(), route_profile="Coral_Rescue", catalog=self.catalog)
        self.assertEqual(self.rows(), 0)

    def test_run_refuses_when_approval_arrives_after_enqueue(self):
        job = self.queue.enqueue(req(), route_profile="Coral_Rescue", catalog=self.catalog)
        active = self._approve("Coral_Rescue", "tile.shell")
        fake = FakeProvider()
        summary = self.queue.run(fake, route_profile="Coral_Rescue", catalog=self.catalog)
        self.assertEqual((summary["refused_approved"], fake.calls), (1, []))
        self.assertEqual(self.queue.get(job["request_hash"])["status"], "REFUSED_APPROVED_EXISTS")
        self.assertEqual(self.catalog.history("Coral_Rescue", "tile.shell")["active_revision_id"], active)

    def test_intake_refuses_when_approval_arrives_after_generation(self):
        job = self.queue.enqueue(req(), catalog=self.catalog, route_profile="Coral_Rescue")
        self.queue.run(FakeProvider(), catalog=self.catalog, route_profile="Coral_Rescue")
        active = self._approve("Coral_Rescue", "tile.shell")
        out = self.queue.intake(self.catalog, route_profile="Coral_Rescue", rights="original")
        self.assertEqual(out[0]["status"], "REFUSED_APPROVED_EXISTS")
        history = self.catalog.history("Coral_Rescue", "tile.shell")
        self.assertEqual((history["active_revision_id"], len(history["revisions"])), (active, 1))
        self.assertEqual(self.queue.get(job["request_hash"])["status"], "REFUSED_APPROVED_EXISTS")

    def test_atomic_write_never_overwrites(self):
        dest = self.base / "out" / "a.png"
        self.assertEqual(atomic_write_new(dest, png()), "WRITTEN")
        self.assertEqual(atomic_write_new(dest, png()), "EXISTS_IDENTICAL")
        with self.assertRaises(QueueError):
            atomic_write_new(dest, png(red=99))
        self.assertEqual(dest.read_bytes(), png())
        self.assertEqual(sorted(p.name for p in dest.parent.iterdir()), ["a.png"])

    def test_foreign_file_at_output_path_is_preserved(self):
        job = self.queue.enqueue(req(), catalog=self.catalog, route_profile="Coral_Rescue")
        path = self.queue.output_path("Coral_Rescue", "tile.shell", job["request_hash"])
        path.parent.mkdir(parents=True)
        path.write_bytes(b"owner file")
        fake = FakeProvider()
        summary = self.queue.run(fake, catalog=self.catalog, route_profile="Coral_Rescue")
        self.assertEqual((summary["needs_review"], fake.calls), (1, []))
        row = self.queue.get(job["request_hash"])
        self.assertEqual((row["status"], row["attempts"], row["last_error"]),
                         ("NEEDS_REVIEW", 0, "DRAFT_PATH_OCCUPIED"))
        self.assertEqual(path.read_bytes(), b"owner file")


class IntakeBridgeTests(QueueTestBase):
    def test_intake_creates_pending_candidate_never_approved(self):
        job = self.queue.enqueue(req(), catalog=self.catalog, route_profile="Coral_Rescue")
        self.queue.run(FakeProvider(), catalog=self.catalog, route_profile="Coral_Rescue")
        out = self.queue.intake(self.catalog, route_profile="Coral_Rescue", rights="original")
        self.assertEqual(out[0]["catalog_stage"], "CANDIDATE")
        self.assertEqual(out[0]["owner_approval"], "REQUIRED")
        verified = self.catalog.verify()
        self.assertEqual((verified["verified_revisions"], verified["active_assets"]), (1, 0))
        with closing(sqlite3.connect(str(self.catalog.db_path))) as con, con:
            receipt, sha = con.execute("SELECT source_receipt, sha256 FROM revisions").fetchone()
            self.assertEqual(con.execute("SELECT COUNT(*) FROM approvals").fetchone()[0], 0)
        self.assertIn(job["request_hash"], receipt)
        self.assertIn("PENDING_OWNER", receipt)
        self.assertEqual(sha, self.queue.get(job["request_hash"])["output_sha256"])
        self.assertEqual(self.queue.intake(self.catalog, route_profile="Coral_Rescue",
                                           rights="original"), [])

    def test_intake_crash_after_ingest_does_not_duplicate_revision(self):
        job = self.queue.enqueue(req(), catalog=self.catalog, route_profile="Coral_Rescue")
        self.queue.run(FakeProvider(), catalog=self.catalog, route_profile="Coral_Rescue")
        self.catalog.ingest(self.queue.root / self.queue.get(job["request_hash"])["output_relpath"],
                            "Coral_Rescue", "tile.shell", "original", "pre-crash ingest")
        out = self.queue.intake(self.catalog, route_profile="Coral_Rescue", rights="original")
        self.assertEqual(out[0]["status"], "INTAKEN")
        self.assertEqual(len(self.catalog.history("Coral_Rescue", "tile.shell")["revisions"]), 1)

    def test_intake_rejects_modified_draft(self):
        job = self.queue.enqueue(req(), catalog=self.catalog, route_profile="Coral_Rescue")
        self.queue.run(FakeProvider(), catalog=self.catalog, route_profile="Coral_Rescue")
        path = self.queue.root / self.queue.get(job["request_hash"])["output_relpath"]
        path.write_bytes(png(red=1))
        out = self.queue.intake(self.catalog, route_profile="Coral_Rescue", rights="original")
        self.assertEqual(out[0]["status"], "FAILED")
        self.assertEqual(self.catalog.verify()["verified_revisions"], 0)

    def test_intake_requires_owner_rights_declaration_and_route(self):
        with self.assertRaises(QueueError):
            self.queue.intake(self.catalog, route_profile="Coral_Rescue", rights="ai")
        with self.assertRaises(RoutingError):
            self.queue.intake(self.catalog, route_profile="Scrubbots", rights="original")

    def test_summary_is_short_and_counts_by_profile(self):
        self.queue.enqueue(req(), catalog=self.catalog, route_profile="Coral_Rescue")
        self.queue.enqueue(req("Wonder_Pop"), catalog=self.catalog, route_profile="Wonder_Pop")
        self.queue.run(FakeProvider(), catalog=self.catalog, route_profile="Coral_Rescue")
        s = self.queue.summary()
        self.assertEqual(s["counts"]["Coral_Rescue"]["GENERATED"], 1)
        self.assertEqual(s["counts"]["Wonder_Pop"]["PENDING"], 1)
        self.assertLess(len(s["text"]), 300)


class HardeningTests(QueueTestBase):
    """Pre-live hardening on fbe33d3: halts, owner requeue, recovery guards, sizes."""

    def _enqueue(self, key="tile.shell", **kw):
        return self.queue.enqueue(req(key=key), catalog=self.catalog,
                                  route_profile="Coral_Rescue", **kw)

    def _run(self, provider):
        return self.queue.run(provider, catalog=self.catalog, route_profile="Coral_Rescue")

    def _fail(self, key="tile.shell"):
        job = self._enqueue(key, max_attempts=1)
        self._run(FakeProvider([ProviderTransientError("x")]))
        self.assertEqual(self.queue.get(job["request_hash"])["status"], "FAILED")
        return job["request_hash"]

    # (a) quota / unrecognised output halt the whole run
    def test_consumed_quota_halts_run_and_spares_remaining_jobs(self):
        a, b = self._enqueue("tile.a"), self._enqueue("tile.b")
        fake = FakeProvider([QuotaExhaustedError("Rate limit reached", attempt_consumed=True)])
        summary = self._run(fake)
        self.assertEqual((summary["stopped_reason"], len(fake.calls)), ("QUOTA_EXHAUSTED", 1))
        self.assertEqual((self.queue.get(a["request_hash"])["status"],
                          self.queue.get(a["request_hash"])["attempts"]), ("PENDING", 1))
        self.assertEqual(self.queue.get(b["request_hash"])["attempts"], 0)

    def test_unrecognised_outcome_parks_job_for_review_and_halts(self):
        a, b = self._enqueue("tile.a"), self._enqueue("tile.b")
        fake = FakeProvider([ProviderReviewRequiredError("??", attempt_consumed=True)])
        summary = self._run(fake)
        self.assertEqual((summary["stopped_reason"], summary["needs_review"]),
                         ("PROVIDER_STOP_REVIEW", 1))
        row = self.queue.get(a["request_hash"])
        self.assertEqual((row["status"], row["attempts"]), ("NEEDS_REVIEW", 1))
        self.assertEqual(self.queue.get(b["request_hash"])["status"], "PENDING")
        fake2 = FakeProvider()
        self._run(fake2)
        self.assertEqual([c[1] for c in fake2.calls], ["tile.b"])  # never auto-retried
        self.assertEqual(self.queue.get(a["request_hash"])["status"], "NEEDS_REVIEW")

    def test_real_adapter_quota_text_through_queue_halts(self):
        queue = ImageGenQueue(self.base / "native-q").init()
        seen = []
        p = CodexCliProvider(which=which_only("codex.exe"), base_env={"PATH": "x"},
                             runner=fake_cli(exec_rc=1, write_png=False, seen=seen,
                                             exec_err="You've hit your usage limit. "
                                                      "Try again in 2 hours."))
        a = queue.enqueue(req(key="tile.a", width=1024, height=1024), catalog=self.catalog,
                          route_profile="Coral_Rescue")
        b = queue.enqueue(req(key="tile.b", width=1024, height=1024), catalog=self.catalog,
                          route_profile="Coral_Rescue")
        summary = queue.run(p, catalog=self.catalog, route_profile="Coral_Rescue")
        self.assertEqual(summary["stopped_reason"], "QUOTA_EXHAUSTED")
        self.assertEqual(sum(1 for args, _, _ in seen if "exec" in args), 1)
        self.assertEqual(queue.get(a["request_hash"])["attempts"], 1)
        self.assertEqual(queue.get(b["request_hash"])["attempts"], 0)

    # (a) owner requeue path
    def test_enqueue_dedup_never_revives_failed_job(self):
        digest = self._fail()
        again = self._enqueue(max_attempts=1)
        self.assertEqual((again["deduplicated"], again["status"]), (True, "FAILED"))
        self.assertEqual(self.queue.get(digest)["status"], "FAILED")

    def test_owner_requeue_resets_attempts_with_audit_row(self):
        digest = self._fail()
        out = self.queue.requeue(digest, reason="owner checked quota reset",
                                 catalog=self.catalog, actor="owner", max_attempts=2)
        self.assertEqual((out["from_status"], out["requeues_left"]),
                         ("FAILED", MAX_REQUEUES_PER_JOB - 1))
        row = self.queue.get(digest)
        self.assertEqual((row["status"], row["attempts"], row["max_attempts"], row["last_error"]),
                         ("PENDING", 0, 2, "OWNER_REQUEUED"))
        audit = self.queue.requeue_audit(digest)
        self.assertEqual(len(audit), 1)
        self.assertEqual((audit[0]["from_status"], audit[0]["prior_attempts"],
                          audit[0]["prior_last_error"], audit[0]["actor"]),
                         ("FAILED", 1, "PROVIDER_TRANSIENT", "owner"))
        self.assertEqual(self._run(FakeProvider())["generated"], 1)
        with closing(sqlite3.connect(str(self.queue.db_path))) as con:
            with self.assertRaises(sqlite3.DatabaseError):
                with con:
                    con.execute("UPDATE requeue_audit SET reason='x'")
            with self.assertRaises(sqlite3.DatabaseError):
                with con:
                    con.execute("DELETE FROM requeue_audit")

    def test_requeue_is_capped(self):
        digest = self._fail()
        for _ in range(MAX_REQUEUES_PER_JOB):
            self.queue.requeue(digest, reason="retry after review", catalog=self.catalog)
            self._run(FakeProvider([ProviderTransientError("x")]))
            self.assertEqual(self.queue.get(digest)["status"], "FAILED")
        with self.assertRaises(QueueError):
            self.queue.requeue(digest, reason="one more", catalog=self.catalog)
        self.assertEqual(len(self.queue.requeue_audit(digest)), MAX_REQUEUES_PER_JOB)

    def test_requeue_needs_review_job(self):
        job = self._enqueue()
        self._run(FakeProvider([ProviderReviewRequiredError("??", attempt_consumed=True)]))
        out = self.queue.requeue(job["request_hash"], reason="reviewed log, transient",
                                 catalog=self.catalog)
        self.assertEqual(out["from_status"], "NEEDS_REVIEW")

    def test_requeue_rejections(self):
        failed = self._fail("tile.f")
        pending = self._enqueue("tile.p")["request_hash"]
        for bad in (dict(reason="", catalog=self.catalog), dict(reason="ok reason", catalog=None),
                    dict(reason="ok reason", catalog=self.catalog, actor="bad actor!"),
                    dict(reason="ok reason", catalog=self.catalog, max_attempts=6)):
            with self.assertRaises(QueueError):
                self.queue.requeue(failed, **bad)
        with self.assertRaises(QueueError):  # only FAILED / NEEDS_REVIEW
            self.queue.requeue(pending, reason="ok reason", catalog=self.catalog)
        with self.assertRaises(QueueError):
            self.queue.requeue("0" * 64, reason="ok reason", catalog=self.catalog)
        source = self.base / "appr.png"
        source.write_bytes(png(red=3))
        rev = self.catalog.ingest(source, "Coral_Rescue", "tile.f", "original", "owner")
        self.catalog.approve(rev["revision_id"], "owner approval")
        with self.assertRaises(ApprovedAssetError):
            self.queue.requeue(failed, reason="ok reason", catalog=self.catalog)
        with self.queue.run_lock():
            with self.assertRaises(QueueBusyError):
                ImageGenQueue(self.queue.root, allowed_sizes=TEST_SIZES).requeue(
                    failed, reason="ok reason", catalog=self.catalog)
        self.assertEqual(self.queue.get(failed)["status"], "FAILED")
        self.assertEqual(self.queue.requeue_audit(failed), [])

    # (c) recovery applies the same guards as a normal run
    def _crash_during_provider_call(self):
        job = self._enqueue()
        with self.assertRaises(KeyboardInterrupt):
            self._run(FakeProvider([KeyboardInterrupt()]))
        return job["request_hash"]

    def test_recovery_does_not_adopt_foreign_file(self):
        digest = self._crash_during_provider_call()
        path = self.queue.output_path("Coral_Rescue", "tile.shell", digest)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(png(red=250))  # valid PNG, right size, but not ours
        fake = FakeProvider()
        summary = self._run(fake)
        self.assertEqual(summary["reconciled"][0]["resolution"], "NEEDS_REVIEW")
        self.assertEqual(fake.calls, [])
        self.assertEqual(self.queue.get(digest)["status"], "NEEDS_REVIEW")
        self.assertEqual(path.read_bytes(), png(red=250))

    def test_recovery_refuses_adoption_when_approval_arrived(self):
        job = self._enqueue()
        original = self.queue._mark_generated

        def crash(*args, **kwargs):
            raise KeyboardInterrupt()
        self.queue._mark_generated = crash
        with self.assertRaises(KeyboardInterrupt):
            self._run(FakeProvider())
        self.queue._mark_generated = original
        source = self.base / "appr.png"
        source.write_bytes(png(red=3))
        rev = self.catalog.ingest(source, "Coral_Rescue", "tile.shell", "original", "owner")
        self.catalog.approve(rev["revision_id"], "owner approval")
        summary = self._run(FakeProvider())
        self.assertEqual(summary["reconciled"][0]["resolution"], "REFUSED_APPROVED_EXISTS")
        self.assertEqual(self.queue.get(job["request_hash"])["status"], "REFUSED_APPROVED_EXISTS")
        self.assertEqual(self.queue.intake(self.catalog, route_profile="Coral_Rescue",
                                           rights="original"), [])
        self.assertEqual(len(self.catalog.history("Coral_Rescue", "tile.shell")["revisions"]), 1)

    # (e) native-size policy
    def test_default_policy_refuses_non_native_sizes_at_enqueue(self):
        queue = ImageGenQueue(self.base / "native-q").init()
        for w, h in ((4, 4), (512, 512), (1024, 1023)):
            with self.assertRaises(SizePolicyError):
                queue.enqueue(req(width=w, height=h), catalog=self.catalog,
                              route_profile="Coral_Rescue")
        for w, h in sorted(CODEX_NATIVE_SIZES):
            queue.enqueue(req(key="tile.n%dx%d" % (w, h), width=w, height=h),
                          catalog=self.catalog, route_profile="Coral_Rescue")
        self.assertEqual(queue.summary()["counts"]["Coral_Rescue"]["PENDING"], 3)

    def test_off_policy_rows_refused_before_provider_call(self):
        job = self._enqueue()  # 4x4 under the test policy
        strict = ImageGenQueue(self.queue.root)  # default native policy
        fake = FakeProvider()
        summary = strict.run(fake, catalog=self.catalog, route_profile="Coral_Rescue")
        self.assertEqual((summary["refused_size"], fake.calls), (1, []))
        row = strict.get(job["request_hash"])
        self.assertEqual((row["status"], row["last_error"]), ("FAILED", "SIZE_NOT_NATIVE"))

    def test_provider_native_sizes_also_enforced(self):
        job = self._enqueue()
        fake = FakeProvider()
        fake.native_sizes = CODEX_NATIVE_SIZES
        summary = self._run(fake)
        self.assertEqual((summary["refused_size"], fake.calls), (1, []))
        self.assertEqual(self.queue.get(job["request_hash"])["last_error"], "SIZE_NOT_NATIVE")


class RealProviderLike(FakeProvider):
    """Fake that behaves like the real adapter: no automatic retry flag."""
    test_only_auto_retry = False


class HardeningTwoTests(QueueTestBase):
    """Follow-up hardening on ac9ce52: no auto-retry for real providers, occupied paths."""

    def _run(self, provider):
        return self.queue.run(provider, catalog=self.catalog, route_profile="Coral_Rescue")

    def test_real_adapter_never_sets_auto_retry(self):
        self.assertIsNot(getattr(CodexCliProvider, "test_only_auto_retry", False), True)

    def test_invalid_png_from_real_provider_goes_to_review_and_halts(self):
        cases = [(dict(), png(8, 8), "wrong size"),
                 (dict(require_alpha=True), png(alpha=255), "opaque"),
                 (dict(), b"not a png", "garbage")]
        for extra, bad, label in cases:
            with self.subTest(label):
                queue = ImageGenQueue(self.base / ("q-" + label.replace(" ", "")),
                                      allowed_sizes=TEST_SIZES).init()
                a = queue.enqueue(req(key="tile.a", **extra), catalog=self.catalog,
                                  route_profile="Coral_Rescue", max_attempts=3)
                b = queue.enqueue(req(key="tile.b"), catalog=self.catalog,
                                  route_profile="Coral_Rescue")
                fake = RealProviderLike([bad])
                summary = queue.run(fake, catalog=self.catalog, route_profile="Coral_Rescue")
                self.assertEqual(len(fake.calls), 1)  # no automatic retry
                self.assertEqual((summary["stopped_reason"], summary["needs_review"]),
                                 ("PROVIDER_OUTPUT_INVALID", 1))
                row = queue.get(a["request_hash"])
                self.assertEqual((row["status"], row["attempts"], row["last_error"]),
                                 ("NEEDS_REVIEW", 1, "PROVIDER_OUTPUT_INVALID"))
                self.assertEqual(queue.get(b["request_hash"])["attempts"], 0)
                self.assertFalse(any(queue.drafts.rglob("*.png")))

    def test_transient_error_from_real_provider_is_not_auto_retried(self):
        job = self.queue.enqueue(req(), catalog=self.catalog, route_profile="Coral_Rescue",
                                 max_attempts=3)
        fake = RealProviderLike([ProviderTransientError("x")])
        summary = self._run(fake)
        self.assertEqual((len(fake.calls), summary["stopped_reason"]), (1, "PROVIDER_TRANSIENT"))
        self.assertEqual(self.queue.get(job["request_hash"])["status"], "NEEDS_REVIEW")

    def test_requeue_refused_while_foreign_file_on_disk(self):
        job = self.queue.enqueue(req(), catalog=self.catalog, route_profile="Coral_Rescue")
        with self.assertRaises(KeyboardInterrupt):
            self._run(FakeProvider([KeyboardInterrupt()]))
        path = self.queue.output_path("Coral_Rescue", "tile.shell", job["request_hash"])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"foreign")
        self._run(FakeProvider())
        self.assertEqual(self.queue.get(job["request_hash"])["status"], "NEEDS_REVIEW")
        with self.assertRaises(QueueError):
            self.queue.requeue(job["request_hash"], reason="retry it", catalog=self.catalog)
        self.assertEqual(self.queue.requeue_audit(job["request_hash"]), [])
        self.assertEqual(path.read_bytes(), b"foreign")
        # Owner moves the file aside: requeue and generation now proceed.
        path.rename(self.base / "moved-aside.png")
        self.queue.requeue(job["request_hash"], reason="moved file aside", catalog=self.catalog)
        fake = FakeProvider()
        self.assertEqual(self._run(fake)["generated"], 1)
        self.assertEqual(len(fake.calls), 1)

    def test_file_appearing_after_requeue_refused_before_provider_call(self):
        job = self.queue.enqueue(req(), catalog=self.catalog, route_profile="Coral_Rescue",
                                 max_attempts=1)
        self._run(FakeProvider([ProviderTransientError("x")]))
        self.queue.requeue(job["request_hash"], reason="retry it", catalog=self.catalog)
        path = self.queue.output_path("Coral_Rescue", "tile.shell", job["request_hash"])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"late foreign")
        fake = FakeProvider()
        summary = self._run(fake)
        self.assertEqual((fake.calls, summary["needs_review"]), ([], 1))
        row = self.queue.get(job["request_hash"])
        self.assertEqual((row["status"], row["attempts"], row["last_error"]),
                         ("NEEDS_REVIEW", 0, "DRAFT_PATH_OCCUPIED"))
        self.assertEqual(path.read_bytes(), b"late foreign")


def fake_cli(login="Logged in using ChatGPT", exec_rc=0, exec_out="{}", write_png=True,
             seen=None, exec_err=""):
    def runner(args, stdin, env, timeout):
        if seen is not None:
            seen.append((list(args), stdin, dict(env)))
        if "login" in args:
            return RunResult(0 if "Logged in" in login else 1, login)
        work = Path(args[args.index("-C") + 1])
        if write_png:
            (work / "result.png").write_bytes(png())
        return RunResult(exec_rc, exec_out, exec_err)
    return runner


R1024 = req(width=1024, height=1024)


def which_only(*names):
    return lambda name: ("C:/fake/bin/" + name) if name in names else None


class CodexAdapterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.logs = Path(self.tmp.name) / "logs"
        self.catalog = AssetCatalog(Path(self.tmp.name) / "store")
        self.catalog.init()

    def provider(self, **kw):
        which = kw.pop("which", which_only("codex.exe"))
        return CodexCliProvider(which=which, log_dir=self.logs,
                                base_env=kw.pop("base_env", {"PATH": "x"}), **kw)

    def test_missing_cli_is_typed_and_not_retryable(self):
        p = self.provider(which=lambda name: None, runner=fake_cli())
        with self.assertRaises(CliUnavailableError) as ctx:
            p.preflight()
        self.assertFalse(ctx.exception.retryable)
        self.assertIn("BLOCKED", str(ctx.exception))

    def test_script_shims_are_not_launched(self):
        p = self.provider(which=lambda name: "C:/npm/codex.cmd", runner=fake_cli())
        with self.assertRaises(CliUnavailableError):
            p.resolve_cli()

    def test_codex_imagegen_preferred_over_codex(self):
        p = self.provider(which=which_only("codex-imagegen", "codex.exe"))
        self.assertTrue(p.resolve_cli()[0].endswith("codex-imagegen"))
        p = self.provider(which=which_only("codex.exe"))
        self.assertTrue(p.resolve_cli()[0].endswith("codex.exe"))

    def test_not_logged_in_is_auth_error(self):
        p = self.provider(runner=fake_cli(login="Not logged in"))
        with self.assertRaises(AuthUnavailableError):
            p.preflight()

    def test_api_key_login_refused_no_paid_fallback(self):
        p = self.provider(runner=fake_cli(login="Logged in using an API key - " + SECRET))
        with self.assertRaises(AuthUnavailableError) as ctx:
            p.preflight()
        self.assertNotIn(SECRET, str(ctx.exception))
        self.assertFalse(CodexCliProvider.billable)

    def test_chatgpt_login_and_env_sanitized(self):
        seen = []
        env = {"PATH": "x", "OPENAI_API_KEY": SECRET, "openai_base_url": "http://x",
               "CODEX_API_KEY": SECRET}
        p = self.provider(runner=fake_cli(seen=seen), base_env=env)
        info = p.preflight()
        self.assertEqual((info["auth"], info["billable"]), ("CHATGPT_SESSION", False))
        data = p.generate(R1024, "a" * 64)
        self.assertEqual(data, png())
        for args, stdin, child_env in seen:
            self.assertEqual(set(child_env), {"PATH"})
            self.assertNotIn(SECRET, " ".join(args))
        exec_args, stdin, _ = seen[-1]
        self.assertIn("exec", exec_args)
        self.assertIn(b"Coral_Rescue", stdin)

    @staticmethod
    def _channels(text):
        """JSON events belong on stdout; plain CLI diagnostics arrive on stderr."""
        return (text, "") if text.lstrip().startswith("{") else ("{}", text)

    def test_quota_auth_and_unrecognised_failures_classified(self):
        cases = [("ERROR: You've hit your usage limit. " + SECRET, QuotaExhaustedError),
                 ("Error: HTTP 429 Too Many Requests", QuotaExhaustedError),
                 ('{"type":"error","message":"You have hit your usage limit"}',
                  QuotaExhaustedError),
                 ("error: 401 Unauthorized: token expired", AuthUnavailableError),
                 # Unrecognised output after exec started: fail closed, never retry.
                 ("segfault in renderer", ProviderReviewRequiredError),
                 # Prompt echo / usage events are not diagnostics: never quota/auth.
                 ('{"type":"item.completed","text":"usage limit reached; 401; 429"}\n'
                  '{"type":"turn.completed","usage":{"input_tokens":429,"output_tokens":401}}',
                  ProviderReviewRequiredError)]
        for text, error in cases:
            out, err = self._channels(text)
            p = self.provider(runner=fake_cli(exec_rc=1, exec_out=out, exec_err=err,
                                              write_png=False))
            with self.assertRaises(error) as ctx:
                p.generate(R1024, "b" * 64)
            self.assertNotIn(SECRET, str(ctx.exception))
            self.assertFalse(ctx.exception.retryable)
            self.assertTrue(ctx.exception.attempt_consumed)
            self.assertEqual(ctx.exception.needs_review, error is ProviderReviewRequiredError)

    def test_realistic_quota_wording_without_error_or_fail_halts(self):
        variants = [
            "You've hit your usage limit. Upgrade to Pro or try again in 2 hours.",
            "Rate limit reached for images per min. Please wait.",
            "You have reached your plan's image generation limit; it resets at 14:00 UTC.",
            "stream disconnected before completion: 429 Too Many Requests",
            '{"type":"error","message":"Usage cap reached for this period"}',
            "Quota exceeded. Check your plan.",
            "insufficient_quota",
            "Image generations remaining: 0. Limit resets in 3h.",
        ]
        for text in variants:
            out, err = self._channels(text)
            for rc in (1, 0):
                p = self.provider(runner=fake_cli(exec_rc=rc, exec_out=out, exec_err=err,
                                                  write_png=False))
                with self.assertRaises(QuotaExhaustedError, msg=text) as ctx:
                    p.generate(R1024, "f" * 64)
                self.assertTrue(ctx.exception.attempt_consumed)
                self.assertFalse(ctx.exception.retryable)

    def test_echoed_prompt_on_stdout_is_never_read_as_quota(self):
        """A prompt that itself mentions quota/limits, echoed on stdout as plain
        text or as non-error JSON events, must not be classified as quota."""
        prompt_words = "Draw a badge reading 'usage limit reached, try again in 2 hours, 429'"
        echoes = [prompt_words,
                  json.dumps({"type": "item.completed", "item": {"text": prompt_words}}),
                  json.dumps({"type": "user_message", "message": prompt_words})]
        for echo in echoes:
            for rc in (1, 0):
                p = self.provider(runner=fake_cli(exec_rc=rc, exec_out=echo, exec_err="",
                                                  write_png=False))
                with self.assertRaises(ProviderReviewRequiredError, msg=echo):
                    p.generate(req(width=1024, height=1024, prompt=prompt_words), "g" * 64)
        # The same words on stderr (the CLI's error channel) do halt as quota.
        p = self.provider(runner=fake_cli(exec_rc=1, exec_out=prompt_words,
                                          exec_err="usage limit reached", write_png=False))
        with self.assertRaises(QuotaExhaustedError):
            p.generate(R1024, "g" * 64)

    def test_real_runner_captures_stderr_separately(self):
        code = "import sys; print('out-line'); print('err-line', file=sys.stderr)"
        result = cp._default_runner([sys.executable, "-c", code], None, cp.sanitized_env(), 30)
        self.assertIn("out-line", result.output)
        self.assertNotIn("err-line", result.output)
        self.assertIn("err-line", result.stderr)

    def test_missing_cli_does_not_consume_attempt(self):
        p = self.provider(which=lambda name: None, runner=fake_cli())
        with self.assertRaises(CliUnavailableError) as ctx:
            p.generate(R1024, "e" * 64)
        self.assertFalse(ctx.exception.attempt_consumed)

    def test_other_credentials_stripped_and_redacted(self):
        seen = []
        env = {"PATH": "x", "GH_TOKEN": "ghp_" + "A" * 36, "MY_SERVICE_SECRET": "v",
               "AWS_SECRET_ACCESS_KEY": "w", "USERPROFILE": "C:/Users/test"}
        p = self.provider(runner=fake_cli(seen=seen), base_env=env)
        p.preflight()
        self.assertEqual(set(seen[0][2]), {"PATH", "USERPROFILE"})

    def test_env_is_allow_listed(self):
        seen = []
        env = {"PATH": "x", "SYSTEMROOT": "C:/Windows", "TEMP": "t", "TMP": "t",
               "APPDATA": "a", "LOCALAPPDATA": "l", "HOME": "h",
               "HTTPS_PROXY": "http://proxy:8080", "HTTP_PROXY": "http://u:pw@proxy:8080",
               "OPENAI_KEY": "k1", "AZURE_OPENAI_KEY": "k2", "MY_TOKEN": "t", "FOO_SECRET": "s",
               "BAR_PAT": "p", "CODEX_HOME": "c", "OPENAI_BASE_URL": "u", "RANDOM_VAR": "r",
               "DB_PASSWORD": "pw", "SERVICE_AUTH": "a"}
        p = self.provider(runner=fake_cli(seen=seen), base_env=env)
        p.preflight()
        self.assertEqual(set(seen[0][2]), {"PATH", "SYSTEMROOT", "TEMP", "TMP", "APPDATA",
                                           "LOCALAPPDATA", "HOME", "HTTPS_PROXY"})
        self.assertEqual(set(cp.sanitized_env({"Path": "x", "AZURE_OPENAI_KEY": "k"})),
                         {"Path"})
        text = redact("gh ghp_%s pat github_pat_%s aws AKIA%s" % ("A" * 36, "B" * 40, "C" * 16))
        for leaked in ("A" * 36, "B" * 40, "AKIA" + "C" * 16):
            self.assertNotIn(leaked, text)

    def test_success_exit_without_png_stops_for_review(self):
        p = self.provider(runner=fake_cli(write_png=False))
        with self.assertRaises(ProviderReviewRequiredError) as ctx:
            p.generate(R1024, "c" * 64)
        self.assertTrue(ctx.exception.attempt_consumed)

    def test_exec_timeout_stops_for_review(self):
        def runner(args, stdin, env, timeout):
            if "login" in args:
                return RunResult(0, "Logged in using ChatGPT")
            raise ProviderTransientError("Codex CLI timed out after 1s")
        p = self.provider(runner=runner)
        with self.assertRaises(ProviderReviewRequiredError) as ctx:
            p.generate(R1024, "c" * 64)
        self.assertTrue(ctx.exception.attempt_consumed)

    def test_non_native_size_refused_before_any_cli_call(self):
        seen = []
        p = self.provider(runner=fake_cli(seen=seen))
        for w, h in ((4, 4), (512, 512), (1024, 1023), (2048, 2048)):
            with self.assertRaises(SizeNotNativeError) as ctx:
                p.generate(req(width=w, height=h), "c" * 64)
            self.assertFalse(ctx.exception.attempt_consumed)
        self.assertEqual(seen, [])
        self.assertEqual(CodexCliProvider.native_sizes, CODEX_NATIVE_SIZES)

    def test_e2e_real_adapter_invalid_png_reviews_and_halts_queue(self):
        """CodexCliProvider + fake CLI + queue: a wrong-size PNG is never retried."""
        seen = []
        base = Path(self.tmp.name)
        queue = ImageGenQueue(base / "q-e2e").init()  # real native-size policy
        a = queue.enqueue(R1024, catalog=self.catalog, route_profile="Coral_Rescue",
                          max_attempts=3)
        b = queue.enqueue(req(key="tile.b", width=1024, height=1024), catalog=self.catalog,
                          route_profile="Coral_Rescue")
        # fake_cli writes a 4x4 result.png for a 1024x1024 request.
        p = self.provider(runner=fake_cli(seen=seen))
        summary = queue.run(p, catalog=self.catalog, route_profile="Coral_Rescue")
        exec_calls = [args for args, _stdin, _env in seen if "exec" in args]
        self.assertEqual(len(exec_calls), 1)
        self.assertEqual((summary["stopped_reason"], summary["needs_review"]),
                         ("PROVIDER_OUTPUT_INVALID", 1))
        row = queue.get(a["request_hash"])
        self.assertEqual((row["status"], row["attempts"], row["last_error"]),
                         ("NEEDS_REVIEW", 1, "PROVIDER_OUTPUT_INVALID"))
        later = queue.get(b["request_hash"])
        self.assertEqual((later["status"], later["attempts"]), ("PENDING", 0))
        self.assertFalse(any(queue.drafts.rglob("*.png")))
        # A second run does not revive the reviewed job; only the pending one is tried.
        seen.clear()
        queue.run(p, catalog=self.catalog, route_profile="Coral_Rescue")
        self.assertEqual(queue.get(a["request_hash"])["status"], "NEEDS_REVIEW")
        self.assertEqual(queue.get(a["request_hash"])["attempts"], 1)

    def test_secrets_never_reach_logs_errors_or_queue(self):
        noisy = ('{"access_token":"%s"} Authorization: Bearer abcdefghijklmnop %s '
                 'eyJhbGciOiJI.eyJzdWIiOiIx.c2lnbmF0dXJl' % (SECRET, SECRET))
        p = self.provider(runner=fake_cli(exec_out=noisy))
        p.generate(R1024, "d" * 64)
        log_text = "".join(f.read_text(encoding="utf-8") for f in self.logs.iterdir())
        for secret in (SECRET, "abcdefghijklmnop", "eyJhbGciOiJI.eyJzdWIiOiIx"):
            self.assertNotIn(secret, log_text)
        self.assertIn("[REDACTED]", log_text)
        self.assertNotIn(SECRET, redact("key=" + SECRET))
        # Through the queue: a failing provider leaves only typed codes in SQLite.
        base = Path(self.tmp.name)
        queue = ImageGenQueue(base / "q").init()
        job = queue.enqueue(R1024, catalog=self.catalog, route_profile="Coral_Rescue")
        failing = self.provider(runner=fake_cli(exec_rc=3, exec_out=noisy, write_png=False))
        summary = queue.run(failing, catalog=self.catalog, route_profile="Coral_Rescue")
        self.assertEqual(summary["stopped_reason"], "PROVIDER_STOP_REVIEW")
        self.assertEqual(queue.get(job["request_hash"])["status"], "NEEDS_REVIEW")
        raw = queue.db_path.read_bytes()
        self.assertNotIn(SECRET.encode(), raw)
        self.assertNotIn(b"abcdefghijklmnop", raw)

    def test_real_subprocess_runner_timeout_and_missing_executable(self):
        with self.assertRaises(ProviderTransientError):
            cp._default_runner([sys.executable, "-c", "import time; time.sleep(10)"],
                               None, cp.sanitized_env(), 1)
        with self.assertRaises(CliUnavailableError):
            cp._default_runner([str(Path(self.tmp.name) / "no-such-codex.exe")],
                               None, cp.sanitized_env(), 5)


if __name__ == "__main__":
    unittest.main()

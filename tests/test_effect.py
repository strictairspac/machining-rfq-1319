import json
import subprocess
import sys
import time
import http.client
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event, Thread
from uuid import uuid4

from app.access import Actor
from app.domain.contracts import POLICY
from app.errors import BusinessError, Missing
from app.http_api import create_server
from app.jsoncodec import dump
from app.service import CatalogService
from tests.support import CatalogCase, PUBLISHER, VIEWER

VIEW_TOKEN = "effect-viewer-token-0001"
EDIT_TOKEN = "effect-editor-token-0002"
PUBLISH_TOKEN = "effect-publisher-token-0003"


def publish_next(case, marker, expected=None):
    """Stage a marker policy and publish it on top of the live generation."""
    expected = case.catalog.status()["generation"] if expected is None else expected
    staged = case.edit("stage", {"policy": {**POLICY, "effect_marker": marker}},
                       f"effect-stage-{marker}")
    published = case.edit("publish",
                          {"revision": staged["revision"], "expected_generation": expected},
                          f"effect-publish-{marker}")
    return published["generation"]


def insert_exposures(catalog, generation, spec):
    """Insert deterministic impressions and selected feedback in one transaction.

    spec is a list of ``(actor, total_exposures, selected_count, empty_count)``.
    Every selected impression carries one ``selected`` response on ``V-MILL``;
    empty impressions store ``ids == []`` exactly like ``feedback.expose``.
    """
    with catalog.store.transaction(write=True) as db:
        seq = 0
        for actor, total, selected, empty in spec:
            plain = total - selected - empty
            if plain < 0:
                raise ValueError("selected + empty exceeds total")
            blocks = ((selected, True, False), (empty, False, True), (plain, False, False))
            for count, is_selected, is_empty in blocks:
                for _ in range(count):
                    seq += 1
                    impression_id = f"fx-{generation}-{seq:08d}-{uuid4().hex[:8]}"
                    ids = "[]" if is_empty else dump(["V-MILL"])
                    db.execute(
                        "INSERT INTO impressions(id,actor,generation,ids) VALUES (?,?,?,?)",
                        (impression_id, actor, generation, ids))
                    if is_selected:
                        db.execute(
                            "INSERT INTO responses(impression,item,event) VALUES (?,?,?)",
                            (impression_id, "V-MILL", "selected"))


def build_story_fixture(case):
    """The procurement story: buggy non-empty rates 30% -> 70%.

    * buyer-s is the overlapping strong officer with a constant 0.70 all-inquiry
      selection rate in both versions (100 old exposures / 200 new).
    * buyer-w is old-only, weak, and owns 100 of the 400 old inquiries which
      are empty candidate lists.
    The legacy measurements denominator (non-empty only) reports exactly 0.30
    for the old generation and 0.70 for the new one; the effect interface must
    instead report 0.225 -> 0.70 with a zero catalog effect.
    """
    old = case.seed()
    new = publish_next(case, "story-new-catalog")
    insert_exposures(case.catalog, old, [
        ("buyer-s", 100, 70, 0),
        ("buyer-w", 300, 20, 100),
    ])
    insert_exposures(case.catalog, new, [
        ("buyer-s", 200, 140, 0),
    ])
    return old, new


class EffectDecompositionTests(CatalogCase):
    def test_story_trap_separates_composition_from_catalog_effect(self):
        old, new = build_story_fixture(self)

        effect = self.catalog.catalog_effect(PUBLISHER, baseline=old, treatment=new)

        # Headline contract: lift, participant count, exposure count.
        self.assertEqual(effect["baseline_generation"], old)
        self.assertEqual(effect["treatment_generation"], new)
        self.assertAlmostEqual(effect["lift"], 0.475, places=6)
        self.assertEqual(effect["提升"], effect["lift"])
        self.assertEqual(effect["participants"], 2)
        self.assertEqual(effect["participant_count"], 2)
        self.assertEqual(effect["参与人数"], 2)
        self.assertEqual(effect["exposures"], 600)
        self.assertEqual(effect["exposure_count"], 600)
        self.assertEqual(effect["曝光数"], 600)
        self.assertEqual(effect["baseline_exposures"], 400)
        self.assertEqual(effect["treatment_exposures"], 200)

        # Correct denominator includes the 100 empty old inquiries.
        self.assertEqual(effect["baseline"]["selection_rate"], 0.225)
        self.assertEqual(effect["baseline"]["empty_candidates"], 100)
        self.assertEqual(effect["baseline"]["non_selected"], 310)
        self.assertEqual(effect["treatment"]["selection_rate"], 0.7)
        self.assertEqual(effect["treatment"]["empty_candidates"], 0)
        self.assertEqual(effect["baseline"]["participants"], 2)
        self.assertEqual(effect["treatment"]["participants"], 1)
        self.assertEqual(effect["overlap_participants"], 1)

        # Each overlapping officer's own rate is unchanged -> catalog effect ~0;
        # the entire corrected lift is officer composition / trial coverage.
        decomposition = effect["decomposition"]
        self.assertAlmostEqual(decomposition["catalog_effect"], 0.0, places=6)
        self.assertAlmostEqual(decomposition["composition_effect"], 0.475, places=6)
        self.assertAlmostEqual(decomposition["mix_effect"], 0.0, places=6)
        self.assertAlmostEqual(decomposition["cohort_effect"], 0.475, places=6)
        self.assertAlmostEqual(
            decomposition["catalog_effect"] + decomposition["composition_effect"],
            effect["lift"], places=6)
        self.assertEqual(decomposition["identity_residual"], 0.0)

        officer_s = next(row for row in effect["officers"] if row["actor"] == "buyer-s")
        self.assertTrue(officer_s["in_overlap"])
        self.assertEqual(officer_s["baseline"]["selection_rate"], 0.7)
        self.assertEqual(officer_s["treatment"]["selection_rate"], 0.7)
        self.assertEqual(officer_s["rate_delta"], 0.0)
        officer_w = next(row for row in effect["officers"] if row["actor"] == "buyer-w")
        self.assertFalse(officer_w["in_overlap"])
        self.assertIsNone(officer_w["treatment"]["selection_rate"])

        # The legacy measurements view still uses the non-empty denominator and
        # reproduces the misleading 30% -> 70% headline from the story.
        old_measurements = self.catalog.measurements(PUBLISHER, old)
        new_measurements = self.catalog.measurements(PUBLISHER, new)
        self.assertEqual(
            old_measurements["event_impression_rates"]["selected"], 0.3)
        self.assertEqual(
            new_measurements["event_impression_rates"]["selected"], 0.7)

    def test_empty_candidates_and_non_selected_each_count_as_one_inquiry(self):
        old = self.seed()
        new = publish_next(self, "denominator")
        # Old: two empty-candidate inquiries plus one selected inquiry.
        insert_exposures(self.catalog, old, [("buyer-a", 3, 1, 2)])
        # New: one selected, one opened-but-not-selected, one empty.
        with self.catalog.store.transaction(write=True) as db:
            db.execute("INSERT INTO impressions(id,actor,generation,ids) VALUES (?,?,?,?)",
                       ("imp-new-selected", "buyer-a", new, dump(["V-MILL"])))
            db.execute("INSERT INTO responses(impression,item,event) VALUES (?,?,?)",
                       ("imp-new-selected", "V-MILL", "selected"))
            db.execute("INSERT INTO impressions(id,actor,generation,ids) VALUES (?,?,?,?)",
                       ("imp-new-opened", "buyer-a", new, dump(["V-MILL"])))
            db.execute("INSERT INTO responses(impression,item,event) VALUES (?,?,?)",
                       ("imp-new-opened", "V-MILL", "opened"))
            db.execute("INSERT INTO impressions(id,actor,generation,ids) VALUES (?,?,?,?)",
                       ("imp-new-empty", "buyer-a", new, dump([])))

        effect = self.catalog.catalog_effect(PUBLISHER, baseline=old, treatment=new)
        self.assertEqual(effect["baseline"]["exposures"], 3)
        self.assertEqual(effect["baseline"]["selected"], 1)
        self.assertEqual(effect["baseline"]["empty_candidates"], 2)
        self.assertEqual(effect["baseline"]["selection_rate"], round(1 / 3, 6))
        self.assertEqual(effect["treatment"]["exposures"], 3)
        self.assertEqual(effect["treatment"]["selected"], 1)
        self.assertEqual(effect["treatment"]["empty_candidates"], 1)
        self.assertEqual(effect["treatment"]["selection_rate"], round(1 / 3, 6))
        self.assertEqual(effect["lift"], 0.0)

    def test_same_exposure_feedback_retry_is_counted_once(self):
        generation = self.seed()
        with self.catalog.store.transaction(write=True) as db:
            db.execute("INSERT INTO impressions(id,actor,generation,ids) VALUES (?,?,?,?)",
                       ("imp-retry-1", VIEWER.name, generation, dump(["V-MILL"])))
        payload = {"impression_id": "imp-retry-1", "item_id": "V-MILL", "event": "selected"}
        self.assertTrue(self.catalog.add_feedback(VIEWER, payload)["recorded"])
        self.assertFalse(self.catalog.add_feedback(VIEWER, payload)["recorded"])

        with self.catalog.store.transaction() as db:
            response_rows = db.execute("SELECT COUNT(*) FROM responses").fetchone()[0]
        self.assertEqual(response_rows, 1)

        effect = self.catalog.catalog_effect(VIEWER, baseline=generation, treatment=generation)
        self.assertEqual(effect["baseline"]["exposures"], 1)
        self.assertEqual(effect["treatment"]["exposures"], 1)
        self.assertEqual(effect["exposure_count"], 2)
        self.assertEqual(effect["treatment"]["selected"], 1)
        self.assertEqual(effect["lift"], 0.0)
        self.assertEqual(effect["decomposition"]["catalog_effect"], 0.0)

    def test_concurrent_identical_feedback_retries_do_not_double_count(self):
        generation = self.seed()
        with self.catalog.store.transaction(write=True) as db:
            db.execute("INSERT INTO impressions(id,actor,generation,ids) VALUES (?,?,?,?)",
                       ("imp-retry-concurrent", VIEWER.name, generation, dump(["V-MILL"])))
        payload = {"impression_id": "imp-retry-concurrent", "item_id": "V-MILL",
                   "event": "selected"}
        gate = Barrier(4)

        def record(_):
            gate.wait(timeout=5)
            return self.catalog.add_feedback(VIEWER, payload)["recorded"]

        with ThreadPoolExecutor(max_workers=4) as pool:
            recorded = list(pool.map(record, range(4)))
        self.assertEqual(sum(1 for saved in recorded if saved), 1)
        effect = self.catalog.catalog_effect(PUBLISHER, baseline=generation, treatment=generation)
        self.assertEqual(effect["treatment"]["selected"], 1)
        self.assertEqual(effect["treatment"]["exposures"], 1)

    def test_genuine_catalog_effect_is_isolated_from_composition(self):
        old = self.seed()
        new = publish_next(self, "real-improvement")
        # Same officers, same exposure weights; every officer improves.
        insert_exposures(self.catalog, old, [
            ("buyer-a", 100, 40, 0),
            ("buyer-b", 100, 10, 0),
        ])
        insert_exposures(self.catalog, new, [
            ("buyer-a", 100, 80, 0),
            ("buyer-b", 100, 30, 0),
        ])
        effect = self.catalog.catalog_effect(PUBLISHER, baseline=old, treatment=new)
        # R0 = 50/200 = .25, R1 = 110/200 = .55 -> lift .30.
        self.assertAlmostEqual(effect["lift"], 0.30, places=6)
        decomposition = effect["decomposition"]
        self.assertAlmostEqual(decomposition["catalog_effect"], 0.30, places=6)
        self.assertAlmostEqual(decomposition["composition_effect"], 0.0, places=6)
        self.assertAlmostEqual(decomposition["mix_effect"], 0.0, places=6)
        self.assertAlmostEqual(
            decomposition["catalog_effect"] + decomposition["composition_effect"],
            effect["lift"], places=6)

    def test_overlap_weight_shift_with_unchanged_rates_is_pure_composition(self):
        old = self.seed()
        new = publish_next(self, "mix-shift")
        # Constant per-officer rates (A=.8, B=.2) but exposure shares flip.
        insert_exposures(self.catalog, old, [
            ("buyer-a", 100, 80, 0),
            ("buyer-b", 300, 60, 0),
        ])
        insert_exposures(self.catalog, new, [
            ("buyer-a", 300, 240, 0),
            ("buyer-b", 100, 20, 0),
        ])
        effect = self.catalog.catalog_effect(PUBLISHER, baseline=old, treatment=new)
        # R0 = 140/400 = .35; R1 = 260/400 = .65.
        self.assertAlmostEqual(effect["lift"], 0.30, places=6)
        decomposition = effect["decomposition"]
        self.assertAlmostEqual(decomposition["catalog_effect"], 0.0, places=6)
        self.assertAlmostEqual(decomposition["mix_effect"], 0.30, places=6)
        self.assertAlmostEqual(decomposition["composition_effect"], 0.30, places=6)
        self.assertAlmostEqual(
            decomposition["catalog_effect"] + decomposition["composition_effect"],
            effect["lift"], places=6)

    def test_disjoint_officer_cohorts_attribute_all_lift_to_composition(self):
        old = self.seed()
        new = publish_next(self, "disjoint-cohorts")
        # Old catalog only serves weak officer-w; new trial only strong officer-s;
        # no overlapping officer, so a catalog effect cannot be identified.
        insert_exposures(self.catalog, old, [("buyer-w", 100, 10, 20)])
        insert_exposures(self.catalog, new, [("buyer-s", 100, 80, 0)])
        effect = self.catalog.catalog_effect(PUBLISHER, baseline=old, treatment=new)
        # R0 = 10/100 = .10 (empties included), R1 = .80 -> lift .70.
        self.assertAlmostEqual(effect["lift"], 0.70, places=6)
        self.assertEqual(effect["overlap_participants"], 0)
        decomposition = effect["decomposition"]
        self.assertAlmostEqual(decomposition["catalog_effect"], 0.0, places=6)
        self.assertAlmostEqual(decomposition["mix_effect"], 0.0, places=6)
        self.assertAlmostEqual(decomposition["cohort_effect"], 0.70, places=6)
        self.assertAlmostEqual(decomposition["composition_effect"], 0.70, places=6)
        self.assertEqual(decomposition["identity_residual"], 0.0)

    def test_default_pair_is_current_release_and_its_parent(self):
        old = self.seed()
        new = publish_next(self, "default-pair")
        effect = self.catalog.catalog_effect(PUBLISHER)
        self.assertEqual((effect["baseline_generation"], effect["treatment_generation"]),
                         (old, new))
        # A single generation selects it as treatment and its parent as baseline.
        single = self.catalog.catalog_effect(PUBLISHER, {"generation": new})
        self.assertEqual((single["baseline_generation"], single["treatment_generation"]),
                         (old, new))

    def test_same_generation_comparison_is_zero(self):
        generation = self.seed()
        insert_exposures(self.catalog, generation, [("buyer-a", 10, 3, 1)])
        effect = self.catalog.catalog_effect(PUBLISHER, baseline=generation, treatment=generation)
        self.assertEqual(effect["lift"], 0.0)
        self.assertEqual(effect["decomposition"]["catalog_effect"], 0.0)
        self.assertEqual(effect["decomposition"]["composition_effect"], 0.0)

    def test_missing_release_and_invalid_parameters_are_structured_errors(self):
        self.seed()
        with self.assertRaises(Missing):
            self.catalog.catalog_effect(PUBLISHER, baseline=9999, treatment=1)
        with self.assertRaises(BusinessError):
            self.catalog.catalog_effect(PUBLISHER,
                                        {"baseline_generation": "not-a-number", "treatment_generation": 1})
        with self.assertRaises(BusinessError):
            self.catalog.catalog_effect(PUBLISHER, {"baseline_generation": True, "treatment_generation": 1})

    def test_effect_requires_a_published_catalog(self):
        fresh = CatalogService(self.database)
        with self.assertRaises(Missing):
            fresh.catalog_effect(PUBLISHER)

    def test_viewer_role_can_read_effect(self):
        old, new = build_story_fixture(self)
        effect = self.catalog.catalog_effect(VIEWER, baseline=old, treatment=new)
        self.assertEqual(effect["exposure_count"], 600)


class EffectHttpTests(CatalogCase):
    def setUp(self):
        super().setUp()
        tokens = {VIEW_TOKEN: VIEWER,
                  EDIT_TOKEN: Actor("effect-editor", "editor"),
                  PUBLISH_TOKEN: PUBLISHER}
        self.server = create_server(("127.0.0.1", 0), self.catalog, tokens)
        self.thread = Thread(target=self.server.serve_forever,
                             kwargs={"poll_interval": 0.02}, daemon=True)
        self.thread.start()
        self.addCleanup(self.close_server)

    def close_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)

    def request(self, verb, path, token=None, body=None):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        if body is not None:
            headers["Content-Type"] = "application/json"
        client = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            client.request(verb, path, json.dumps(body) if body is not None else None, headers)
            response = client.getresponse()
            return response.status, dict(response.getheaders()), json.loads(response.read())
        finally:
            client.close()

    def test_http_contract_routes_aliases_auth_and_validation(self):
        old, new = build_story_fixture(self)
        query = f"/v1/effect?baseline_generation={old}&treatment_generation={new}"

        status, _, body = self.request("GET", query, PUBLISH_TOKEN)
        self.assertEqual(status, 200)
        self.assertEqual(body["lift"], 0.475)
        self.assertEqual(body["participant_count"], 2)
        self.assertEqual(body["exposure_count"], 600)
        self.assertAlmostEqual(body["decomposition"]["catalog_effect"], 0.0, places=6)

        # Alternative path and short alias query keys.
        status, _, alias = self.request(
            "GET", f"/v1/catalog-effect?old_generation={old}&new_generation={new}", PUBLISH_TOKEN)
        self.assertEqual(status, 200)
        self.assertEqual(alias["lift"], body["lift"])
        status, _, alias2 = self.request(
            "GET", f"/v1/measurements/effect?baseline={old}&treatment={new}", VIEW_TOKEN)
        self.assertEqual(status, 200)
        self.assertEqual(alias2["exposure_count"], 600)

        # POST with JSON alias keys is available to the viewer role too.
        status, _, posted = self.request(
            "POST", "/v1/effect", VIEW_TOKEN, {"old": old, "new": new})
        self.assertEqual(status, 200)
        self.assertEqual(posted["treatment_generation"], new)

        # Additional route aliases and flattened field conventions.
        status, _, compared = self.request(
            "GET", f"/v1/compare?baseline_generation={old}&treatment_generation={new}",
            PUBLISH_TOKEN)
        self.assertEqual(status, 200)
        self.assertEqual(compared["catalog_effect"], 0.0)
        self.assertAlmostEqual(compared["composition_effect"], 0.475, places=6)
        self.assertEqual(compared["impressions"], 600)
        self.assertEqual(compared["baseline"]["impressions"], 400)
        self.assertEqual(compared["treatment"]["selected_rate"], 0.7)
        self.assertEqual(compared["baseline_selection_rate"], 0.225)

        # Authentication and structured validation.
        self.assertEqual(self.request("GET", query)[0], 401)
        status, _, missing = self.request(
            "GET", f"/v1/effect?baseline_generation={old}&treatment_generation=99999",
            PUBLISH_TOKEN)
        self.assertEqual(status, 404)
        self.assertIn("error", missing)
        status, _, bad = self.request(
            "GET", f"/v1/effect?baseline_generation=nope&treatment_generation={new}",
            PUBLISH_TOKEN)
        self.assertEqual(status, 400)
        self.assertIn("error", bad)

    def test_5000_exposures_20_concurrent_requests_under_200ms_each(self):
        old = self.seed()
        new = publish_next(self, "perf-5000")
        spec = [("buyer-%02d" % i, 250, 100, 0) for i in range(10)]
        insert_exposures(self.catalog, old, spec)
        insert_exposures(self.catalog, new, spec)

        path = f"/v1/effect?baseline_generation={old}&treatment_generation={new}"
        status, _, warm = self.request("GET", path, PUBLISH_TOKEN)
        self.assertEqual(status, 200)
        self.assertEqual(warm["exposure_count"], 5000)

        workers = 20
        gate = Barrier(workers)

        def call(_index):
            gate.wait(timeout=10)
            start = time.perf_counter()
            status, _, body = self.request("GET", path, PUBLISH_TOKEN)
            elapsed = time.perf_counter() - start
            return elapsed, status, body

        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(call, range(workers)))

        self.assertEqual(len(results), workers)
        for elapsed, status, body in results:
            self.assertEqual(status, 200)
            self.assertEqual(body["exposure_count"], 5000)
            self.assertAlmostEqual(body["lift"], 0.0, places=6)
            self.assertLessEqual(elapsed, 0.2,
                                 f"single comparison took {elapsed * 1000:.1f} ms")
        slowest = max(elapsed for elapsed, _, _ in results)
        print(f"\n[perf] 20 concurrent comparisons over 5000 exposures: "
              f"slowest end-to-end {slowest * 1000:.2f} ms")

    def test_concurrent_publish_and_rollback_never_mix_version_feedback(self):
        old = self.seed()
        gen_two = publish_next(self, "switch-two")
        gen_three = publish_next(self, "switch-three", expected=gen_two)
        insert_exposures(self.catalog, old, [("buyer-s", 100, 70, 0),
                                             ("buyer-w", 300, 20, 100)])
        insert_exposures(self.catalog, gen_two, [("buyer-s", 200, 140, 0)])
        insert_exposures(self.catalog, gen_three, [("buyer-s", 50, 25, 5)])

        pinned_path = f"/v1/effect?baseline_generation={old}&treatment_generation={gen_two}"
        status, _, pinned_before = self.request("GET", pinned_path, PUBLISH_TOKEN)
        self.assertEqual(status, 200)
        pinned_fingerprint = json.dumps(pinned_before, sort_keys=True)

        errors = []
        observed_current = []
        stop = Event()

        def reader(index):
            try:
                for _ in range(10):
                    status, _, body = self.request("GET", pinned_path, PUBLISH_TOKEN)
                    if status != 200:
                        errors.append(("pinned-status", status, body))
                        return
                    if json.dumps(body, sort_keys=True) != pinned_fingerprint:
                        errors.append(("pinned-response-changed", index))
                        return
                    status, _, current_pair = self.request("GET", "/v1/effect", PUBLISH_TOKEN)
                    if status != 200:
                        errors.append(("default-status", status, current_pair))
                        return
                    decomposition = current_pair["decomposition"]
                    lhs = (current_pair["lift"] or 0.0)
                    rhs = (decomposition["catalog_effect"] or 0.0) + \
                          (decomposition["composition_effect"] or 0.0)
                    if abs(lhs - rhs) > 1e-5:
                        errors.append(("decomposition-identity", current_pair))
                        return
                    observed_current.append(current_pair["treatment_generation"])
            except Exception as exc:  # pragma: no cover - reported as failure
                errors.append(repr(exc))

        def switcher():
            current = self.catalog.status()["generation"]
            for i in range(6):
                target = gen_two if i % 2 == 0 else gen_three
                updated = self.catalog.edit(
                    PUBLISHER, "rollback",
                    {"expected_generation": current, "target_generation": target},
                    f"storm-rollback-{i}")
                current = updated["generation"]
                time.sleep(0.005)
            stop.set()
            return current

        with ThreadPoolExecutor(max_workers=9) as pool:
            readers = [pool.submit(reader, i) for i in range(8)]
            switch_future = pool.submit(switcher)
            for future in readers:
                future.result(timeout=60)
            final_generation = switch_future.result(timeout=60)

        self.assertEqual(errors, [])
        self.assertGreaterEqual(final_generation, gen_three + 6)
        # Readers observed the moving live pointer at least once during switches.
        self.assertTrue(any(gen > gen_three for gen in observed_current))


class EffectCliTests(CatalogCase):
    def run_cli(self, *args):
        return subprocess.run([sys.executable, "-m", "app", "--db", str(self.database),
                               "--role", "publisher", *args],
                              capture_output=True, text=True, timeout=15, cwd="/workspace")

    def test_cli_effect_prints_headline_numbers(self):
        old, new = build_story_fixture(self)
        result = self.run_cli("effect", str(old), str(new))
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["baseline_generation"], old)
        self.assertEqual(report["treatment_generation"], new)
        self.assertEqual(report["lift"], 0.475)
        self.assertEqual(report["participant_count"], 2)
        self.assertEqual(report["exposure_count"], 600)

    def test_cli_effect_defaults_to_current_pair(self):
        old = self.seed()
        new = publish_next(self, "cli-default")
        result = self.run_cli("effect")
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual((report["baseline_generation"], report["treatment_generation"]),
                         (old, new))

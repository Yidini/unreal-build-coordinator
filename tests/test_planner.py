import copy
import json
from pathlib import Path
import random
import subprocess
import sys
import unittest

import build_coordinator as bc

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = (ROOT / "examples/studio.json").read_text(encoding="utf-8")


def worker(name="one", **fields):
    return dict({"name": name, "capacity": 2, "supports": ["test/windows"]}, **fields)


def job(name="first", **fields):
    return dict({"id": name, "lane": "test", "platform": "windows", "minutes": 5}, **fields)


def manifest(workers=None, jobs=None):
    return json.dumps({
        "version": 1,
        "workers": [worker()] if workers is None else workers,
        "jobs": [job()] if jobs is None else jobs,
    })


def run_cli(*args, data=None):
    return subprocess.run(
        [sys.executable, "-B", str(ROOT / "build_coordinator.py"), *args],
        input=data, capture_output=True, encoding="utf-8", timeout=10, cwd=ROOT,
    )


class ScheduleTests(unittest.TestCase):
    def test_studio_example(self):
        result = bc.plan(EXAMPLE)
        self.assertEqual(result["finish_min"], 53)
        self.assertEqual(result["job_count"], 8)
        self.assertEqual(
            {row["worker"]: [(j["id"], j["start_min"], j["end_min"]) for j in row["jobs"]]
             for row in result["workers"]},
            {"cedar": [("editor", 5, 35), ("forest", 35, 53), ("icons", 35, 45)],
             "fir": [("codec", 0, 8), ("paths", 0, 7), ("server", 8, 30)],
             "maple": [("desert", 0, 20), ("audio", 20, 30)]},
        )

    def test_no_cross_product_of_lane_and_platform(self):
        workers = [worker("a", supports=["test/linux", "compile/windows"]), worker("b")]
        self.assertEqual(bc.matrix(bc.plan(manifest(workers)))["include"][0]["worker"], "b")

    def test_job_with_one_option_reserves_its_worker_first(self):
        workers = [worker("a", capacity=1, tags=["gpu"]), worker("b", capacity=1)]
        jobs = [job("long", minutes=50), job("special", minutes=2, requires=["gpu"])]
        result = bc.plan(manifest(workers, jobs))
        self.assertEqual(result["finish_min"], 50)
        self.assertEqual(result["workers"][0]["jobs"][0]["id"], "special")

    def test_parallel_work_respects_all_slots(self):
        jobs = [job("a", minutes=6), job("b", minutes=4), job("c", minutes=1, slots=2)]
        w = bc.plan(manifest(jobs=jobs))["workers"][0]
        self.assertEqual([j["start_min"] for j in w["jobs"]], [0, 0, 6])
        self.assertEqual((w["peak_slots"], w["slot_minutes"]), (2, 12))

    def test_find_fit_at_exact_boundary_or_after_gap(self):
        events = {3: 1, 8: 1, 11: -2, 15: 2, 20: -2}
        machine = bc.Worker("w", 2, frozenset(), frozenset(), 3, 100)
        self.assertEqual(bc._first_fit(machine, events, 1, 5), 3)
        self.assertEqual(bc._first_fit(machine, events, 2, 4), 11)
        self.assertEqual(bc._first_fit(machine, events, 2, 5), 20)

    def test_duration_is_rounded_up_and_ready_time_matters(self):
        result = bc.plan(manifest([worker("a", speed_pct=200, ready_min=3), worker("b")]))
        self.assertEqual(result["workers"][1]["jobs"][0]["end_min"], 5)
        fast = bc.plan(manifest([worker(speed_pct=200)]))
        self.assertEqual(fast["finish_min"], 3)

    def test_ties_and_idle_workers(self):
        result = bc.plan(manifest([worker("z"), worker("a")]))
        self.assertEqual(bc.matrix(result)["include"][0]["worker"], "a")
        self.assertEqual(len(bc.matrix(result)["include"]), 1)
        self.assertIn("idle", bc.timeline(result))

    def test_order_does_not_change_plan(self):
        data = json.loads(EXAMPLE)
        for key in ("workers", "jobs"):
            data[key].reverse()
        for w in data["workers"]:
            w["supports"].reverse()
        self.assertEqual(bc.plan(json.dumps(data)), bc.plan(EXAMPLE))

    def test_seeded_assignments_obey_constraints_and_capacity(self):
        rng = random.Random(141)
        for _ in range(30):
            workers = [worker(str(i), capacity=rng.randint(1, 4), speed_pct=rng.randint(60, 180),
                              ready_min=rng.randint(0, 12)) for i in range(4)]
            jobs = []
            for i in range(24):
                eligible = rng.sample(workers, rng.randint(1, 4))
                jobs.append(job(str(i), minutes=rng.randint(1, 15),
                                slots=rng.randint(1, max(w["capacity"] for w in eligible)),
                                allowed=[w["name"] for w in eligible]))
            result = bc.plan(manifest(workers, jobs))
            seen = []
            for w in result["workers"]:
                load = [0] * result["finish_min"]
                for j in w["jobs"]:
                    seen.append(j["id"])
                    self.assertIn(w["worker"], jobs[int(j["id"])]["allowed"])
                    self.assertGreaterEqual(j["start_min"], w["ready_min"])
                    self.assertGreater(j["end_min"], j["start_min"])
                    for minute in range(j["start_min"], j["end_min"]):
                        load[minute] += j["slots"]
                self.assertLessEqual(max(load), w["capacity"])
                self.assertEqual(max(load), w["peak_slots"])
                self.assertEqual(sum(load), w["slot_minutes"])
            self.assertCountEqual(seen, [j["id"] for j in jobs])


class ValidationTests(unittest.TestCase):
    def test_schema_and_types(self):
        base = json.loads(manifest())
        for section, name, value in (
            ("workers", "capacity", True), ("workers", "speed_pct", 0),
            ("workers", "supports", ["windows"]), ("workers", "ready_min", -1),
            ("workers", "tags", ["gpu", "gpu"]), ("jobs", "minutes", 2.5),
            ("jobs", "slots", 0), ("jobs", "id", "bad name"), ("jobs", "requires", "gpu"),
            ("jobs", "allowed", []), ("jobs", "allowed", ["missing"]), ("jobs", "slot", 3),
            ("jobs", "command", "noop"),
        ):
            with self.subTest(section=section, name=name, value=value):
                doc = copy.deepcopy(base)
                doc[section][0][name] = value
                with self.assertRaises(bc.ManifestError):
                    bc.plan(json.dumps(doc))

    def test_duplicate_names_and_keys(self):
        for source in [manifest([worker(), worker()]), manifest(jobs=[job(), job()]),
                       manifest().replace('"version": 1', '"version": 1, "version": 1')]:
            with self.assertRaisesRegex(bc.ManifestError, "duplicate"):
                bc.plan(source)

    def test_empty_or_unsupported_manifest(self):
        for source in ["[]", "{}", manifest([]), manifest(jobs=[]),
                       manifest().replace('"version": 1', '"version": 2')]:
            with self.assertRaises(bc.ManifestError):
                bc.plan(source)

    def test_all_incompatible_jobs_are_reported(self):
        with self.assertRaises(bc.ManifestError) as exc:
            bc.plan(manifest(jobs=[job("many", slots=3), job("special", requires=["gpu"])]))
        self.assertIn("many", str(exc.exception))
        self.assertIn("special", str(exc.exception))


class CliTests(unittest.TestCase):
    def test_no_partial_matrix_on_failure(self):
        result = run_cli("examples/blocked.json", "--format", "matrix")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")
        for reason in ["lighting", "missing gpu", "needs 2 slots", "unsupported test/linux"]:
            self.assertIn(reason, result.stderr)

    def test_stdin_with_bom_and_matrix(self):
        result = run_cli("-", "--format", "matrix", data="\ufeff" + EXAMPLE)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), bc.matrix(bc.plan(EXAMPLE)))
        self.assertEqual(len(result.stdout.splitlines()), 1)

    def test_json_matches_api(self):
        result = run_cli("examples/studio.json", "--format", "json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), bc.plan(EXAMPLE))

    def test_invalid_input_without_traceback(self):
        for result in [run_cli("-", data="{"), run_cli("absent.json")]:
            self.assertEqual(result.returncode, 2)
            self.assertNotIn("Traceback", result.stderr)


if __name__ == "__main__":
    unittest.main()

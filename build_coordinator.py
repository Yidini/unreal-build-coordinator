"""Plan independent Unreal build and test jobs. No runner, shell, or network access."""

from __future__ import annotations

import argparse
from collections import defaultdict
from dataclasses import dataclass
import json
from pathlib import Path
import re
import sys


class ManifestError(ValueError):
    """A malformed or unschedulable manifest."""


def _unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ManifestError(f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def _fields(value, context, required, optional=()):
    if not isinstance(value, dict):
        raise ManifestError(f"{context} must be an object")
    missing = set(required) - value.keys()
    unknown = value.keys() - set(required) - set(optional)
    if missing:
        raise ManifestError(f"{context} missing {', '.join(sorted(missing))}")
    if unknown:
        raise ManifestError(f"{context} unknown field {', '.join(sorted(unknown))}")


def _number(value, context, minimum=1):
    # bool is a subclass of int in Python. A true capacity is likely a typo.
    if type(value) is not int or not minimum <= value <= 1_000_000:
        raise ManifestError(f"{context} must be an integer from {minimum} to 1000000")
    return value


def _label(value, context):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", value):
        raise ManifestError(f"{context} requires a short alphanumeric label (also permits . _ -)")
    return value


def _list(value, context, required=False):
    if not isinstance(value, list) or (required and not value):
        kind = "a nonempty array" if required else "an array"
        raise ManifestError(f"{context} must be {kind}")
    return value


def _labels(value, context, *, pairs=False, required=False):
    labels = set()
    for item in _list(value, context, required):
        if pairs:
            if not isinstance(item, str) or item.count("/") != 1:
                raise ManifestError(f"{context} expects lane/platform strings")
            for part in item.split("/"):
                _label(part, context)
        else:
            _label(item, context)
        if item in labels:
            raise ManifestError(f"{context} duplicate value {item!r}")
        labels.add(item)
    return frozenset(labels)


@dataclass(frozen=True)
class Worker:
    name: str
    capacity: int
    supports: frozenset[str]
    tags: frozenset[str]
    ready_min: int
    speed_pct: int


@dataclass(frozen=True)
class Job:
    id: str
    lane: str
    platform: str
    minutes: int
    slots: int
    requires: frozenset[str]
    allowed: frozenset[str]

    def duration(self, worker):
        # Ceiling division keeps the plan on whole-minute boundaries.
        return (self.minutes * 100 + worker.speed_pct - 1) // worker.speed_pct

    def conflicts(self, worker):
        reasons = []
        pair = f"{self.lane}/{self.platform}"
        if pair not in worker.supports:
            reasons.append(f"unsupported {pair}")
        if self.slots > worker.capacity:
            reasons.append(f"needs {self.slots} slots, has {worker.capacity}")
        if self.requires - worker.tags:
            reasons.append("missing " + ", ".join(sorted(self.requires - worker.tags)))
        if worker.name not in self.allowed:
            reasons.append("outside allowlist")
        return reasons


def parse_manifest(text):
    doc = json.loads(text.lstrip("\ufeff"), object_pairs_hook=_unique_keys)
    _fields(doc, "manifest", ("version", "workers", "jobs"))
    if type(doc["version"]) is not int or doc["version"] != 1:
        raise ManifestError("expected manifest version 1")
    workers = {}
    for i, w in enumerate(_list(doc["workers"], "workers", True)):
        where = f"workers[{i}]"
        _fields(w, where, ("name", "capacity", "supports"), ("tags", "ready_min", "speed_pct"))
        name = _label(w["name"], f"{where}.name")
        if name in workers:
            raise ManifestError(f"duplicate worker {name!r}")
        workers[name] = Worker(
            name,
            _number(w["capacity"], f"{name}.capacity"),
            _labels(w["supports"], f"{name}.supports", pairs=True, required=True),
            _labels(w.get("tags", []), f"{name}.tags"),
            _number(w.get("ready_min", 0), f"{name}.ready_min", 0),
            _number(w.get("speed_pct", 100), f"{name}.speed_pct"),
        )
    jobs = {}
    for i, j in enumerate(_list(doc["jobs"], "jobs", True)):
        where = f"jobs[{i}]"
        _fields(j, where, ("id", "lane", "platform", "minutes"), ("slots", "requires", "allowed"))
        key = _label(j["id"], f"{where}.id")
        if key in jobs:
            raise ManifestError(f"duplicate job {key!r}")
        allowed = _labels(j["allowed"], f"{key}.allowed", required=True) if "allowed" in j else frozenset(workers)
        if allowed - workers.keys():
            raise ManifestError(f"{key}.allowed unknown worker {sorted(allowed - workers.keys())[0]!r}")
        jobs[key] = Job(
            key,
            _label(j["lane"], f"{key}.lane"),
            _label(j["platform"], f"{key}.platform"),
            _number(j["minutes"], f"{key}.minutes"),
            _number(j.get("slots", 1), f"{key}.slots"),
            _labels(j.get("requires", []), f"{key}.requires"),
            allowed,
        )
    return sorted(workers.values(), key=lambda w: w.name), list(jobs.values())


def _first_fit(worker, events, slots, duration):
    """Earliest uninterrupted interval with enough available slots, including interior gaps."""
    start = worker.ready_min
    used = 0
    for minute in sorted(events):
        if used + slots <= worker.capacity and minute - start >= duration:
            return start
        was_blocked = used + slots > worker.capacity
        used += events[minute]
        if was_blocked and used + slots <= worker.capacity:
            start = minute
    return start


def plan(text):
    workers, jobs = parse_manifest(text)
    eligible = {}
    errors = []
    for job in sorted(jobs, key=lambda j: j.id):
        reasons = {w.name: job.conflicts(w) for w in workers}
        eligible[job.id] = [w for w in workers if not reasons[w.name]]
        if not eligible[job.id]:
            why = " | ".join(f"{name} ({', '.join(r)})" for name, r in reasons.items())
            errors.append(f"no compatible worker for {job.id}: {why}")
    if errors:
        raise ManifestError("\n".join(errors))

    timelines = {w.name: defaultdict(int) for w in workers}
    assignments = {w.name: [] for w in workers}
    # Schedule scarce jobs first. Longer slot-time wins ties, then the stable identifier.
    jobs.sort(key=lambda j: (len(eligible[j.id]), -j.minutes * j.slots, j.id))
    finish = 0
    for job in jobs:
        options = []
        for w in eligible[job.id]:
            duration = job.duration(w)
            start = _first_fit(w, timelines[w.name], job.slots, duration)
            options.append((start + duration, start, w.name))
        end, start, name = min(options)
        timelines[name][start] += job.slots
        timelines[name][end] -= job.slots
        assignments[name].append({
            "id": job.id, "lane": job.lane, "platform": job.platform, "slots": job.slots,
            "start_min": start, "end_min": end, "duration_min": end - start,
        })
        finish = max(finish, end)

    rows = []
    for w in workers:
        work = sorted(assignments[w.name], key=lambda j: (j["start_min"], j["id"]))
        peak = used = 0
        for minute in sorted(timelines[w.name]):
            used += timelines[w.name][minute]
            peak = max(peak, used)
        rows.append({
            "worker": w.name, "capacity": w.capacity, "ready_min": w.ready_min,
            "peak_slots": peak,
            "slot_minutes": sum(j["duration_min"] * j["slots"] for j in work),
            "jobs": work,
        })
    return {"version": 1, "finish_min": finish, "job_count": len(jobs), "workers": rows}


def matrix(result):
    """One entry per active machine so CI can fan out without splitting a worker's schedule."""
    return {"include": [
        {"worker": w["worker"], "jobs": w["jobs"]}
        for w in result["workers"] if w["jobs"]
    ]}


def timeline(result):
    end = result["finish_min"]
    lines = [f"{result['job_count']} jobs  |  Estimated finish +{end} min"]
    for row in result["workers"]:
        lines += ["", f"{row['worker']}  |  peak {row['peak_slots']}/{row['capacity']} slots"
                  f"  |  ready +{row['ready_min']} min"]
        if not row["jobs"]:
            lines.append("  idle")
        for j in row["jobs"]:
            a = min(31, (j["start_min"] * 32 + end // 2) // end)
            b = max(a + 1, (j["end_min"] * 32 + end // 2) // end)
            bar = "." * a + "#" * (b - a) + "." * (32 - b)
            lines.append(f"  {bar}  {j['start_min']:>3}-{j['end_min']:<3}  "
                         f"x{j['slots']}  {j['id']}  {j['lane']}/{j['platform']}")
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", help="UTF-8 JSON file, or - for stdin")
    parser.add_argument("--format", choices=["text", "json", "matrix"], default="text")
    args = parser.parse_args(argv)
    try:
        if args.manifest == "-":
            source = sys.stdin.buffer.read().decode("utf-8-sig")
        else:
            source = Path(args.manifest).read_text(encoding="utf-8-sig")
        result = plan(source)
    except (OSError, ValueError, RecursionError) as exc:
        print(f"Planning failed: {exc}", file=sys.stderr)
        return 2
    if args.format == "matrix":
        print(json.dumps(matrix(result), separators=(",", ":")))
    elif args.format == "json":
        print(json.dumps(result, indent=2))
    else:
        print(timeline(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

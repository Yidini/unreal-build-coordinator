# Unreal Build Coordinator

Plan how to share independent Unreal build, cook and test jobs across machines. Give each worker a capacity, a list of supported targets and a few tags. The planner produces a timeline, a JSON schedule or a CI matrix using only the Python standard library.

The command runs offline. It reads one manifest and writes a plan to standard output. It never contacts a worker, starts a build or runs a command from the manifest.

## Try a small studio

Run these commands from the project directory with Python 3.10 or newer. No engine installation is needed.

```sh
python build_coordinator.py examples/studio.json
python build_coordinator.py examples/studio.json --format json
python build_coordinator.py examples/studio.json --format matrix
```

The [example](examples/studio.json) gives three machines eight independent tasks. The GPU machine is busy for five more minutes. After it finishes the editor build, its remaining capacity lets an icon test overlap a content cook. The Linux machine runs at 125% of the reference speed, so its 25-minute cook takes 20 minutes.

```text
8 jobs  |  Estimated finish +53 min

cedar  |  peak 3/3 slots  |  ready +5 min
  ...##################...........    5-35   x3  editor  compile/windows
  .....................###########   35-53   x2  forest  cook/windows
  .....................######.....   35-45   x1  icons  test/windows

fir  |  peak 2/2 slots  |  ready +0 min
  #####...........................    0-8    x1  codec  test/linux
  ####............................    0-7    x1  paths  test/windows
  .....#############..............    8-30   x2  server  compile/linux

maple  |  peak 2/2 slots  |  ready +0 min
  ############....................    0-20   x2  desert  cook/linux
  ............######..............   20-30   x1  audio  test/linux
```

Each bar uses the same 32-character time scale. Exact minute offsets are printed beside it. A job ending at minute 8 frees its slots for another starting at 8.

## Describe your machines

A version 1 manifest is a UTF-8 JSON object with nonempty `workers` and `jobs` arrays. Use `-` as the file name to read UTF-8 JSON from standard input.

```json
{
  "version": 1,
  "workers": [
    {"name": "pine", "capacity": 2, "supports": ["compile/linux", "test/windows"], "tags": ["sdk"]}
  ],
  "jobs": [
    {"id": "tools", "lane": "compile", "platform": "linux", "minutes": 12, "slots": 2, "requires": ["sdk"]}
  ]
}
```

### Worker fields

| Field | Required | Meaning |
| --- | --- | --- |
| `name` | Yes | Unique worker label |
| `capacity` | Yes | Concurrent slots available |
| `supports` | Yes | Nonempty list of exact `lane/platform` pairs |
| `tags` | No | Capabilities such as `gpu`, `content` or `sdk`. Defaults to an empty list |
| `ready_min` | No | Minutes until the machine is available. Defaults to 0 |
| `speed_pct` | No | Relative speed for all jobs. Defaults to 100 |

Define a slot as a resource budget that is safe for simultaneous jobs on that machine. For example, set capacity to 1 if all builds share one workspace. Use capacity 3 and a three-slot job to reserve the whole machine for a heavy build.

### Job fields

| Field | Required | Meaning |
| --- | --- | --- |
| `id` | Yes | Unique job label |
| `lane` | Yes | Work category such as `compile`, `cook` or `test` |
| `platform` | Yes | Target platform. Cross-compilation is allowed when the exact pair is listed |
| `minutes` | Yes | Estimated duration at reference speed |
| `slots` | No | Simultaneous slots needed throughout this job. Defaults to 1 |
| `requires` | No | Every listed tag must be present on the worker |
| `allowed` | No | Nonempty list of permitted worker names. Defaults to all workers |

Labels are case-sensitive and use 1–64 ASCII letters, digits, dots, underscores or hyphens, beginning with a letter or digit. Numeric fields are integers from 1 through 1,000,000, with zero also allowed for `ready_min`. Unknown fields, repeated entries and duplicate JSON keys are errors.

## Use the plan

- **Text** is the default overview.
- **JSON** includes precise start and end times, adjusted durations, peak slot use and slot-minutes for each worker. Idle workers appear with no jobs.
- **Matrix** emits compact JSON with one `include` entry per active worker. Each entry groups that worker's jobs, preserving their offsets. The one-job manifest above produces the following output.

```json
{"include":[{"worker":"pine","jobs":[{"id":"tools","lane":"compile","platform":"linux","slots":2,"start_min":0,"end_min":12,"duration_min":12}]}]}
```

In a CI planning stage, capture the matrix only after the command exits successfully. Map worker labels to approved runners and job IDs to trusted tasks in your own workflow. All offsets share one planning origin. A runner must enforce its own concurrency and resource limits if actual durations differ from the estimates. A serial runner can process its assigned list in order, though its finish time may change.

### Diagnose an impossible plan

```sh
python build_coordinator.py examples/blocked.json --format matrix
```

This intentionally invalid assignment exits with code 2, leaves standard output empty and explains each incompatibility on standard error.

```text
Planning failed: no compatible worker for lighting: runner (needs 2 slots, has 1, missing gpu) | studio (unsupported test/linux)
```

All input errors use exit code 2. A complete plan returns 0.

## Scheduling policy and limits

1. Filter workers by the exact lane and platform, capacity, required tags and allowlist.
2. Place jobs with fewer eligible workers first. Break ties by descending reference slot-minutes, then by job ID.
3. For each candidate, round `minutes × 100 / speed_pct` up to a whole minute and find the earliest uninterrupted gap with enough slots.
4. Choose the earliest finish. Break ties by earliest start, then worker name.

The result is deterministic under input reordering. The greedy policy can miss an optimal schedule. Estimates ignore transfer time, cache state, contention and failures. Reserve time for those costs in your estimates. Tags express eligibility and do not reserve a shared resource such as a floating license.

Plan only independent work whose inputs already exist. For a cook that needs a new build, run the planner again when that build is available. The tool does not enforce dependencies, monitor machines or reserve resources.

## Tests

```sh
python -m unittest discover -s tests -v
```

The suite includes subprocess checks for CLI output and error handling, plus seeded schedules validated minute by minute against each worker's capacity.

[MIT License](LICENSE)

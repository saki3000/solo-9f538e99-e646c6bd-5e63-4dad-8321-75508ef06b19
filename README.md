# Image-QC grading-plugin hot-swap diagnostics

A local, single-process diagnostic API that answers:

> For every quality-control batch, which build of the grading plugin actually
> ran — even when the two builds have the same file name, the same exported
> symbols and the same grading level?

The service replays a caller-supplied timeline of batch dispatch, batch
completion and a single hot swap, then hands out per-batch results in completion
order with the *measured* callback address and the ELF build ID of the file that
was loaded when the batch was dispatched.

The trap it is built to avoid: replacing the file at the plugin path does not
affect batches that were already dispatched, and batches that complete after
the swap therefore still belong to the old build. A driver must capture the
binding at dispatch time, and must be able to report it even after the old
plugin has been unloaded (`dlclose`).

## Quick start

### Docker Compose

```bash
docker compose up --build
curl -s http://127.0.0.1:8099/health
```

### Local (no Docker)

```bash
./scripts/build_samples.sh          # rebuild the sample ELF builds
./scripts/run_local.sh              # start the API and run the demo
```

or, to run the server on its own:

```bash
python3 -I qcdiag.py --port 8099
```

Requires Python 3.9+ on Linux (glibc) with `libc.so.6`. No third-party packages.

## Sample ELF builds (`samples/`)

| file | self-reported tag | build ID (`.note.gnu.build-id`) |
| --- | --- | --- |
| `libqc_grader-v1.so` | `v1-20241105-ab12cd` | `5e632359f4b2975b01b53dd5490aab918c9692f0` |
| `libqc_grader-v2.so` | `v2-20241202-feed99` | `3da43431d248ea9d97064bb692229ed7b03a38b9` |
| `libqc_grader-nocb.so` | `nocb-20241209-badbad` | `e98c492c51bcb641e3b842a90da7d6878db5af35` |

Both real builds export the same `qc_callback`, `qc_callback_level` (both
return level 2) and file name (`-soname libqc_grader.so`). Only the build ID
distinguishes them. Sources are in `samples/plugin_v1.c` / `plugin_v2.c`;
`scripts/build_samples.sh` rebuilds them with
`gcc -shared -fPIC -Wl,--build-id=sha1`.

`libqc_grader-nocb.so` (source `samples/plugin_nocb.c`) is the deliberately
incompatible build: a valid ELF with a build ID, but **no `qc_callback`
export**. It reproduces "operators dropped the wrong file onto the live path"
and is used by the failed-swap tests.

## API

| method | path | purpose |
| --- | --- | --- |
| GET | `/health` | liveness + limits (64 batches, backlog 8) |
| GET | `/samples` | sample files with their parsed build IDs |
| POST | `/replays/batch` | create a replay from a timeline |
| GET | `/replays` | list replays and their stats |
| GET | `/replays/{id}` | full state, generations, per-batch bindings |
| GET | `/replays/{id}/results?limit=N` | results already claimed |
| POST | `/replays/{id}/claim` | claim results in completion order |
| POST | `/replays/{id}/advance` | step the timeline manually |
| GET | `/replays/{id}/stats` | backlog peak and read-pause count |
| POST | `/replays/{id}/close` | unload plugins and drop the replay |

### Creating a replay

```json
POST /replays/batch
{
  "replay_id": "optional-fixed-id",
  "plugin_path": "libqc_grader-v1.so",       // optional, relative to samples/
  "auto_start": true,                         // false = step with /advance
  "timeline": [
    {"type": "dispatch", "batch_no": "B001"},
    {"type": "dispatch", "batch_no": "B002"},
    {"type": "complete", "batch_no": "B001"},
    {"type": "swap",     "source": "libqc_grader-v2.so"},
    {"type": "complete", "batch_no": "B002"},
    {"type": "dispatch", "batch_no": "B003"},
    {"type": "complete", "batch_no": "B003"}
  ]
}
```

Rules enforced (all produce HTTP 400):

* 1..64 distinct batches; every batch dispatched exactly once and completed
  exactly once, after its dispatch.
* Exactly one `swap`; `source` must name an existing ELF with a build ID.
  (`type: "swap", "from": "..."` is accepted as an alias for `source`.)
* The swap atomically replaces the replay's live plugin path, loads the new
  build, then unloads the old one.
* `auto_start: false` leaves the replay at the first event; `advance` runs it.

The swap source does **not** have to differ from the initial plugin, but for a
meaningful attribution test it should be the other build.

### Claiming results

```json
POST /replays/{id}/claim   {"max": 8}
```

```json
{
  "replay_id": "...",
  "count": 2,
  "results": [
    {"batch_no": "B001", "callback_addr": "0x7f...2140",
     "build_id": "5e63...92f0", "plugin_generation": 1,
     "completed_after_swap": false, "bound_generation_current_at_completion": true, ...},
    {"batch_no": "B002", "callback_addr": "0x7f...2140",
     "build_id": "5e63...92f0", "plugin_generation": 1,
     "completed_after_swap": true, "bound_generation_current_at_completion": false, ...}
  ],
  "paused": false, "done": true, "backlog": 0,
  "state": "done", "failed": false, "failure": null
}
```

* Results are delivered strictly in completion order.
* Every batch is delivered exactly once; `max` may exceed the current backlog
  and simply returns what is available.
* `results` is retained after claiming and can be re-read via `/results`.

## Backlog, pause and resume semantics

Completed-but-unclaimed results live in a bounded in-memory backlog.

* Capacity is **8**. Peak backlog (`backlog_peak`) never exceeds 8.
* When the next timeline event is a completion and the backlog is full, the
  replay **pauses before recording** that completion and increments
  `read_pauses`. Nothing is lost and no batch is duplicated.
* A successful `claim` frees slots and resumes the replay automatically, so a
  caller can drain even a paused replay with repeated `claim` calls.
* `state` is `running`, `paused_waiting_for_read`, `failed_swap` or `done`.
  Stats are cumulative per replay; `read_pauses` counts waits for the reader.

## Failed swaps

A swap source can be an ELF that is not a loadable grading plugin — for
example a build that forgot to export `qc_callback`. The swap is
transactional:

* The incoming build is copied to a fresh snapshot and loaded/verified (build
  ID present, `qc_callback` resolvable via `dladdr`) **before** the live plugin
  path is touched. A bad source therefore never overwrites the live file and
  never becomes a loaded generation.
* On failure nothing is committed: the loaded generation and the replay's live
  plugin file stay on the previous build, and no snapshot for the failed
  generation is left on disk. `stats.swap_failures` is incremented and the
  replay enters `failed_swap`.
* `GET /replays/{id}` (and `claim`) report `failed: true`, `state:
  "failed_swap"`, `next_step: "swap"` and a `failure` object with the `source`,
  `event_index`, `attempted_generation`, the loader `reason`, and
  `live_generation`.
* A `claim` that runs into the failing swap still delivers every result it
  took out of the backlog in that call; the failure is reported in the same
  response rather than raised as a load error.
* Put the correct build back at the source path and call
  `POST /replays/{id}/advance`; the swap is retried from the same timeline
  index and, once it loads, the original replay resumes (subsequent batches are
  attributed to the new generation). `swap_failures` keeps the history.

## How attribution stays correct

* **Binding at dispatch.** When a batch is dispatched, the replay records the
  current generation's callback address and the build ID parsed from the ELF
  file that generation was loaded from. Completion never re-reads the path.
* **Snapshot per generation.** Each generation is loaded from a private copy of
  the file bytes. This is what makes a hot swap real: glibc deduplicates
  `dlopen()` of the same *path*, so reloading the live path would otherwise
  return the old image. The loader verifies via `dladdr()` that the mapped
  image came from the intended snapshot and aborts otherwise.
* **Attribution after unload.** The snapshot file and the recorded binding
  outlive `dlclose()`, so a batch claimed after the old plugin was unloaded
  still reports the old build ID and callback address. `/replays/{id}` shows
  `loaded: false` for that generation and `reported_build_id` confirming which
  build self-identifies.
* **Build ID, not self-report.** The authoritative identifier is parsed from
  ELF bytes (`qc_diag/elf.py`, PT_NOTE / `NT_GNU_BUILD_ID`), not the string the
  plugin prints; the self-reported tag is included only as a cross-check.

Each replay also writes `replay.jsonl` into its work directory with dispatch,
swap, completion and claim events for offline audit.

## Layout

```
qc_diag/elf.py       ELF build-ID parser
qc_diag/loader.py    dlopen snapshot loader (dlopen/dlsym/dlclose/dladdr)
qc_diag/replay.py    timeline engine, backlog backpressure, attribution
qc_diag/server.py    HTTP API and registry
qcdiag.py            entrypoint
samples/             two ELF builds + sources
tests/               unit + in-process + HTTP end-to-end tests
Dockerfile, docker-compose.yml
```

## Tests

```bash
python3 -I -m unittest discover -s tests -t . -v
```

The suite dlopens real samples in-process and starts the real HTTP server in a
child process; it covers late completions after a swap, claims after unload,
backlog pause/resume with peak and pause counts, exactly-once delivery, order,
64-batch replays, failed swaps to an incompatible ELF (claim still delivers,
state reports the reason, `/advance` resumes after the source is fixed) and
validation errors.

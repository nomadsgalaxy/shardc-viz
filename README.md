# shardc-viz

A live dashboard for a self-hosted [shardc](https://github.com/cetra-ai/shardc) build cluster, down to each compile job. It shows which crate is building on which machine, how long it's been going against how long it usually takes, how full every worker's slots are, a timeline of the current build, and how far through the build you are.

I wrote it because shardc 1.2.0 tells you very little about what the cluster is doing while a build runs. It's one small Python server plus a static page, and it reads everything from the coordinator's own gRPC API, so there's nothing to install on the workers.

![shardc-viz showing an idle four-worker cluster](screenshot.png)

## What's on the page

The page stays about one screen tall however long a build runs or however many events pile up. Lists scroll inside their panels, repeats are grouped, and the detail is a click away.

- **Build bar:** the cargo command on one line, units done (compiled on workers plus cache hits) out of the total from the last time that command ran, elapsed time, and counts of running, failed and requeued jobs. The first run of a command shows the count without a total.
- **Recent builds:** the last 20 builds as small bars. The height is how long it took, the green part is the share that came from the cache, and a red cap means jobs failed. Hover for the numbers, click for the build.
- **Overview strip:** workers online, busy slots, queue depth, this build's cache hit rate, failed and requeued jobs, a line count for each log in `VIZ_SUMMARY_LOGS` over the last hour, and the cache size. Each cell opens the drawer behind it. The hit rate is the build's own: the coordinator's counter misses most hits, so it's only in the coordinator's drawer.
- **Machines:** the cargo client, the coordinator and every worker. Each square on a worker is one job slot: blue is busy, orange is a job running past its expected time. Dashed cards are offline workers, and workers offline for over an hour fold into one row of chips.
- **Jobs:** every running job, grouped by machine, with its slots and `elapsed / expected`. The thin bar under each one fills toward the expected time. Failed and requeued jobs stay listed, plus the newest 8 finished ones per machine. Everything else from the build is on the timeline.
- **Timeline:** the current build, one lane per job slot, grouped by machine. The white tick on a running bar is when it should finish. Hover a bar for the numbers.
- **Events and host logs:** OOM kills, exec errors and worker drops from the coordinator, plus WARN and ERROR lines from its log when the log file is there. Repeats of the same message on the same worker are one row with a count. The logs in `VIZ_SUMMARY_LOGS` get a row each with their newest line.

On a phone the timeline and the events start folded, and the worker cards show a job count instead of the job names.

Click anything (a job, a machine card, the coordinator, the cargo client, the build bar or a timeline bar) and a panel opens on the right with everything we know about it. It updates live, and Esc or a click outside closes it. It only shows fields the data really has: a machine shows its cores, max jobs, busy slots, speed score, rtt, toolchains, glibc, sandbox, connect time, its jobs done, failed and requeued, what's running on it and its recent drops. A job shows its machine, start, elapsed against expected and where that number came from, slots, attempt and why it was retried, and the error text if it was killed.

## Where the data comes from

shardc 1.2.0 doesn't log anything per job at info or debug (I checked the source), so turning up the log level wouldn't help. What it does have is an admin API, and a token with admin access can call it. `server.py` talks gRPC straight to the coordinator:

| Call | How often | What we get |
|---|---|---|
| `AdminService/GetAdminOverview` | 1 s | every running job: crate, worker, CPU slots, kind (rust, C, CGU shard), start time. Queue depth, busy slots per worker, draining |
| `ExecutionService/GetClusterStatus` | 3 s | speed score, rtt, heartbeat, toolchains, cache hit and miss counters, CAS size |
| `AdminService/ListAdminEvents` | 3 s | OOM kills and exec errors (with crate and worker), worker drops with how many jobs they orphaned |
| `UsageService/GetUsage` | 15 s | jobs run and failed, remote CPU, CAS traffic |
| `BuildTelemetryService/ListBuilds` | 30 s | finished builds that clients report, with per-crate spans |

From that, the server keeps its own job list. A job that leaves the running list is done, unless an event says it was killed (failed) or its worker dropped and the coordinator requeued it (lost). A crate that comes back after a failure counts as a retry. The coordinator only gives start times to the second, so short jobs read as about a second long.

**Expected time:** rustc doesn't report percent done, so each job gets an expected time instead. When a job finishes, its time times the worker's speed score goes into `history.json`, and the next run of that crate gets that divided by the new worker's speed score. Crates we haven't timed yet fall back to shardc's own `crate_times.json` when the client's data folder is on this box, then to reported build spans. The details panel says which one it used. These are keyed by crate name, so a release build of a crate starts out compared with its debug time.

**Builds:** a build starts when jobs or cache lookups show up after 20 seconds of quiet and ends after 20 more. The command comes from the newest `shardc cargo` process on the machine the visualizer runs on, so builds started on other machines show up without a command. At the end the unit count is saved per command, and that becomes the next run's total. The last 30 builds are kept in `history.json` for the recent-builds bars.

To keep `/api/state` small during a long build, only running, failed and requeued jobs and the 40 newest finished ones come in full. The rest of the build's jobs come as short timeline spans. The page polls every second, or every 5 seconds while its tab is hidden.

The token never leaves the server. The browser only ever gets `/api/state`.

## Running it

You need Python 3.9 or newer, a shardc coordinator you can reach, and its bearer token.

```sh
git clone https://github.com/nomadsgalaxy/shardc-viz && cd shardc-viz
./setup.sh                                   # makes .venv and builds the gRPC stubs into gen/
echo "<coordinator token>" > token && chmod 600 token
SHARDC_TOKEN_FILE=$PWD/token SHARDC_COORDINATOR=10.0.0.5:9876 .venv/bin/python server.py
```

Then open http://127.0.0.1:9877/. To keep it running, `shardc-viz.service` is an example systemd user unit.

The coordinator is plain gRPC over HTTP here (no TLS), so keep the token and the dashboard on a network you trust. Anyone who can open the page sees your crate names, worker names and build commands.

## Settings

Everything is an environment variable:

| Variable | Default | What it does |
|---|---|---|
| `SHARDC_COORDINATOR` | `127.0.0.1:9876` | The coordinator's gRPC address, `host:port`. |
| `SHARDC_TOKEN_FILE` | `$XDG_RUNTIME_DIR/shardc-viz.token` | File holding the coordinator's bearer token. Until it exists, the page says it's waiting for it. |
| `VIZ_LISTEN` | `127.0.0.1` | Address the dashboard listens on. |
| `VIZ_PORT` | `9877` | Port the dashboard listens on. |
| `VIZ_HISTORY` | `history.json` next to `server.py` | Where learned crate times and per-command unit totals are kept. |
| `VIZ_KNOWN_WORKERS` | none | Workers to keep on the page while they're offline, as `name:slots` pairs separated by commas, for example `big-box:32,laptop:8`. Workers that show up on their own are remembered by the browser anyway. |
| `SHARDC_CRATE_TIMES` | `~/.local/share/shardc/client/crate_times.json` | The shardc client's own crate timings, colon-separated paths, used for crates the dashboard hasn't timed yet. |
| `SHARDC_COORD_LOG` | none | The coordinator's log file. If set, its WARN and ERROR lines show up under Events. |
| `VIZ_SUMMARY_LOGS` | none | Extra logs, as `name=path` pairs separated by commas. Each gets a cell on the overview strip and a row under events, and the last 20 lines go into `/api/summary`. Lines that start with an ISO time in UTC are counted for "last hour". |

The server also writes the cluster's log to stdout: one line per finished remote job, one per crate of each finished build with its cache outcome, worker joins and leaves, and the coordinator's admin events. Under systemd that ends up in the journal. `/api/summary` gives the slowest crates of the last day.

When the coordinator is down or restarting, the header turns red and says so, running jobs are marked lost, and the page picks it back up by itself. Hovering the message shows the raw error.

## Upgrading shardc

`proto/shardc.proto` is a copy of the one in shardc 1.2.0. If your coordinator runs a newer shardc, copy its `proto/shardc.proto` in and run `./setup.sh` again.

## Restyling

All of the look is in `static/style.css`, and the variables at the top drive everything, the canvas timeline included. `static/app.js` builds the page and `static/index.html` is just the skeleton.

## License

My code is under the MIT license (`LICENSE`). The files in `proto/` come from shardc and stay under its Functional Source License 1.1 (`proto/LICENSE.md`).

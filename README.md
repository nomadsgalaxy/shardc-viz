# shardc-viz

A live dashboard for a self-hosted [shardc](https://github.com/cetra-ai/shardc) build cluster, down to each compile job. It also reads clusters that run [cratecrew](https://github.com/nomadsgalaxy/cratecrew), my fork of shardc, because the two speak the same protocol. The per-build cards still look for a command called `shardc`, so they stay empty for builds started with `cratecrew`. It shows which crate is building on which machine, how long it's been going against how long it usually takes, how full every worker's slots are, a timeline of the current build, and how far through the build you are.

I wrote it because shardc 1.2.0 tells you very little about what the cluster is doing while a build runs. It's one small Python server plus a static page, and it reads everything from the coordinator's own gRPC API, so there's nothing you have to install on the workers. A small optional timer adds each machine's load, memory and disk.

![shardc-viz showing two builds running on a four-worker cluster, with made-up data](screenshot.png)

## What's on the page

The page stays about one screen tall however long a build runs or however many events pile up. Lists scroll inside their panels, repeats are grouped, and the detail is a click away.

- **Running builds:** one card per `shardc cargo` on this machine, so two builds at once stay apart. Each has its command on one line, crates done (compiled on workers, compiled on the client, or from the cache) out of the total from the last time that command ran, elapsed time, and counts of running, failed and requeued jobs. The first run of a command shows the count without a total. Two cards fit, and any others are in the cargo client's panel.
- **Recent builds:** the last 20 builds as small bars. The height is how long it took, the green part is the share that came from the cache, and a red cap means the build or some of its jobs failed. Hover for the numbers, click for the build. After a restart they're filled in from the reports the coordinator keeps.
- **Overview strip:** workers online, busy worker slots, crates compiling on the client (and how many are paused), jobs queued, the cache hit rate since the oldest running build started, failed and requeued jobs, a line count for each log in `VIZ_SUMMARY_LOGS` over the last hour, and the slowest crate of the last day. Each cell opens the drawer behind it.
- **Build queue:** if you put a queue in front of cargo (see below), who holds each slot, what that build is doing right now, and the next three in line. Click for the whole queue. The panel stays hidden without a queue.
- **Machines:** the cargo client, the coordinator and every worker. Each square on a worker is one job slot: blue is busy, orange is a job running past its expected time. The line at the bottom is the machine's 1-minute load, memory used and total, and free disk, if it [reports them](#machine-load-memory-and-disk). Dashed cards are offline workers, and workers offline for over an hour fold into one row of chips. When a build is running but the workers have nothing to do, the line at the top right says why.
- **Jobs:** every running job, grouped by machine, with its slots and `elapsed / expected`. The thin bar under each one fills toward the expected time. Failed and requeued jobs stay listed, plus the newest 8 finished ones per machine. Everything else from the build is on the timeline. Crates that compile on the client come first, marked when they're in `exclude_crates` or paused.
- **Timeline:** one build, one lane per job slot, grouped by machine, with the client's own compiles on top. With several builds running, the buttons switch between them. The white tick on a running bar is when it should finish. Hover a bar for the numbers.
- **Events and host logs:** OOM kills, exec errors and worker drops from the coordinator, plus WARN and ERROR lines from its log when the log file is there. Repeats of the same message on the same worker are one row with a count. The logs in `VIZ_SUMMARY_LOGS` get a row each with their newest line.

On a phone the timeline and the events start folded, and the worker cards show a job count instead of the job names.

Click anything (a job, a machine card, the coordinator, the cargo client, the build bar or a timeline bar) and a panel opens on the right with everything we know about it. It updates live, and Esc or a click outside closes it. It only shows fields the data really has: a machine shows its cores, max jobs, busy slots, load, memory, swap, free disk and how old those numbers are, speed score, rtt, toolchains, glibc, sandbox, connect time, its jobs done, failed and requeued, what's running on it and its recent drops. A job shows its machine, start, elapsed against expected and where that number came from, slots, attempt and why it was retried, and the error text if it was killed.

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

**Which build a job belongs to:** the coordinator doesn't say. When cargo runs on the same machine as the dashboard, `/proc` does: every crate being built has a `shardc <rustc>` process waiting for it under its own `shardc cargo`. The dashboard matches jobs to those by crate name and start time. If several builds are running and a very short job is gone before it's seen, it's listed without a build.

**Compiles on the client:** crates in `exclude_crates`, build scripts and link steps never reach the coordinator. The dashboard finds them in `/proc` too, as compilers running under a `shardc cargo`. It checks every second, so anything shorter can be missed. "Paused" means the process was stopped by a signal, which is what a memory guard does. Their usual times are learned separately from the workers' times.

**Builds:** a build on this machine lasts as long as its `shardc cargo` does. Builds started on other machines show up without a command: they start when jobs or cache lookups show up while nothing runs here, and end after 20 quiet seconds. The coordinator only has one cache counter for the whole cluster, so hits that come in while several builds run are shown as "shared". When a build ends, the client's own report replaces those counts with the exact ones. A build that was already running when the dashboard started only counts from there until that report arrives.

`history.json` keeps the learned times, the last 30 builds and the 200 slowest compiles of the last day, so a restart doesn't lose them.

To keep `/api/state` small during a long build, only running, failed and requeued jobs and the 40 newest finished ones come in full. The rest of the build's jobs come as short timeline spans. The page polls every second, or every 5 seconds while its tab is hidden.

The browser never gets the token. It only ever gets `/api/state`, and commands and log lines are cleaned up first: home folders become `~`, values of environment variables and of options that look like secrets become `…`, and long commands are cut. That's pattern matching, so don't rely on it to catch every secret.

## Running it

You need Python 3.9 or newer, a shardc coordinator you can reach, and its bearer token.

```sh
git clone https://github.com/nomadsgalaxy/shardc-viz && cd shardc-viz
./setup.sh                                   # makes .venv and builds the gRPC stubs into gen/
echo "<coordinator token>" > token && chmod 600 token
SHARDC_TOKEN_FILE=$PWD/token SHARDC_COORDINATOR=10.0.0.5:9876 .venv/bin/python server.py
```

Then open http://127.0.0.1:9877/. To keep it running, `shardc-viz.service` is an example systemd user unit.

The coordinator is plain gRPC over HTTP here (no TLS), so keep the token and the dashboard on a network you trust. Anyone who can open the page sees your crate names, worker names, build commands and how loaded each machine is.

## Machine load, memory and disk

The coordinator doesn't know how loaded a machine is, so each machine can post that itself. `push-resources.sh` reads `/proc/loadavg`, `/proc/meminfo` and `df` for your home folder, and posts them to `/api/resources` with the coordinator's bearer token. `shardc-viz-resources.timer` runs it every 20 seconds. It needs `curl`, and Linux on the worker.

On each worker, copy `push-resources.sh` to `~/.local/share/shardc-viz/`, set the `Environment` lines in `shardc-viz-resources.service`, then:

```sh
cp shardc-viz-resources.service shardc-viz-resources.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now shardc-viz-resources.timer
```

`VIZ_URL` is the dashboard's address, and `VIZ_WORKER` has to match the worker's name in shardc. `SHARDC_TOKEN_FILE` is the token file on that machine, `~/.config/shardc/token` if you leave it out. A name that isn't in `VIZ_KNOWN_WORKERS` or connected to the coordinator is ignored, so check the spelling if a card keeps saying "Nothing reported".

The dashboard keeps one sample per worker, in memory. After 2 minutes without a new one, the line dims and says when it was taken. A failed post is quiet and the next run tries again. In an LXC container the load can be the whole host's, because that's what `/proc/loadavg` shows there unless `lxcfs` is set up to change it.

## Showing a build queue

If builds on this machine take turns through lock files, the dashboard can show the queue. It expects one lock file per slot, held with `flock` for as long as the build runs, and a folder with one empty file per queued job, named `<nanoseconds since 1970>.<pid>`. A job can keep its ticket while it runs. Set `VIZ_SLOT_LOCKS` and `VIZ_QUEUE_DIR` to turn it on.

It only reads: the holders come from `/proc/locks`, so it never opens a lock file or takes a lock.

## Settings

Everything is an environment variable:

| Variable | Default | What it does |
|---|---|---|
| `SHARDC_COORDINATOR` | `127.0.0.1:9876` | The coordinator's gRPC address, `host:port`. |
| `SHARDC_TOKEN_FILE` | `$XDG_RUNTIME_DIR/shardc-viz.token` | File holding the coordinator's bearer token. Until it exists, the page says it's waiting for it. |
| `VIZ_LISTEN` | `127.0.0.1` | Address the dashboard listens on. |
| `VIZ_PORT` | `9877` | Port the dashboard listens on. |
| `VIZ_HISTORY` | `history.json` next to `server.py` | Where learned crate times, per-command totals, recent builds and the slowest crates are kept. |
| `VIZ_KNOWN_WORKERS` | none | Workers to keep on the page while they're offline, as `name:slots` pairs separated by commas, for example `big-box:32,laptop:8`. Workers that show up on their own are remembered by the browser anyway. |
| `SHARDC_CRATE_TIMES` | `~/.local/share/shardc/client/crate_times.json` | The shardc client's own crate timings, colon-separated paths, used for crates the dashboard hasn't timed yet. |
| `VIZ_SLOT_LOCKS` | none | The build queue's lock files, as `name=path` pairs separated by commas, for example `1=/srv/queue/slot-1,2=/srv/queue/slot-2`. |
| `VIZ_QUEUE_DIR` | none | The build queue's ticket folder. |
| `SHARDC_CONFIG` | `~/.config/shardc/config.toml` | The shardc client's config, read for `exclude_crates`. Needs Python 3.11. |
| `VIZ_LOCAL_COMPILERS` | `rustc,clippy-driver` | Process names that count as a compile on the client. |
| `SHARDC_COORD_LOG` | none | The coordinator's log file. If set, its WARN and ERROR lines show up under Events. |
| `VIZ_SUMMARY_LOGS` | none | Extra logs, as `name=path` pairs separated by commas. Each gets a cell on the overview strip and a row under events, and the last 20 lines go into `/api/summary`. Lines that start with an ISO time in UTC are counted for "last hour". |

The server also writes the cluster's log to stdout: one line per finished remote job, one per crate of each finished build with its cache outcome, worker joins and leaves, and the coordinator's admin events. Under systemd that ends up in the journal. `/api/summary` gives the slowest crates of the last day.

When the coordinator is down or restarting, the header turns red and says so, running jobs are marked lost, and the page picks it back up by itself. Hovering the message shows the raw error.

## Upgrading shardc

`proto/shardc.proto` is a copy of the one in shardc 1.2.0. If your coordinator runs a newer shardc, copy its `proto/shardc.proto` in and run `./setup.sh` again.

## Testing

`.venv/bin/python test_server.py` checks the build tracking, the queue and the clean-up of commands against a made-up `/proc`, and posts samples to `/api/resources`. It doesn't need a coordinator.

## Restyling

All of the look is in `static/style.css`, and the variables at the top drive everything, the canvas timeline included. `static/app.js` builds the page and `static/index.html` is just the skeleton.

## License

My code is under the MIT license (`LICENSE`). The files in `proto/` come from shardc and stay under its Functional Source License 1.1 (`proto/LICENSE.md`).

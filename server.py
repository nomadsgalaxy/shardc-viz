#!/usr/bin/env python3
"""shardc-viz: a live view of the shardc build cluster, one job at a time.

Talks gRPC straight to the coordinator with the shared (legacy) token, which may call the admin RPCs:
  AdminService/GetAdminOverview  every 1 s  the running jobs (crate, worker, slots, start), queue depth, worker slots
  ExecutionService/GetClusterStatus  3 s    speed score, rtt, toolchains, heartbeats, cache counters
  AdminService/ListAdminEvents       3 s    OOM kills, exec errors, worker drops with orphaned (requeued) jobs
  UsageService/GetUsage              15 s   totals
  BuildTelemetryService/ListBuilds   30 s   finished builds reported by clients (crate spans, unit totals)
shardc logs nothing per job at info or debug, so jobs are tracked here: a job that leaves the running list is done,
unless an event says it was killed or orphaned. Expected times are learned from those durations (history.json).

The coordinator doesn't say which build a job belongs to, or see compiles that stay on the client (exclude_crates). When
the builds run on this box, /proc has both: each rustc call is a `shardc <rustc>` process under its own `shardc cargo`.
/proc/locks says who holds a build slot, so the queue is only ever read: this never opens a lock file or takes a lock.

It also writes the cluster's log to stdout, so the journal keeps it (journalctl --user-unit shardc-viz, or shardc-log):
one line per finished remote job (crate, worker, seconds), one per crate of each finished build with its outcome
(remote_hit, remote_miss, local_fallback...), worker joins and leaves, admin events and a line per build window.
/api/summary has the slowest crates of the last day, plus the tail of any extra logs named in VIZ_SUMMARY_LOGS.

Each machine can also post its load, memory and disk to /api/resources (push-resources.sh), with the same bearer token.

The browser never gets the bearer token: it only ever sees /api/state.
Settings are environment variables; see the README.
"""
import calendar, glob, hmac, json, math, os, re, sys, threading, time
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "gen"))
import grpc  # noqa: E402  (from .venv, see deploy.sh)
import shardc_pb2 as pb, shardc_pb2_grpc as rpc  # noqa: E402
from google.protobuf.json_format import MessageToDict  # noqa: E402
try:
    import tomllib
except ImportError:   # Python before 3.11: local compiles show up, just without saying they're excluded
    tomllib = None

RUN = os.environ.get("XDG_RUNTIME_DIR", "/run/user/%d" % os.getuid())
TOKEN = os.environ.get("SHARDC_TOKEN_FILE", os.path.join(RUN, "shardc-viz.token"))
COORD = os.environ.get("SHARDC_COORDINATOR", "127.0.0.1:9876").removeprefix("http://")
LISTEN = os.environ.get("VIZ_LISTEN", "127.0.0.1")
PORT = int(os.environ.get("VIZ_PORT", "9877"))
HISTORY = os.environ.get("VIZ_HISTORY", os.path.join(HERE, "history.json"))
# Optional extras. Missing files are skipped.
CRATE_TIMES = os.environ.get("SHARDC_CRATE_TIMES", os.path.expanduser("~/.local/share/shardc/client/crate_times.json"))
COORD_LOG = os.environ.get("SHARDC_COORD_LOG", "")
# name=path pairs, comma-separated: the last 20 lines of each show up in /api/summary.
SUMMARY_LOGS = dict(x.split("=", 1) for x in os.environ.get("VIZ_SUMMARY_LOGS", "").split(",") if "=" in x)
# A build queue in front of cargo: lock files as name=path pairs, and a folder of tickets named <nanoseconds>.<pid>.
SLOT_LOCKS = dict(x.split("=", 1) for x in os.environ.get("VIZ_SLOT_LOCKS", "").split(",") if "=" in x)
QUEUE_DIR = os.environ.get("VIZ_QUEUE_DIR", "")
CLIENT_CONFIG = os.environ.get("SHARDC_CONFIG", os.path.expanduser("~/.config/shardc/config.toml"))
LOCAL_COMPILERS = set(os.environ.get("VIZ_LOCAL_COMPILERS", "rustc,clippy-driver").split(","))
# Workers to show even while they're offline, as name:slots pairs, comma-separated.
KNOWN_WORKERS = {n: int(c) for n, c in (x.split(":", 1) for x in os.environ.get("VIZ_KNOWN_WORKERS", "").split(",") if ":" in x)}
IDLE_END = 20       # seconds of no jobs and no cache traffic that end a build
KEEP_DONE = 900     # seconds finished jobs stay in /api/state
FULL_DONE = 40      # finished jobs of the build sent in full; the rest only as timeline spans
KEEP_BUILDS = 30    # finished builds kept for the recent-builds strip
KEEP_SLOW = 200     # slowest compiles of the last day kept in history.json
KEEP_LOCAL = 500    # crates with a learned local compile time
KEEP_WAITING = 50   # waiting builds sent to the page
RESOURCES = ("load1", "mem_used_bytes", "mem_total_bytes", "swap_used_bytes", "disk_free_bytes", "sampled_at")
KEEP_JOBS = 8000    # finished jobs kept in memory, whatever the builds do

lock = threading.Lock()
state = {"ok": False, "error": "starting", "at": 0, "coordinator": COORD, "known_workers": KNOWN_WORKERS,
         "resources": {}}   # resources: worker -> its latest sample, see on_resources
jobs = {}           # job_id -> job dict (see on_overview)
events = []         # newest last, capped
# work: crate -> [EWMA seconds x speed score, samples]; local: the same for compiles on this box, without the speed;
# totals: command -> units; builds: the recent-builds strip; slow: [end, crate, worker, seconds, how]
hist = {"work": {}, "totals": {}, "local": {}, "builds": []}
try:
    hist.update(json.load(open(HISTORY)))
except (OSError, ValueError):
    pass
builds = {}         # id -> running build: one per `shardc cargo` here, plus one "remote-..." for jobs from other machines
last_build = None   # shown while nothing runs
counters = None     # (coordinator start, hits, misses) at the last poll
wrappers = []       # `shardc <rustc>` processes of the last two scans, see scan()
last_scan = None
no_slow = "slow" not in hist   # nothing saved yet: on_builds fills the slowest crates from the last day's reports
builds_seen = set(hist.get("logged_builds", []))   # kept so a restart doesn't log the same builds again
workers_seen = None


def log(msg):
    print(msg, flush=True)   # stdout goes to the journal


REDACT = [(re.compile(a), b) for a, b in (
    (r"/(?:home|Users)/[^/\s'\":]+", "~"),
    (r"op://\S+|(?<=://)[^/\s@]+@", "…"),   # 1Password refs, user:password@host
    (r"(?i)\b(bearer|basic)\s+[^\s'\"]+", r"\1 …"),
    (r"(?i)(--?[\w-]*(?:token|secret|passw|key|auth|credential)[\w-]*)(=|\s+)(?!-)\S+", r"\1\2…"),
    (r"(?i)\b(\w*(?:token|secret|passw|api_?key|credential)\w*)=\S+", r"\1=…"),
    (r"(?<![\w-])([A-Z][A-Z0-9_]*|\w+_proxy)=(?:'[^']*'|\"[^\"]*\"|\S+)", r"\1=…"),   # environment variables
    (r"\b(?:[A-Za-z]{2,8}[_-])*(?=[A-Za-z]*\d)(?=\d*[A-Za-z])[A-Za-z0-9]{24,}\b", "…"),   # long random-looking words, like bare tokens
)]


def redact(text, limit=300):
    """Command lines and log lines for the page: no home paths, no values that could be a secret, and not endless."""
    text = text or ""
    for pattern, new in REDACT:
        text = pattern.sub(new, text)
    return text if len(text) <= limit else text[:limit - 1] + "…"


def save_hist():
    tmp = HISTORY + ".new"
    with open(tmp, "w") as f:
        json.dump(hist, f)
    os.replace(tmp, HISTORY)


def call(stub_cls, method, req, timeout=5):
    tok = open(TOKEN).read().strip()
    return MessageToDict(getattr(stub_cls(channel), method)(req, metadata=[("authorization", "Bearer " + tok)], timeout=timeout),
                         preserving_proto_field_name=True, always_print_fields_with_no_presence=True)


def crate_times():
    """shardc's own per-crate EWMA (client side), crate -> seconds. Used when we haven't timed a crate yet."""
    out = {}
    for p in CRATE_TIMES.split(":"):
        try:
            for k, v in json.load(open(p)).get("entries", {}).items():
                c, kind = k.split("|")[:2]
                if kind == "lib" or c not in out:  # a crate's lib time, not its test or bin build
                    out[c] = v.get("unit_ewma_ms", 0) / 1000
        except (OSError, ValueError, AttributeError):
            pass
    return out


def speed(worker):
    for w in (state.get("status") or {}).get("workers", []):
        if w["worker_id"] == worker:
            return w.get("speed_score") or 1.0
    return 1.0


def expected(crate, worker, ct):
    """Seconds this crate should take on this worker, and where the number came from."""
    base = crate.split(".rcgu")[0]
    if crate in hist["work"]:
        return hist["work"][crate][0] / speed(worker), "earlier runs here"
    if base in ct:
        return ct[base], "shardc crate_times"
    return None, None


def learn(j):
    dur = j["end"] - j["start"]
    if dur < 1:
        return
    w = dur * speed(j["worker"])
    old = hist["work"].get(j["crate"])
    hist["work"][j["crate"]] = [w if not old else old[0] * 0.6 + w * 0.4, (old[1] if old else 0) + 1]


def read_procs(proc="/proc"):
    """pid -> {argv, ppid, state, start, cwd()} for everything on this box. Empty where there's no /proc."""
    ps, hz = {}, os.sysconf("SC_CLK_TCK")
    try:
        boot = next(int(l.split()[1]) for l in open(proc + "/stat") if l.startswith("btime"))  # /proc/uptime skips suspends
    except OSError:
        return ps
    for p in glob.glob(proc + "/[0-9]*"):
        try:
            argv = [a.decode(errors="replace") for a in open(p + "/cmdline", "rb").read().split(b"\0") if a]
            st = open(p + "/stat").read().rsplit(")", 1)[1].split()
            if argv:
                ps[int(os.path.basename(p))] = {"argv": argv, "ppid": int(st[1]), "state": st[0], "start": boot + int(st[19]) / hz, "dir": p}
        except (OSError, ValueError, IndexError):
            pass
    return ps


def parents(ps, pid):
    """The process and everything above it."""
    while pid in ps:
        yield pid
        pid = ps[pid]["ppid"]


def folder(p):
    try:
        path = os.readlink(p["dir"] + "/cwd")
    except OSError:
        return ""
    return "~" if path == os.path.expanduser("~") else redact(os.path.basename(path))


def is_cargo(argv):
    return os.path.basename(argv[0]) == "shardc" and "cargo" in argv[1:3]


def lock_holders(proc="/proc"):
    """pid -> slot name, from the kernel's list of locks."""
    inodes, out = {}, {}
    for name, path in SLOT_LOCKS.items():
        try:
            inodes[str(os.stat(path).st_ino)] = name
        except OSError:
            pass
    try:
        for l in open(proc + "/locks") if inodes else ():
            f = l.split()   # "7: FLOCK ADVISORY WRITE <pid> <major:minor:inode> 0 EOF"; waiters have a "->" after the number
            if f[1] != "->" and f[5].split(":")[-1] in inodes:
                out[int(f[4])] = inodes[f[5].split(":")[-1]]
    except (OSError, IndexError, ValueError):
        pass
    return out


def scan(ps, holders):
    """What cargo is doing on this box: (clients, wrappers, compiles).
    clients: the outermost `shardc cargo` processes. wrappers: `shardc <rustc> --crate-name x`, one per crate being built,
    here or on a worker. compiles: the compilers under those wrappers, so crates that really compile on this box."""
    found = ([], [], [])
    for pid, p in ps.items():
        argv, name = p["argv"], os.path.basename(p["argv"][0])
        crate = argv[argv.index("--crate-name") + 1] if "--crate-name" in argv[:-1] else None
        if not is_cargo(argv) and (crate in (None, "___") or name not in LOCAL_COMPILERS | {"shardc"}):  # ___ is cargo's probe
            continue
        above = list(parents(ps, pid))
        client = next((a for a in reversed(above) if is_cargo(ps[a]["argv"])), None)
        if client is None:
            continue
        build_id = "%d-%d" % (client, ps[client]["start"])
        if is_cargo(argv):
            if client == pid:
                found[0].append({"id": build_id, "pid": pid, "command": redact(" ".join(argv[argv.index("cargo"):])), "cwd": folder(p),
                                 "slot": next((holders[a] for a in above if a in holders), None), "start": int(p["start"]), "host": os.uname().nodename})
            continue
        # one crate name can be the lib, its test build and its clippy pass
        clippy = any(os.path.basename(x) == "clippy-driver" for x in argv[:3])
        label = crate + (" (test)" if "--test" in argv else "") + (" (clippy)" if clippy else "")
        found[1 if name == "shardc" else 2].append({"id": "local:%d-%d" % (pid, p["start"]), "crate": crate, "label": label, "build": build_id,
                                                    "start": p["start"], "paused": p["state"] in "Tt"})
    return found


def job_label(argv):
    """What a queued job runs: its own arguments, without the shell, the queue script and nice in front."""
    args = argv[1:] if re.fullmatch(r"(ba|da|z|k)?sh", os.path.basename(argv[0])) else argv
    args = args[1:] or args
    while len(args) > 1 and os.path.basename(args[0]) in ("nice", "sh", "bash", "env", "time"):
        args = args[1:]
    return redact(" ".join(os.path.basename(a) if a.startswith("/") else a for a in args), 120)


def queue(ps, holders, clients):
    """Who holds each slot and who waits, oldest first. None when there's no queue configured."""
    if not (SLOT_LOCKS and QUEUE_DIR):
        return None
    tickets = {}
    try:
        for f in os.listdir(QUEUE_DIR):
            t, _, pid = f.rpartition(".")
            if t.isdigit() and pid.isdigit() and int(pid) in ps:   # a ticket whose process is gone is stale
                tickets[int(pid)] = int(t)
    except OSError:
        pass
    slots = {name: {"slot": name} for name in SLOT_LOCKS}
    for pid, name in holders.items():
        if pid not in ps:
            continue
        owner = next((a for a in parents(ps, pid) if a in tickets), None)   # a ticket stays while its job runs
        tickets.pop(owner, None)
        c = next((c for c in clients if c["slot"] == name), None)
        slots[name] = {"slot": name, "since": int(ps[pid]["start"]), "job": job_label(ps[owner]["argv"]) if owner else "", "build": c and c["id"],
                       "command": c and c["command"], "folder": c["cwd"] if c else folder(ps[owner or pid])}
    order = sorted(tickets, key=tickets.get)
    return {"running": list(slots.values()), "waiting_total": len(order),
            "waiting": [{"job": job_label(ps[p]["argv"]), "folder": folder(ps[p]), "since": tickets[p] // 10**9} for p in order[:KEEP_WAITING]]}


def excluded_crates():
    """exclude_crates from the client's config: these never go to a worker."""
    try:
        return set(tomllib.load(open(CLIENT_CONFIG, "rb"))["client"]["exclude_crates"]) if tomllib else set()
    except (OSError, ValueError, KeyError, TypeError):
        return set()


def shard_of(j):
    """A crate split into codegen units runs as many jobs, named crate.<...>-cgu.N.rcgu: they're one unit together."""
    return j["crate"].rsplit("-cgu.", 1)[0] if j["kind"] == "cgu_shard" else j["id"]


def build_of(crate, kind, start):
    """The running build a remote job belongs to: the one whose wrapper process is waiting for that crate."""
    stem, base = crate.rsplit("-cgu.", 1)[0], crate.split(".")[0]
    if kind == "cgu_shard":
        for j in jobs.values():
            if j["build"] in builds and shard_of(j) == stem:
                return j["build"]
    taken = {(j["build"], j["crate"]) for j in jobs.values() if j["state"] == "running" and not j.get("local")}
    # both builds can want the same crate: a wrapper that has no job yet wins, then the one started closest to the job
    mine = sorted((w for w in wrappers if w["crate"] == base and w["build"] in builds),
                  key=lambda w: ((w["build"], crate) in taken, abs(w["start"] - start)))
    if mine:
        return mine[0]["build"]
    if remote_build():
        return remote_build()
    return next(iter(builds)) if len(builds) == 1 else None   # None: several builds here and we didn't see whose it was


def remote_build():
    return next((b for b in builds if b.startswith("remote")), None)


def open_build(bid, start, c):
    builds[bid] = {"id": bid, "start": start, "end": None, "last_active": start, "command": c.get("command"),
                   "cwd": c.get("cwd"), "slot": c.get("slot"), "done": 0, "local": 0, "failed": 0, "lost": 0, "running": 0,
                   "hits": 0, "misses": 0, "shared_hits": 0, "shared_misses": 0,
                   "partial": last_scan is None and time.time() - start > 10}   # it was running before we were


def count(bid):
    b, js = builds[bid], [j for j in jobs.values() if j["build"] == bid]
    remote = [j for j in js if not j.get("local")]
    going = {shard_of(j) for j in remote if j["state"] == "running"}
    b.update(done=len({shard_of(j) for j in remote if j["state"] == "done"} - going),
             local=sum(j["state"] == "done" for j in js if j.get("local")), running=sum(j["state"] == "running" for j in js),
             failed=sum(j["state"] == "failed" for j in js), lost=sum(j["state"] == "lost" for j in js))
    # shardc's own report cuts the command at --, so a total learned from one is under the short form
    b["expected_units"] = hist["totals"].get(b["command"]) or hist["totals"].get((b["command"] or "").split(" -- ")[0])


def close_build(bid, end):
    global last_build
    count(bid)
    b = last_build = builds.pop(bid)
    b["end"], b["running"] = end, 0
    n, units = b["hits"] + b["misses"], b["done"] + b["local"] + b["hits"]
    log("build ended slot=%s command=%r %ds jobs_done=%d local=%d failed=%d lost=%d cache_hits=%d misses=%d hit_rate=%s" % (
        b["slot"], b["command"], b["end"] - b["start"], b["done"], b["local"], b["failed"], b["lost"],
        b["hits"], b["misses"], "%d%%" % (100 * b["hits"] / n) if n else "-"))
    if units:   # a cargo call that compiled nothing isn't worth a bar
        if b["command"] and not b["partial"]:
            hist["totals"][b["command"]] = units
        put_build({k: b[k] for k in ("id", "start", "end", "command", "cwd", "slot", "done", "local", "hits", "misses", "failed", "lost", "partial")})


def same_build(seen, report):
    """Is the build we watched (seen) the one this client report is about?"""
    if seen["command"] is None:   # it ran on another machine, so all we have is when its jobs ran
        return report["start"] - 10 <= seen["start"] and seen["end"] <= report["end"] + 10
    return abs(seen["start"] - report["start"]) <= 10 and seen["command"].startswith((report["command"] or "").rstrip("…"))


def put_build(new):
    """Add a finished build to the strip. What we saw of a build and the client's own report of it become one entry:
    the report has the exact counts, ours has the slot, the folder, the full command and the failed and requeued jobs."""
    global last_build
    if "report" in new:
        pairs = [(b, new) for b in hist["builds"] if "report" not in b]
    else:
        pairs = [(new, b) for b in hist["builds"] if "cwd" not in b]
    pairs = [p for p in pairs if same_build(*p)]
    if pairs:
        seen, report = min(pairs, key=lambda p: abs(p[0]["start"] - p[1]["start"]))
        hist["builds"] = [b for b in hist["builds"] if b is not seen and b is not report]
        new = {**seen, **{k: report[k] for k in ("done", "local", "hits", "misses", "report", "status")},
               "command": seen["command"] or report["command"]}
        if last_build and last_build["id"] == new["id"]:
            last_build = {**last_build, **new, "shared_hits": 0, "shared_misses": 0}
        hist["totals"][new["command"]] = new["done"] + new["local"] + new["hits"]
    hist["builds"] = sorted(hist["builds"] + [new], key=lambda b: b["start"])[-KEEP_BUILDS:]


def add_slow(end, crate, worker, secs, how):
    """Keep the slowest compiles of the last day. A client's report repeats compiles we timed ourselves, so skip those."""
    base = crate.split(" (")[0]
    slow = [x for x in hist.get("slow", []) if x[0] > time.time() - 86400]
    if secs >= 1 and end > time.time() - 86400 and not any(x[1].split(" (")[0] == base and x[4] != how and abs(x[0] - end) <= 20 for x in slow):
        slow.append([round(end), crate, worker, round(secs, 1), how])
    hist["slow"] = sorted(slow, key=lambda x: -x[3])[:KEEP_SLOW]


def slowest(n=15):
    """Each crate once, with its slowest compile of the last day."""
    out = {}
    for t, c, w, d, h in hist.get("slow", []):
        if t > time.time() - 86400:
            out.setdefault(c, {"crate": c, "worker": w, "seconds": d, "how": h, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))})
    return list(out.values())[:n]


def on_procs(clients, wraps, compiles, now):
    """Open and close this box's builds, and track the compiles that run right here."""
    global wrappers, last_scan
    live, ids = {c["id"]: c for c in compiles}, {c["id"] for c in clients}
    ct, excluded, learned = crate_times() if compiles else {}, excluded_crates() if compiles else set(), False
    for c in clients:
        if c["id"] not in builds:
            open_build(c["id"], c["start"], c)
    for c in compiles:
        if c["build"] not in builds:
            continue
        j = jobs.setdefault(c["id"], {"id": c["id"], "crate": c["label"], "worker": os.uname().nodename + " (local)", "local": True, "kind": "local",
                                      "slots": 0, "start": int(c["start"]), "end": None, "state": "running", "attempt": 1, "retry_of": None,
                                      "why": None, "build": c["build"], "paused_secs": 0, "excluded": c["crate"] in excluded})
        j["paused"] = c["paused"]
        if c["paused"] and last_scan:
            j["paused_secs"] += now - last_scan
        e = hist["local"].get(j["crate"])
        j["expected"], j["expected_from"] = (e[0], "earlier local runs") if e else (ct.get(j["crate"]), "shardc crate_times")
    for j in jobs.values():
        if j.get("local") and j["state"] == "running" and j["id"] not in live:
            j["end"], j["state"], j["paused"], learned = now, "done", False, True
            dur = now - j["start"]
            log("local compile done crate=%s %ds paused=%ds" % (j["crate"].replace(" ", ""), dur, j["paused_secs"]))
            add_slow(now, j["crate"], j["worker"], dur, "local")
            if j["build"] in ids and dur >= 1:   # if its cargo is gone too, it may have been killed halfway
                old = hist["local"].pop(j["crate"], None)   # popped so the newest crates are last
                hist["local"][j["crate"]] = [(dur - j["paused_secs"]) * (0.4 if old else 1) + (old[0] * 0.6 if old else 0), (old[1] if old else 0) + 1]
                for k in list(hist["local"])[:-KEEP_LOCAL]:
                    del hist["local"][k]
    for bid in [b for b in builds if not b.startswith("remote") and b not in ids]:
        close_build(bid, now); learned = True
    # a wrapper can be gone by the time its job shows up in the overview, so keep the previous scan's too
    now_ids = {w["id"] for w in wraps}
    wrappers = wraps + [w for w in wrappers if w["id"] not in now_ids and now - w.get("seen", now) < 3]
    for w in wraps:
        w["seen"] = now
    last_scan = now
    if learned:
        save_hist()


def on_overview(ov, status, now):
    global counters
    ct = crate_times()
    live = {j["job_id"]: j for j in ov["active_jobs"]}
    coord_start = ov.get("coordinator_started_at_unix_secs")
    new = (coord_start, int(status.get("action_cache_hits", 0)), int(status.get("action_cache_misses", 0)))
    # the counters are the whole cluster's, and reset when the coordinator restarts
    dh, dm = (max(0, new[1] - counters[1]), max(0, new[2] - counters[2])) if counters and counters[0] == coord_start else (0, 0)
    if counters and counters[0] != coord_start and remote_build():
        close_build(remote_build(), now)
    counters = new
    if not builds and (live or dh or dm):
        start = min([int(j["started_at_unix_secs"]) for j in live.values()] or [int(now)])
        open_build("remote-%d" % start, start, {})
    for b in builds.values():
        # lookups made while several builds run could be any of theirs, until the client's report settles it
        shared = "shared_" if len(builds) > 1 else ""
        b[shared + "hits"] += dh
        b[shared + "misses"] += dm
    for jid, j in live.items():
        crate, kind, start = j["label"] or "?", j["kind"].replace("ACTIVE_JOB_KIND_", "").lower(), int(j["started_at_unix_secs"])
        if jid not in jobs:
            bid = build_of(crate, kind, start)
            prev = [p for p in jobs.values() if p["crate"] == crate and bid and p["build"] == bid]
            why = next((p["why"] for p in sorted(prev, key=lambda p: -p["start"]) if p["state"] in ("failed", "lost")), None)
            jobs[jid] = {"id": jid, "crate": crate, "worker": j["worker_id"], "kind": kind,
                         "slots": j["cpu_slots"], "start": start, "end": None, "state": "running",
                         "attempt": sum(p["state"] in ("failed", "lost") for p in prev) + 1, "retry_of": why, "why": None, "build": bid}
        elif jobs[jid]["build"] is None:
            jobs[jid]["build"] = build_of(crate, kind, start)
        e, src = expected(crate, jobs[jid]["worker"], ct)
        jobs[jid]["expected"], jobs[jid]["expected_from"] = e, src
    learned = False
    for j in jobs.values():
        if j["state"] == "running" and not j.get("local") and j["id"] not in live:
            j["end"], j["state"] = now, "done"   # until an event says otherwise
            learn(j); learned = True
            dur = j["end"] - j["start"]
            if j["kind"] != "cgu_shard":   # a shard isn't the whole crate; the client's report has that one
                add_slow(now, j["crate"], j["worker"], dur, "remote job")
            log("job done crate=%s worker=%s kind=%s %ds" % (j["crate"], j["worker"], j["kind"], dur))
    keep = set(builds) | {(last_build or {}).get("id")}
    old = sorted((j for j in jobs.values() if j["end"]), key=lambda j: -j["end"])
    for i, j in enumerate(old):
        if i >= KEEP_JOBS or now - j["end"] > KEEP_DONE and j["build"] not in keep:
            del jobs[j["id"]]
    for bid in builds:
        count(bid)
    r = builds.get(remote_build())
    if r:   # we can't see its cargo, so it ends after IDLE_END quiet seconds
        if r["running"] or ((dh or dm) and len(builds) == 1):
            r["last_active"] = now
        if now - r["last_active"] > IDLE_END:
            close_build(r["id"], r["last_active"]); learned = True
    if learned:
        save_hist()


def on_events(evs, quiet=False):
    """Attach OOM kills, exec errors and orphaned jobs to the jobs they hit. quiet: the backlog at startup, already logged."""
    for e in evs:
        e["category"] = e["category"].replace("ADMIN_EVENT_CATEGORY_", "").lower()
        e["severity"] = e["severity"].replace("ADMIN_EVENT_SEVERITY_", "").lower()
        e["unix_secs"], e["message"] = int(e["unix_secs"]), redact(e["message"], 2000)
        events.append(e)
        t, w = e["unix_secs"], e.get("worker_id")
        quiet or log("event %s %s worker=%s crate=%s: %s" % (e["severity"], e["category"], w, e.get("crate_name") or "-", e["message"][:300]))
        if e["category"] in ("oom_kill", "exec_error") and e.get("crate_name"):
            for j in sorted(jobs.values(), key=lambda j: -j["start"]):
                if j["crate"] == e["crate_name"] and j["worker"] == w:
                    j["state"], j["why"], j["error"] = "failed", e["category"].replace("_", " "), e["message"]
                    break
        m = re.search(r"orphaned_jobs=(\d+)", e["message"])
        if e["category"] == "worker_disconnect" and m and int(m.group(1)):
            for j in jobs.values():
                if j["worker"] == w and j["end"] and abs(j["end"] - t) < 10 and j["state"] == "done":
                    j["state"], j["why"] = "lost", "worker %s dropped; the coordinator requeued the job" % w
    events.sort(key=lambda e: e["unix_secs"])
    del events[:-200]


log_pos = 0
ANSI = re.compile(r"\x1b\[[0-9;]*m")


def tail_log():
    """WARN/ERROR lines from the coordinator's own log (bitcode fallbacks with their action key, evictions)."""
    global log_pos
    try:
        with open(COORD_LOG, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            if size < log_pos:
                log_pos = 0
            f.seek(max(log_pos, size - 65536))
            data = f.read().decode(errors="replace")
            log_pos = size
    except OSError:
        return
    for line in data.splitlines():
        line = ANSI.sub("", line)
        m = re.match(r"(\S+)\s+(WARN|ERROR)\s+\S+:\s+(.*)", line)
        if not m:
            continue
        msg = redact(m.group(3), 400)
        try:
            t = calendar.timegm(time.strptime(m.group(1)[:19], "%Y-%m-%dT%H:%M:%S"))  # tracing logs UTC
        except ValueError:
            t = time.time()
        key = re.search(r"action_key=(\w+)", m.group(3))
        wk = re.search(r'worker_id=(?:Some\(")?([\w.-]+)', msg)
        events.append({"id": "log", "unix_secs": int(t), "severity": m.group(2).lower(), "category": "coordinator log",
                       "worker_id": wk and wk.group(1), "action_key": key and key.group(1), "message": msg})
    events.sort(key=lambda e: e["unix_secs"])


def on_builds(resp):
    """Finished builds reported by clients: the recent-builds strip, unit totals per command, and crate times we haven't
    seen. The coordinator keeps these, so after a restart they fill in whatever we missed."""
    global no_slow
    changed = False
    for b in reversed(resp.get("builds", [])):
        fresh = b["build_id"] not in builds_seen
        start, total, hits = int(b.get("started_at_unix_ms") or 0) / 1000, b.get("total_crates") or 0, b.get("cache_hits") or 0
        if total and not any(x.get("report") == b["build_id"] for x in hist["builds"]):
            local = min((b.get("offload_category_counts") or {}).get("local_fallback", 0), total - hits)
            put_build({"id": b["build_id"], "report": b["build_id"], "start": int(start), "end": int(start + int(b.get("wall_ms") or 0) / 1000),
                       "command": redact(b.get("command")), "folder": b.get("repo"), "slot": None, "done": total - hits - local, "local": local,
                       "hits": hits, "misses": total - hits - local, "failed": 0, "lost": 0,
                       "status": b.get("status", "").replace("BUILD_STATUS_", "").lower()})
            changed = True
        if not fresh and not (no_slow and start > time.time() - 86400):
            continue
        if fresh:
            builds_seen.add(b["build_id"])
            hist["logged_builds"] = (hist.get("logged_builds", []) + [b["build_id"]])[-50:]
            log("build reported command=%r status=%s wall=%ds crates=%s cache_hits=%s" % (
                b.get("command"), b.get("status", "").replace("BUILD_STATUS_", "").lower(), int(b.get("wall_ms") or 0) / 1000, total, hits))
            if total:
                hist["totals"][redact(b["command"])] = total
        try:
            spans = call(rpc.BuildTelemetryServiceStub, "GetBuild", pb.GetBuildRequest(build_id=b["build_id"])).get("spans", [])
        except grpc.RpcError:
            continue
        changed = True
        for s in spans:
            how = s.get("outcome", "").replace("CRATE_OUTCOME_", "").lower()
            secs = int(s.get("duration_ms") or 0) / 1000
            add_slow(start + (int(s.get("start_ms") or 0) + int(s.get("duration_ms") or 0)) / 1000, s["crate_name"], None, secs, how)
            if not fresh:
                continue
            log("crate %s %s %.1fs compile=%.1fs queue=%.1fs%s" % (s["crate_name"], how, secs, int(s.get("compile_ms") or 0) / 1000,
                int(s.get("queue_ms") or 0) / 1000, " fallback=%r" % s["fallback_reason"] if s.get("fallback_reason") else ""))
            ms = int(s.get("compile_ms") or 0)
            if ms and s["crate_name"] not in hist["work"]:
                hist["work"][s["crate_name"]] = [ms / 1000, 1]  # shortcut: speed of the worker unknown here, treated as 1
    no_slow = False
    if changed:
        save_hist()


channel = grpc.insecure_channel(COORD)


def poll():
    last = {"status": 0, "events": 0, "usage": 0, "builds": 0}
    since = None
    while True:
        now = time.time()
        upd = {}
        # outside the try: a coordinator restart doesn't stop the compiles that run here
        ps, holders = read_procs(), lock_holders()
        clients, wraps, compiles = scan(ps, holders)
        with lock:
            on_procs(clients, wraps, compiles, now)
            state["clients"], state["queue"] = clients, queue(ps, holders, clients)
        try:
            if not os.path.isfile(TOKEN):
                raise LookupError("No token yet: waiting for %s." % TOKEN)
            if now - last["status"] >= 3:
                st = call(rpc.ExecutionServiceStub, "GetClusterStatus", pb.GetClusterStatusRequest())
                for w in st["workers"]:
                    w["toolchains"] = sorted({t["rustc_release"] for t in w.get("toolchains", [])})
                    w.pop("clang", None)
                upd["status"] = st; last["status"] = now
                global workers_seen
                ids = {w["worker_id"]: w for w in st["workers"]}
                if workers_seen is not None:
                    for wid in ids.keys() - workers_seen:
                        log("worker joined %s max_jobs=%s speed=%.1f" % (wid, ids[wid].get("max_concurrent_jobs"), ids[wid].get("speed_score") or 0))
                    for wid in workers_seen - ids.keys():
                        log("worker left %s" % wid)
                else:
                    log("workers at start: %s" % ", ".join(sorted(ids)))
                workers_seen = set(ids)
                with lock:
                    state["status"] = st
            ov = call(rpc.AdminServiceStub, "GetAdminOverview", pb.GetAdminOverviewRequest())
            with lock:
                if now - last["events"] >= 3:
                    r = call(rpc.AdminServiceStub, "ListAdminEvents", pb.ListAdminEventsRequest(since_id=since, limit=200) if since else pb.ListAdminEventsRequest(limit=200))
                    on_events(r.get("events", []), quiet=since is None)
                    since = int(r.get("latest_event_id") or 0) or since
                    tail_log(); last["events"] = now
                    state["logs"] = log_tails()
                on_overview(ov, state.get("status") or {}, now)
            if now - last["usage"] >= 15:
                try:
                    upd["usage"] = call(rpc.UsageServiceStub, "GetUsage", pb.GetUsageRequest())["totals"]; last["usage"] = now
                except grpc.RpcError:
                    pass
            if now - last["builds"] >= 30:
                try:
                    lb = call(rpc.BuildTelemetryServiceStub, "ListBuilds", pb.ListBuildsRequest(limit=5 if last["builds"] else KEEP_BUILDS))
                    with lock:
                        on_builds(lb); upd["builds"] = [{**b, "command": redact(b.get("command"))} for b in lb.get("builds", [])[:5]]
                    last["builds"] = now
                except grpc.RpcError:
                    pass
            ov.pop("active_jobs")
            upd.update(ok=True, error=None, detail=None, overview=ov, at=now)
        except LookupError as e:
            upd = {"ok": False, "error": str(e), "detail": None, "at": now}
        except (grpc.RpcError, OSError) as e:
            detail = e.details() if isinstance(e, grpc.RpcError) else str(e)
            upd = {"ok": False, "error": "The coordinator at %s isn't answering. It's probably restarting; "
                   "this page picks it back up by itself." % COORD, "detail": detail, "at": now}
            with lock:
                for j in jobs.values():
                    if j["state"] == "running" and not j.get("local"):
                        j["end"], j["state"], j["why"] = now, "lost", "the coordinator went away"
        with lock:
            state.update(upd)
            # running, failed and requeued jobs in full, plus the newest finished ones; the rest of the build only as
            # timeline spans [crate, worker, start, end, state, slots, build, local], so a long build doesn't grow every poll by much
            done = sorted((j for j in jobs.values() if j["state"] == "done"), key=lambda j: -j["end"])
            full = [j for j in jobs.values() if j["state"] != "done"] + done[:FULL_DONE]
            state["jobs"] = sorted(full, key=lambda j: j["start"])
            current = sorted(builds.values(), key=lambda b: (b["slot"] or "~", b["start"])) or [b for b in [last_build] if b]
            shown = {b["id"] for b in current}
            state["spans"] = [[j["crate"], j["worker"], j["start"], j["end"], j["state"], j["slots"], j["build"], bool(j.get("local"))]
                              for j in done[FULL_DONE:] if j["build"] in shown]
            state["recent_builds"] = hist["builds"]
            state["slowest"] = slowest()
            state["events"] = events[-60:]
            state["current"] = current
            body = json.dumps(state).encode()
        global snapshot
        snapshot = body
        time.sleep(max(0.2, 1 - (time.time() - now)))


snapshot = b'{"ok":false,"error":"starting"}'


def tail_lines(path, n):
    try:
        with open(path, "rb") as f:
            f.seek(0, 2); f.seek(max(0, f.tell() - 65536))
            return [redact(l, 500) for l in f.read().decode(errors="replace").splitlines()[-n:]]
    except OSError:
        return []


def log_tails():
    """The VIZ_SUMMARY_LOGS files for the page: line count in the last hour and the newest 30 lines of each."""
    out = {}
    hour = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() - 3600))
    for name, path in SUMMARY_LOGS.items():
        lines = tail_lines(path, 200)
        # lines start with an ISO time in UTC (memguard, shardc-cargo); others count as old
        out[name] = {"last_hour": sum(l[:19] >= hour for l in lines if l[:4].isdigit()), "lines": lines[-30:]}
    return out


def summary():
    """Small digest for /api/summary: the slowest crates of the last 24 hours and the tail of each VIZ_SUMMARY_LOGS file."""
    with lock:
        slow = slowest()
    return {**{name: tail_lines(path, 20) for name, path in SUMMARY_LOGS.items()}, "slowest_crates_24h": slow}


def on_resources(sample):
    """Keep a machine's latest load, memory and disk. Names that aren't one of our workers are ignored."""
    worker, values = sample["worker"], {k: sample[k] for k in RESOURCES}
    # NaN and Infinity get through json.loads, and would make /api/state invalid for the browser
    if not isinstance(worker, str) or not all(type(v) in (int, float) and math.isfinite(v) and v >= 0 for v in values.values()):
        raise ValueError("bad sample")
    values["sampled_at"] = min(values["sampled_at"], time.time())   # a clock that runs ahead can't keep a sample fresh
    with lock:
        if worker in KNOWN_WORKERS or any(w["worker_id"] == worker for w in (state.get("status") or {}).get("workers", [])):
            state["resources"][worker] = values


def token_ok(header):
    try:
        token = open(TOKEN).read().strip()
    except OSError:
        return False
    return bool(token) and hmac.compare_digest((header or "").encode(), ("Bearer " + token).encode())


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=os.path.join(HERE, "static"), **kw)

    def do_GET(self):
        route = self.path.split("?")[0]
        if route not in ("/api/state", "/api/summary"):
            return super().do_GET()
        body = snapshot if route == "/api/state" else json.dumps(summary(), indent=1).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if self.path != "/api/resources":
            return self.send_error(404)
        if not token_ok(self.headers.get("Authorization")):
            return self.send_error(401)
        try:
            size = int(self.headers.get("Content-Length") or 0)
            if not 0 < size <= 4096:
                raise ValueError("bad size")
            on_resources(json.loads(self.rfile.read(size)))
        except (ValueError, KeyError, TypeError, OverflowError, RecursionError):
            return self.send_error(400)
        self.send_response(204)
        self.end_headers()

    def end_headers(self):
        if not self.path.startswith("/api/"):
            self.send_header("Cache-Control", "no-cache")
        super().end_headers()

    def log_message(self, *a):
        pass  # quiet: the page polls every second


if __name__ == "__main__":
    threading.Thread(target=poll, daemon=True).start()
    ThreadingHTTPServer((LISTEN, PORT), Handler).serve_forever()

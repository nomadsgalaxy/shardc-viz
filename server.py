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

It also writes the cluster's log to stdout, so the journal keeps it (journalctl --user-unit shardc-viz, or shardc-log):
one line per finished remote job (crate, worker, seconds), one per crate of each finished build with its outcome
(remote_hit, remote_miss, local_fallback...), worker joins and leaves, admin events and a line per build window.
/api/summary has the slowest crates of the last day, plus the tail of any extra logs named in VIZ_SUMMARY_LOGS.

The bearer token stays on this box: the browser only ever sees /api/state.
Settings are environment variables; see the README.
"""
import calendar, collections, glob, json, os, re, sys, threading, time
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "gen"))
import grpc  # noqa: E402  (from .venv, see deploy.sh)
import shardc_pb2 as pb, shardc_pb2_grpc as rpc  # noqa: E402
from google.protobuf.json_format import MessageToDict  # noqa: E402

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
# Workers to show even while they're offline, as name:slots pairs, comma-separated.
KNOWN_WORKERS = {n: int(c) for n, c in (x.split(":", 1) for x in os.environ.get("VIZ_KNOWN_WORKERS", "").split(",") if ":" in x)}
IDLE_END = 20       # seconds of no jobs and no cache traffic that end a build
KEEP_DONE = 900     # seconds finished jobs stay in /api/state
FULL_DONE = 40      # finished jobs of the build sent in full; the rest only as timeline spans
KEEP_BUILDS = 30    # finished builds kept for the recent-builds strip

lock = threading.Lock()
state = {"ok": False, "error": "starting", "at": 0, "coordinator": COORD, "known_workers": KNOWN_WORKERS}
jobs = {}           # job_id -> job dict (see on_overview)
events = []         # newest last, capped
hist = {"work": {}, "totals": {}}   # work: crate -> [EWMA seconds x speed score, samples]; totals: command -> units
try:
    hist.update(json.load(open(HISTORY)))
except (OSError, ValueError):
    pass
build = None       # the current or last build window
counters = None    # (hits, misses) at the last poll
builds_seen = set(hist.get("logged_builds", []))   # kept so a restart doesn't log the same builds again
finished = collections.deque(maxlen=5000)   # (end, crate, worker, seconds, how) for /api/summary's slowest crates
workers_seen = None


def log(msg):
    print(msg, flush=True)   # stdout goes to the journal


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


def on_overview(ov, status, now):
    global build, counters
    ct = crate_times()
    live = {j["job_id"]: j for j in ov["active_jobs"]}
    hits, misses = int(status.get("action_cache_hits", 0)), int(status.get("action_cache_misses", 0))
    active = bool(live) or (counters is not None and (hits, misses) != counters)
    counters = (hits, misses)
    coord_start = ov.get("coordinator_started_at_unix_secs")
    if build and not build["end"] and build.get("coord_start") != coord_start:
        build["end"] = now  # the coordinator restarted: its counters reset and its jobs are gone, so that build is over
    if active and (build is None or build["end"]):
        start = min([int(j["started_at_unix_secs"]) for j in live.values()] or [now])
        build = {"id": int(now), "start": start, "end": None, "hits0": hits, "misses0": misses, "last_active": now, "coord_start": coord_start,
                 "command": None, "done": 0, "failed": 0, "lost": 0}
    if build and not build["end"]:
        if active:
            build["last_active"] = now
    for jid, j in live.items():
        if jid not in jobs:
            crate = j["label"] or "?"
            prev = [p for p in jobs.values() if p["crate"] == crate and build and p["start"] >= build["start"]]
            why = next((p["why"] for p in sorted(prev, key=lambda p: -p["start"]) if p["state"] in ("failed", "lost")), None)
            jobs[jid] = {"id": jid, "crate": crate, "worker": j["worker_id"], "kind": j["kind"].replace("ACTIVE_JOB_KIND_", "").lower(),
                         "slots": j["cpu_slots"], "start": int(j["started_at_unix_secs"]), "end": None, "state": "running",
                         "attempt": sum(p["state"] in ("failed", "lost") for p in prev) + 1, "retry_of": why, "why": None, "build": build["id"] if build else None}
        e, src = expected(jobs[jid]["crate"], jobs[jid]["worker"], ct)
        jobs[jid]["expected"], jobs[jid]["expected_from"] = e, src
    learned = False
    for j in jobs.values():
        if j["state"] == "running" and j["id"] not in live:
            j["end"], j["state"] = now, "done"   # until an event says otherwise
            learn(j); learned = True
            dur = j["end"] - j["start"]
            finished.append((now, j["crate"], j["worker"], dur, "remote job"))
            log("job done crate=%s worker=%s kind=%s %ds" % (j["crate"], j["worker"], j["kind"], dur))
    for jid in [k for k, j in jobs.items() if j["end"] and now - j["end"] > KEEP_DONE and j["build"] != (build or {}).get("id")]:
        del jobs[jid]
    if build:
        bj = [j for j in jobs.values() if j["build"] == build["id"]]
        build.update(done=sum(j["state"] == "done" for j in bj), failed=sum(j["state"] == "failed" for j in bj),
                     lost=sum(j["state"] == "lost" for j in bj), running=sum(j["state"] == "running" for j in bj),
                     hits=hits - build["hits0"], misses=misses - build["misses0"])
        # a build on this box lasts as long as its cargo does; others end after IDLE_END quiet seconds
        running_here = build["command"] and any(c["command"] == build["command"] for c in state.get("clients") or [])
        if not build["end"] and now - build["last_active"] > IDLE_END and not running_here:
            build["end"] = build["last_active"]
            n = build["hits"] + build["misses"]
            log("build ended command=%r %ds jobs_done=%d failed=%d lost=%d cache_hits=%d misses=%d hit_rate=%s" % (
                build["command"], build["end"] - build["start"], build["done"], build["failed"], build["lost"],
                build["hits"], build["misses"], "%d%%" % (100 * build["hits"] / n) if n else "-"))
            if build["command"]:
                hist["totals"][build["command"]] = build["done"] + build["hits"]
            hist["builds"] = (hist.get("builds", []) + [{k: build.get(k) for k in (
                "id", "start", "end", "command", "done", "hits", "misses", "failed", "lost")}])[-KEEP_BUILDS:]
            learned = True
    if learned:
        save_hist()


def on_events(evs, quiet=False):
    """Attach OOM kills, exec errors and orphaned jobs to the jobs they hit. quiet: the backlog at startup, already logged."""
    for e in evs:
        e["category"] = e["category"].replace("ADMIN_EVENT_CATEGORY_", "").lower()
        e["severity"] = e["severity"].replace("ADMIN_EVENT_SEVERITY_", "").lower()
        e["unix_secs"] = int(e["unix_secs"])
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
        msg = m.group(3)
        try:
            t = calendar.timegm(time.strptime(m.group(1)[:19], "%Y-%m-%dT%H:%M:%S"))  # tracing logs UTC
        except ValueError:
            t = time.time()
        key = re.search(r"action_key=(\w+)", msg)
        wk = re.search(r'worker_id=(?:Some\(")?([\w.-]+)', msg)
        events.append({"id": "log", "unix_secs": int(t), "severity": m.group(2).lower(), "category": "coordinator log",
                       "worker_id": wk and wk.group(1), "action_key": key and key.group(1), "message": msg[:400]})
    events.sort(key=lambda e: e["unix_secs"])


def clients():
    """`shardc cargo` processes on this box: the command, folder and start time of each build."""
    out = []
    boot = next(int(l.split()[1]) for l in open("/proc/stat") if l.startswith("btime"))  # /proc/uptime skips suspends
    hz = os.sysconf("SC_CLK_TCK")
    for p in glob.glob("/proc/[0-9]*"):
        try:
            argv = open(p + "/cmdline", "rb").read().split(b"\0")
            if os.path.basename(argv[0]) != b"shardc" or b"cargo" not in argv[1:3]:
                continue
            cmd = " ".join(a.decode(errors="replace") for a in argv[argv.index(b"cargo"):] if a)
            start = boot + int(open(p + "/stat").read().rsplit(")", 1)[1].split()[19]) / hz
            out.append({"pid": int(p[6:]), "command": cmd, "cwd": os.readlink(p + "/cwd"), "start": int(start), "host": os.uname().nodename})
        except (OSError, ValueError, IndexError):
            pass
    return out


def on_builds(resp):
    """Finished builds reported by clients: unit totals per command, and crate times we haven't seen."""
    for b in resp.get("builds", [])[:5]:
        if b["build_id"] in builds_seen:
            continue
        builds_seen.add(b["build_id"])
        hist["logged_builds"] = (hist.get("logged_builds", []) + [b["build_id"]])[-50:]
        log("build reported command=%r status=%s wall=%ds crates=%s cache_hits=%s" % (
            b.get("command"), b.get("status", "").replace("BUILD_STATUS_", "").lower(), int(b.get("wall_ms") or 0) / 1000,
            b.get("total_crates"), b.get("cache_hits")))
        if b.get("total_crates"):
            hist["totals"].setdefault(b["command"], b["total_crates"])
        try:
            spans = call(rpc.BuildTelemetryServiceStub, "GetBuild", pb.GetBuildRequest(build_id=b["build_id"])).get("spans", [])
        except grpc.RpcError:
            continue
        for s in spans:
            how = s.get("outcome", "").replace("CRATE_OUTCOME_", "").lower()
            secs = int(s.get("duration_ms") or 0) / 1000
            end = (int(b.get("started_at_unix_ms") or 0) + int(s.get("start_ms") or 0) + int(s.get("duration_ms") or 0)) / 1000
            finished.append((end, s["crate_name"], None, secs, how))
            log("crate %s %s %.1fs compile=%.1fs queue=%.1fs%s" % (s["crate_name"], how, secs, int(s.get("compile_ms") or 0) / 1000,
                int(s.get("queue_ms") or 0) / 1000, " fallback=%r" % s["fallback_reason"] if s.get("fallback_reason") else ""))
            ms = int(s.get("compile_ms") or 0)
            if ms and s["crate_name"] not in hist["work"]:
                hist["work"][s["crate_name"]] = [ms / 1000, 1]  # shortcut: speed of the worker unknown here, treated as 1


channel = grpc.insecure_channel(COORD)


def poll():
    last = {"status": 0, "events": 0, "usage": 0, "builds": 0}
    since = None
    while True:
        now = time.time()
        upd = {}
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
                upd["clients"] = clients()
                with lock:
                    state["status"], state["clients"] = st, upd["clients"]
            ov = call(rpc.AdminServiceStub, "GetAdminOverview", pb.GetAdminOverviewRequest())
            with lock:
                if now - last["events"] >= 3:
                    r = call(rpc.AdminServiceStub, "ListAdminEvents", pb.ListAdminEventsRequest(since_id=since, limit=200) if since else pb.ListAdminEventsRequest(limit=200))
                    on_events(r.get("events", []), quiet=since is None)
                    since = int(r.get("latest_event_id") or 0) or since
                    tail_log(); last["events"] = now
                    state["logs"] = log_tails()
                on_overview(ov, state.get("status") or {}, now)
                cl = upd.get("clients", state.get("clients") or [])
                mine = [c for c in sorted(cl, key=lambda c: -c["start"]) if build and c["start"] <= build["start"] + 10]
                newer = [c for c in cl if build and c["start"] > build["start"] + 10]
                if build and not build["end"]:
                    if build["command"] and newer and all(c["command"] != build["command"] for c in cl):
                        build["end"] = now  # its cargo exited and another one started: from here on it's a new build
                    elif mine and not build["command"]:
                        build["command"] = mine[0]["command"]  # the newest cargo that started before this build's first job
                    build["expected_units"] = hist["totals"].get(build["command"])
            if now - last["usage"] >= 15:
                try:
                    upd["usage"] = call(rpc.UsageServiceStub, "GetUsage", pb.GetUsageRequest())["totals"]; last["usage"] = now
                except grpc.RpcError:
                    pass
            if now - last["builds"] >= 30:
                try:
                    lb = call(rpc.BuildTelemetryServiceStub, "ListBuilds", pb.ListBuildsRequest(limit=5))
                    with lock:
                        on_builds(lb); upd["builds"] = lb.get("builds", [])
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
                    if j["state"] == "running":
                        j["end"], j["state"], j["why"] = now, "lost", "the coordinator went away"
        with lock:
            state.update(upd)
            # running, failed and requeued jobs in full, plus the newest finished ones; the rest of the build only as
            # timeline spans [crate, worker, start, end, state, slots], so a long build doesn't grow every poll by much
            done = sorted((j for j in jobs.values() if j["state"] == "done"), key=lambda j: -j["end"])
            full = [j for j in jobs.values() if j["state"] != "done"] + done[:FULL_DONE]
            state["jobs"] = sorted(full, key=lambda j: j["start"])
            state["spans"] = [[j["crate"], j["worker"], j["start"], j["end"], j["state"], j["slots"]]
                              for j in done[FULL_DONE:] if build and j["build"] == build["id"]]
            state["recent_builds"] = hist.get("builds", [])
            state["events"] = events[-60:]
            state["build"] = build
            body = json.dumps(state).encode()
        global snapshot
        snapshot = body
        time.sleep(max(0.2, 1 - (time.time() - now)))


snapshot = b'{"ok":false,"error":"starting"}'


def tail_lines(path, n):
    try:
        with open(path, "rb") as f:
            f.seek(0, 2); f.seek(max(0, f.tell() - 65536))
            return f.read().decode(errors="replace").splitlines()[-n:]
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
    day = time.time() - 86400
    with lock:
        recent = [f for f in finished if f[0] >= day]
    slow = sorted(recent, key=lambda f: -f[3])[:15]
    return {**{name: tail_lines(path, 20) for name, path in SUMMARY_LOGS.items()},
            "slowest_crates_24h": [{"crate": c, "worker": w, "seconds": round(d, 1), "how": h,
                                    "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))} for t, c, w, d, h in slow]}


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

    def end_headers(self):
        if not self.path.startswith("/api/"):
            self.send_header("Cache-Control", "no-cache")
        super().end_headers()

    def log_message(self, *a):
        pass  # quiet: the page polls every second


if __name__ == "__main__":
    threading.Thread(target=poll, daemon=True).start()
    ThreadingHTTPServer((LISTEN, PORT), Handler).serve_forever()

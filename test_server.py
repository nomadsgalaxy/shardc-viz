#!/usr/bin/env python3
"""Self-check for the build tracking: .venv/bin/python test_server.py (after ./setup.sh)."""
import http.client, os, tempfile, threading, time

tmp = tempfile.TemporaryDirectory()
os.mkdir(tmp.name + "/queue")
for name in ("one", "two", "free", "client.toml"):
    open("%s/%s" % (tmp.name, name), "w").write('[client]\nexclude_crates = ["app"]\n' if name == "client.toml" else "")
os.environ.update(SHARDC_TOKEN_FILE=tmp.name + "/token", SHARDC_COORDINATOR="127.0.0.1:1", VIZ_KNOWN_WORKERS="big-box:32",
                  VIZ_HISTORY=tmp.name + "/history.json", SHARDC_CRATE_TIMES="", SHARDC_CONFIG=tmp.name + "/client.toml", VIZ_QUEUE_DIR=tmp.name + "/queue",
                  VIZ_SLOT_LOCKS=",".join("%s=%s/%s" % (n, tmp.name, n) for n in ("one", "two", "free")))
import server as s  # noqa: E402

NOW = int(time.time())
RUSTC = "/toolchain/bin/rustc"


def fake_proc(procs, locks):
    """A /proc with {pid: (ppid, state, seconds after boot, argv)} and {pid: lock file}, booted 1000 seconds ago."""
    d = tempfile.mkdtemp(dir=tmp.name)
    open(d + "/stat", "w").write("cpu 0\nbtime %d\n" % (NOW - 1000))
    for pid, (ppid, state, start, argv) in procs.items():
        os.mkdir("%s/%d" % (d, pid))
        open("%s/%d/cmdline" % (d, pid), "w").write("\0".join(argv) + "\0")
        fields = [state, str(ppid)] + ["0"] * 17 + [str(start * os.sysconf("SC_CLK_TCK"))]
        open("%s/%d/stat" % (d, pid), "w").write("%d (a (odd) name) %s\n" % (pid, " ".join(fields)))
        os.symlink("/src/checkout-%d" % pid, "%s/%d/cwd" % (d, pid))
    with open(d + "/locks", "w") as f:
        f.write("1: POSIX  ADVISORY  READ 1 00:1:999 0 EOF\n")
        for pid, name in locks.items():
            f.write("2: FLOCK  ADVISORY  WRITE %d 00:1:%d 0 EOF\n2: -> FLOCK  ADVISORY  WRITE 77 00:1:%d 0 EOF\n" % ((pid,) + (os.stat(tmp.name + "/" + name).st_ino,) * 2))
    return d


def job(jid, label, start, kind="RUST", worker="big-box"):
    return {"job_id": jid, "label": label, "worker_id": worker, "kind": "ACTIVE_JOB_KIND_" + kind, "cpu_slots": 1, "started_at_unix_secs": str(start)}


def overview(jobs, hits, now, coord=1):
    s.on_overview({"active_jobs": jobs, "coordinator_started_at_unix_secs": coord}, {"action_cache_hits": hits, "action_cache_misses": 0}, now)


def report(bid, start, command, total, hits, local):
    return {"build_id": bid, "started_at_unix_ms": str(start * 1000), "wall_ms": "60000", "command": command, "repo": "x", "status": "BUILD_STATUS_PASSED",
            "total_crates": total, "cache_hits": hits, "offload_category_counts": {"local_fallback": local}}


procs = {
    9: (1, "S", 50, ["/bin/sh", "/bin/slot", "nice", "sh", "/home/someone/checks.sh", "--token", "hunter2"]),   # ticket, now running
    10: (9, "S", 100, ["flock", "one", "sh"]),
    11: (10, "S", 100, ["/bin/shardc", "cargo", "test", "-p", "app", "--", "--exact", "a"]),
    12: (11, "S", 101, ["/bin/cargo", "test"]),
    13: (12, "S", 110, ["/bin/shardc", RUSTC, "--crate-name", "serde"]),                # waits for a worker
    14: (12, "S", 111, ["/bin/shardc", RUSTC, "--crate-name", "app", "--test"]),
    15: (14, "T", 111, [RUSTC, "--crate-name", "app", "--test"]),                       # compiles here, paused
    16: (12, "S", 111, ["/bin/shardc", RUSTC, "--crate-name", "___"]),                  # cargo's probe
    20: (1, "S", 200, ["flock", "two", "sh"]),
    21: (20, "S", 200, ["/bin/shardc", "cargo", "clippy"]),
    22: (21, "S", 300, ["/bin/shardc", "clippy-driver", RUSTC, "--crate-name", "serde"]),
    23: (21, "S", 300, ["/bin/shardc", RUSTC, "--crate-name", "tokio"]),
    24: (21, "S", 300, ["/bin/shardc", "cargo", "metadata"]),                           # nested: part of build 21
    26: (1, "S", 400, ["/bin/sh", "/bin/slot", "/home/someone/bin/cargo", "build"]),
    25: (1, "S", 500, ["/bin/sh", "/bin/slot", "KEY=abc", "make"]),
    30: (1, "S", 5, ["/bin/shardc", "worker"]),
    31: (30, "S", 300, [RUSTC, "--crate-name", "serde"]),                               # a worker's job, not a local compile
}
proc = fake_proc(procs, {10: "one", 20: "two"})
for ticket in ("100000000000.9", "300000000000.25", "200000000000.26", "150000000000.4242", "junk"):
    open(tmp.name + "/queue/" + ticket, "w").close()
ps, holders = s.read_procs(proc), s.lock_holders(proc)
assert holders == {10: "one", 20: "two"}, holders
clients, wraps, compiles = s.scan(ps, holders)
one, two = "11-%d" % (NOW - 900), "21-%d" % (NOW - 800)
assert {(c["id"], c["slot"]) for c in clients} == {(one, "one"), (two, "two")}, clients
assert {(w["crate"], w["build"]) for w in wraps} == {("serde", one), ("app", one), ("serde", two), ("tokio", two)}, wraps
assert [(c["label"], c["build"], c["paused"]) for c in compiles] == [("app (test)", one, True)], compiles
assert s.read_procs("/nowhere") == s.lock_holders("/nowhere") == {}

# the queue: holders are running, live tickets without a lock wait in order, 4242 is gone
q = s.queue(ps, holders, clients)
assert [(r["slot"], r.get("job"), r.get("build")) for r in q["running"]] == [("one", "checks.sh --token …", one), ("two", "", two), ("free", None, None)], q
assert [(w["job"], w["since"]) for w in q["waiting"]] == [("cargo build", 200), ("KEY=… make", 300)], q
locks, s.SLOT_LOCKS = s.SLOT_LOCKS, {}
assert s.queue(ps, {}, clients) is None
s.SLOT_LOCKS = locks

# nothing private reaches the page, and ordinary cargo arguments stay readable
for raw, want in {
    "cargo test --config /home/someone/x/a.toml": "cargo test --config ~/x/a.toml",
    "cargo --config build.rustc=\"/x\" test -p app": "cargo --config build.rustc=\"/x\" test -p app",
    "cargo login ghp_16C7e42F292c6912E7710c838347Ae178B4a": "cargo login …",
    "curl -H 'Authorization: Bearer abc.def' https://me:pw@host/x": "curl -H 'Authorization: Bearer …' https://…host/x",
    "CARGO_REGISTRY_TOKEN=abc cargo publish --token=abc --auth-token-file /x": "CARGO_REGISTRY_TOKEN=… cargo publish --token=… --auth-token-file …",
    "cargo test -p solid-thing --lib -- --exact a_picture_without_a_highlight_shows_2_of_them": None,
    "worker dropped orphaned_jobs=3 action_key=abc": None,
    "cargo test ui_panel_2_shows_every_row_of_the_long_table_when_it_is_open": None,
    "cargo clippy --target wasm32-unknown-unknown --all-targets": None,
}.items():
    assert s.redact(raw) == (want or raw), s.redact(raw)
assert len(s.redact("x " * 999)) == 300

# both builds want serde: each job goes to the wrapper started closest to it. Shards follow their crate and count once.
s.on_procs(clients, wraps, compiles, NOW)
overview([], 100, NOW)
live = [job("a", "serde", NOW - 890), job("b", "serde", NOW - 700), job("c", "tokio.x.f00-cgu.00.rcgu", NOW - 700, "CGU_SHARD"),
        job("d", "tokio.x.f00-cgu.01.rcgu", NOW - 700, "CGU_SHARD"), job("e", "mystery", NOW - 5)]
overview(live, 107, NOW + 1)
assert {k: s.jobs[k]["build"] for k in "abcde"} == {"a": one, "b": two, "c": two, "d": two, "e": None}
assert s.builds[one]["hits"] == 0 and s.builds[one]["shared_hits"] == s.builds[two]["shared_hits"] == 7   # can't tell whose they were
overview([live[3]], 107, NOW + 2)
assert s.builds[two]["done"] == 1, "a half-done sharded crate isn't done"
overview([], 107, NOW + 3)
assert s.builds[two]["done"] == 2 and s.builds[one]["done"] == 1

# the local compile finishes: listed with its time, minus the pause for the next expected time
s.on_procs(clients, wraps, [], NOW + 4)
j = next(j for j in s.jobs.values() if j.get("local"))
assert (j["state"], j["build"], j["excluded"]) == ("done", one, True)
assert s.hist["slow"][0][1:] == ["app (test)", j["worker"], 893.0, "local"], s.hist["slow"]
assert s.hist["local"]["app (test)"] == [893, 1]

# each slot ends on its own and gets its own entry; the client's report then replaces the guessed counts
s.on_procs([c for c in clients if c["id"] == two], [], [], NOW + 5)
assert [b["slot"] for b in s.hist["builds"]] == ["one"] and list(s.builds) == [two]
real_call, s.call = s.call, lambda *a, **k: {"spans": [{"crate_name": "app", "outcome": "CRATE_OUTCOME_LOCAL_FALLBACK", "start_ms": "0", "duration_ms": "904000"}]}
s.on_builds({"builds": [report("r1", NOW - 899, "cargo test -p app", 12, 5, 3), report("r0", NOW - 5000, "cargo check", 4, 4, 0)]})
assert [(b.get("report"), b["slot"], b["done"], b["local"], b["hits"]) for b in s.hist["builds"]] == [("r0", None, 0, 0, 4), ("r1", "one", 4, 3, 5)]
assert s.hist["builds"][1]["command"].endswith("--exact a") and s.last_build["hits"] == 5
s.on_builds({"builds": [report("r1", NOW - 899, "cargo test -p app", 12, 5, 3)]})
assert len(s.hist["builds"]) == 2, "a report is only counted once"
# the other order: the report shows up before we notice that cargo exited
s.on_builds({"builds": [report("r2", NOW - 800, "cargo clippy", 9, 1, 0)]})
s.on_procs([], [], [], NOW + 6)
assert [(b.get("report"), b["slot"], b["done"]) for b in s.hist["builds"]][-1] == ("r2", "two", 8) and not s.builds

# a build from another machine: its window ends after quiet time and takes its report's name
overview([job("z", "libc", NOW + 10)], 107, NOW + 10)
assert len(s.builds) == 1 and s.jobs["z"]["build"].startswith("remote")
overview([], 107, NOW + 12)
overview([], 107, NOW + 12 + s.IDLE_END)
assert not s.builds and s.hist["builds"][-1]["command"] is None
s.on_builds({"builds": [report("r3", NOW + 8, "cargo build", 2, 1, 0)]})
assert s.hist["builds"][-1]["command"] == "cargo build" and len(s.hist["builds"]) == 4

# caps, and all of it survives a restart
for i in range(s.KEEP_SLOW + 50):
    s.add_slow(NOW, "c%d" % i, "w", i + 1, "local")
s.add_slow(NOW - 90000, "yesterday", "w", 9999, "local")
assert len(s.hist["slow"]) == s.KEEP_SLOW and len(s.slowest()) == 15 and s.slowest()[0]["crate"] == "app"
for i in range(s.KEEP_BUILDS + 5):
    s.put_build({"id": str(i), "start": NOW + 100 * i, "end": NOW + 100 * i + 9, "command": "x", "cwd": "", "slot": None, "done": 1})
assert len(s.hist["builds"]) == s.KEEP_BUILDS
s.save_hist()
assert s.json.load(open(s.HISTORY)) == s.json.loads(s.json.dumps(s.hist))

# /api/resources, over HTTP and with the coordinator down: the sample still reaches /api/state
web = s.ThreadingHTTPServer(("127.0.0.1", 0), s.Handler)
threading.Thread(target=web.serve_forever, daemon=True).start()


def request(method, path, body=None, token="secret"):
    c = http.client.HTTPConnection("127.0.0.1", web.server_port, timeout=5)
    c.request(method, path, body if body is None or isinstance(body, str) else s.json.dumps(body), {"Authorization": "Bearer " + token})
    r = c.getresponse()
    return r.status, r.read()


sample = {"load1": 1.5, "mem_used_bytes": 4e9, "mem_total_bytes": 16e9, "swap_used_bytes": 0, "disk_free_bytes": 9e10, "sampled_at": NOW - 5}
assert request("POST", "/api/resources", {"worker": "big-box", **sample})[0] == 401, "no token file: nobody gets in"
open(s.TOKEN, "w").write("\n")
assert request("POST", "/api/resources", {"worker": "big-box", **sample}, "")[0] == 401, "nor with an empty one"
open(s.TOKEN, "w").write("secret\n")
assert request("POST", "/api/resources", {"worker": "big-box", **sample}, "wrong")[0] == 401 and not s.state["resources"]
assert request("POST", "/api/resources", {"worker": "stranger", **sample})[0] == 204 and not s.state["resources"]
for bad in ("junk", "[]", "{}", {"worker": "big-box", **sample, "load1": float("nan")}, {"worker": "big-box", **sample, "load1": "1"},
            {"worker": ["big-box"], **sample}, {"worker": "big-box", **sample, "pad": "x" * 5000}):
    assert request("POST", "/api/resources", bad)[0] == 400 and not s.state["resources"], bad
assert request("POST", "/api/other", {"worker": "big-box", **sample})[0] == 404
assert request("POST", "/api/resources", {"worker": "big-box", **sample, "sampled_at": NOW + 9999})[0] == 204
assert s.state["resources"]["big-box"]["sampled_at"] <= time.time(), "a clock that's ahead"
assert request("POST", "/api/resources", {"worker": "big-box", **sample})[0] == 204
s.call = real_call
threading.Thread(target=s.poll, daemon=True).start()
for _ in range(100):
    st = s.json.loads(request("GET", "/api/state")[1])
    if "resources" in st:
        break
    time.sleep(0.1)
assert st["resources"] == {"big-box": sample} and not st["ok"], st
print("ok")

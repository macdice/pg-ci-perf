#!/usr/bin/env python3
"""
pg-ci-perf: run on your own machine, drive GitHub-hosted CI, and decide with
statistics whether a PostgreSQL change makes a CI step faster or slower.

Two modes:

  workflow  (faithful; default)
      Runs PostgreSQL's *own* CI (.github/workflows/pg-ci.yml) on a fork.
      For every sample it pushes a pair of throwaway branches, base and target,
      in one push, each an empty commit on top of the commit under test whose
      message contains "ci-os-only: <os>".  Step timing comes from the jobs
      API and per-test timing from the job log.  Anything in the tree is
      tested, including changes to pg-ci.yml itself (sysctls, env, runner...).
      Each sample is a fresh VM, so expect much more noise than vm mode.

  vm        (precise)
      Dispatches this repo's harness workflow (compare.yml) in a repo of yours,
      one wave at a time; each wave runs randomized interleaved trials of base
      and target on the *same* VMs.  Uses a hand-written profile, so it cannot
      see changes to pg-ci.yml.

  local     (no GitHub at all)
      Compares two existing build directories on this machine with the same
      randomized interleaved trials and the same statistics, running rounds
      until the confidence interval is narrow enough.  Handy for early
      experiments on an OS you have at hand.

State lives in a directory (default ./pg-ci-perf-state/<name>), so the run can be
interrupted with Ctrl-C and resumed with the same command.

Requires: git, gh (authenticated: `gh auth login`; for pushing over https,
`gh auth setup-git`), python3 with numpy (+ scipy for p-values).
"""
import argparse
import json
import os
import platform
import random
import re
import secrets
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "scripts"))
import analyze  # noqa: E402

PG_WORKFLOW_PATH = ".github/workflows/pg-ci.yml"


def log(msg):
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


def run(cmd, check=True, capture=True, env=None, input=None):
    p = subprocess.run(cmd, text=True, capture_output=capture, env=env, input=input)
    if check and p.returncode != 0:
        raise RuntimeError(f"command failed ({p.returncode}): {' '.join(cmd)}\n{p.stderr}")
    return p


def parse_ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")) if s else None


# ------------------------------------------------------------------ GitHub

class GitHub:
    """Thin wrapper around `gh`; swapped for a fake in tests."""

    def api(self, path, raw=False):
        p = run(["gh", "api", "-H", "Accept: application/vnd.github+json", path])
        return p.stdout if raw else json.loads(p.stdout)

    def runs_for_commit(self, repo, sha):
        return self.api(f"repos/{repo}/actions/runs?head_sha={sha}&per_page=20")["workflow_runs"]

    def run(self, repo, run_id):
        return self.api(f"repos/{repo}/actions/runs/{run_id}")

    def jobs(self, repo, run_id):
        return self.api(f"repos/{repo}/actions/runs/{run_id}/jobs?per_page=100")["jobs"]

    def job_log(self, repo, job_id):
        return self.api(f"repos/{repo}/actions/jobs/{job_id}/logs", raw=True)

    def dispatch(self, repo, workflow, ref, inputs):
        cmd = ["gh", "workflow", "run", workflow, "-R", repo, "--ref", ref]
        for k, v in inputs.items():
            cmd += ["-f", f"{k}={v}"]
        run(cmd)

    def find_dispatched(self, repo, workflow, nonce):
        p = run(["gh", "run", "list", "-R", repo, "-w", workflow, "-e", "workflow_dispatch",
                 "-L", "30", "--json", "databaseId,displayTitle"])
        for r in json.loads(p.stdout):
            if nonce in r["displayTitle"]:
                return r["databaseId"]
        return None

    def download(self, repo, run_id, pattern, dest):
        run(["gh", "run", "download", str(run_id), "-R", repo, "-p", pattern, "-D", str(dest)])


class Git:
    """A bare scratch repo in the state dir, used to resolve SHAs and make commits."""

    ENV = dict(os.environ, GIT_AUTHOR_NAME="pg-ci-perf", GIT_AUTHOR_EMAIL="pg-ci-perf@invalid",
               GIT_COMMITTER_NAME="pg-ci-perf", GIT_COMMITTER_EMAIL="pg-ci-perf@invalid")

    def __init__(self, path):
        self.path = Path(path)
        if not (self.path / "HEAD").exists():
            run(["git", "init", "-q", "--bare", str(self.path)])

    def g(self, *args, **kw):
        return run(["git", "-C", str(self.path), *args], env=self.ENV, **kw).stdout.strip()

    def fetch(self, repo, ref):
        self.g("fetch", "-q", "--filter=tree:0", f"https://github.com/{repo}", ref)
        return self.g("rev-parse", "FETCH_HEAD")

    def merge_base(self, a, b):
        return self.g("merge-base", a, b)

    def empty_commit_on(self, sha, message):
        return self.g("commit-tree", f"{sha}^{{tree}}", "-p", sha, "-m", message)

    def remote_tip(self, repo, branch):
        """(sha, commit message) of a remote branch, or None if it doesn't exist."""
        out = self.g("ls-remote", f"https://github.com/{repo}.git", f"refs/heads/{branch}")
        if not out:
            return None
        sha = out.split()[0]
        self.g("fetch", "-q", "--filter=tree:0", f"https://github.com/{repo}", f"refs/heads/{branch}")
        return sha, self.g("log", "-1", "--format=%B", sha)

    def create_branches(self, repo, branch_to_sha):
        """Create branches atomically; fails if any of them already exists."""
        leases = [f"--force-with-lease=refs/heads/{b}:" for b in branch_to_sha]  # "" = must not exist
        self.g("push", "-q", "--atomic", *leases, f"https://github.com/{repo}.git",
               *[f"{sha}:refs/heads/{b}" for b, sha in branch_to_sha.items()])

    def delete_branches(self, repo, branch_to_sha):
        """Delete branches only if they still point at the given commits."""
        leases = [f"--force-with-lease=refs/heads/{b}:{sha}" for b, sha in branch_to_sha.items()]
        self.g("push", "-q", *leases, f"https://github.com/{repo}.git",
               *[f":refs/heads/{b}" for b in branch_to_sha], check=False)


# ------------------------------------------------------------------ log parsing

# Meson's per-test progress lines, e.g.
#   " 17/312 postgresql:regress / regress/regress   OK   45.12s"
MESON_LINE = re.compile(
    r"^\s*\d+/\d+\s+(?P<proj>[^\s:]+):(?P<suite>\S+)\s+/\s+(?P<name>.+?)\s+"
    r"(?P<res>OK|FAIL|SKIP|EXPECTEDFAIL|UNEXPECTEDPASS|TIMEOUT|ERROR|INTERRUPT)\s+"
    r"(?P<dur>[\d.]+)s\b")
TS_PREFIX = re.compile(r"^\d{4}-\d\d-\d\dT[\d:.]+Z ?")
ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def parse_job_log(text):
    """-> (tests dict like testlog.json, runner image string)."""
    tests, image, version = {}, None, None
    for raw in text.splitlines():
        line = ANSI.sub("", TS_PREFIX.sub("", raw))
        if image is None and line.strip().startswith("Image:"):
            image = line.split(":", 1)[1].strip()
        elif version is None and line.strip().startswith("Version:"):
            version = line.split(":", 1)[1].strip()
        m = MESON_LINE.match(line)
        if not m or m["suite"] == "setup" or m["res"] == "SKIP":
            continue
        tests[m["name"]] = {"d": float(m["dur"]), "r": m["res"]}
    img = " ".join(x for x in (image, version) if x) or None
    return tests, img


# ------------------------------------------------------------------ state

class State:
    def __init__(self, d):
        self.dir = Path(d)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.file = self.dir / "state.json"
        self.samples = self.dir / "samples.jsonl"
        self.data = json.loads(self.file.read_text()) if self.file.exists() else {}

    def save(self):
        tmp = self.file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2))
        tmp.replace(self.file)

    def append(self, records):
        with open(self.samples, "a") as f:
            for r in records:
                f.write(json.dumps(r) + "\n")


def analysis(state_dir_or_paths, cfg, quiet=True):
    paths = state_dir_or_paths if isinstance(state_dir_or_paths, list) else [str(state_dir_or_paths)]
    a = analyze.build_parser().parse_args(
        paths + ["--precision", str(cfg["precision"]),
                 "--boot", "2000", "--test-boot", "500"])
    res, md = analyze.analyze(a)
    return res, md


# ------------------------------------------------------------------ workflow mode

MARKER = "pg-ci-perf-experiment:"


def slot_branches(slot):
    """Slot 1 -> pg-ci-perf-base / pg-ci-perf-target; slot k>1 -> ...-base-k.
    pg-ci.yml cancels an in-progress run when its branch gets a new push, so
    each pair in flight needs its own branches; a slot is reused only after
    its previous pair has finished and its branches were deleted."""
    sfx = "" if slot == 1 else f"-{slot}"
    return {"base": f"pg-ci-perf-base{sfx}", "target": f"pg-ci-perf-target{sfx}"}


class WorkflowMode:
    def __init__(self, cfg, st, gh, git):
        self.cfg, self.st, self.gh, self.git = cfg, st, gh, git
        self.pairs = st.data.setdefault("pairs", [])

    def free_slot(self):
        busy = {p["slot"] for p in self.pairs if not p["done"]}
        return next(k for k in range(1, self.cfg["parallel"] + 1) if k not in busy)

    def ensure_absent(self, branches):
        """Never clobber someone else's branch.  A leftover from *this*
        experiment (e.g. after a crash) is ours to remove; anything else
        stops the run."""
        c = self.cfg
        for b in branches:
            tip = self.git.remote_tip(c["fork"], b)
            if tip is None:
                continue
            sha, msg = tip
            if f"{MARKER} {c['tag']}" in msg:
                log(f"removing leftover branch {b} from this experiment")
                self.git.delete_branches(c["fork"], {b: sha})
            elif MARKER in msg:
                raise RuntimeError(
                    f"branch {b} on {c['fork']} belongs to another pg-ci-perf experiment that may "
                    f"still be running; wait for it, or use a different --fork.")
            else:
                raise RuntimeError(
                    f"branch {b} already exists on {c['fork']} and was not created by pg-ci-perf; "
                    f"refusing to touch it. Rename or delete it yourself if it is not needed.")

    def launch_pair(self):
        c = self.cfg
        i, slot = len(self.pairs), self.free_slot()
        branches = slot_branches(slot)
        self.ensure_absent(branches.values())
        commits = {}
        for variant in ("base", "target"):
            msg = (f"pg-ci-perf: {variant} for pair {i} of experiment {c['tag']}\n\n"
                   f"Throwaway commit used to time CI; deleted automatically.\n\n"
                   f"{MARKER} {c['tag']}\n"
                   f"ci-os-only: {c['os']}\n")
            commits[variant] = self.git.empty_commit_on(c[f"{variant}_sha"], msg)
        # one atomic push, so both runs are queued together; fails rather than
        # overwrite if either branch appeared in the meantime
        self.git.create_branches(c["fork"], {branches[v]: commits[v] for v in commits})
        self.pairs.append({"i": i, "slot": slot, "commits": commits, "branches": branches,
                           "runs": {}, "launched": time.time(), "done": False})
        self.st.save()
        log(f"launched pair {i} on {branches['base']} / {branches['target']}")

    def poll(self):
        """Advance in-flight pairs; returns number completed this call."""
        c, finished = self.cfg, 0
        for p in self.pairs:
            if p["done"]:
                continue
            states = {}
            for variant, sha in p["commits"].items():
                rid = p["runs"].get(variant)
                if rid is None:
                    runs = [r for r in self.gh.runs_for_commit(c["fork"], sha)
                            if r.get("path", "").startswith(PG_WORKFLOW_PATH)]
                    if runs:
                        rid = p["runs"][variant] = runs[0]["id"]
                    elif time.time() - p["launched"] > 600:
                        raise RuntimeError(f"no CI run appeared for {sha} after 10 min; "
                                           f"is PG_CI_ENABLED=1 set and Actions enabled on {c['fork']}?")
                states[variant] = self.gh.run(c["fork"], rid)["status"] if rid else "pending"
            if all(s == "completed" for s in states.values()):
                self.collect(p)
                finished += 1
        self.st.save()
        return finished

    def collect(self, p):
        c = self.cfg
        recs, info = [], {}
        for variant in ("base", "target"):
            rid = p["runs"][variant]
            jobs = [j for j in self.gh.jobs(c["fork"], rid)
                    if j["name"].startswith(c["job"]) and j.get("conclusion") != "skipped"]
            if not jobs:
                raise RuntimeError(f"run {rid}: no job named '{c['job']}*' ran "
                                   f"(check --job / --os)")
            job = jobs[0]
            step = next((s for s in job.get("steps", []) if s["name"] == c["step"]), None)
            if step and step.get("started_at") and step.get("completed_at"):
                wall = (parse_ts(step["completed_at"]) - parse_ts(step["started_at"])).total_seconds()
                ok = step.get("conclusion") == "success"
                start = parse_ts(step["started_at"]).timestamp()
            else:
                wall, ok, start = float("nan"), False, 0.0
            try:
                tests, image = parse_job_log(self.gh.job_log(c["fork"], job["id"]))
            except Exception as e:  # logs can expire or be unavailable
                log(f"  warning: no log for job {job['id']}: {e}")
                tests, image = {}, None
            info[variant] = start
            recs.append({"type": "trial", "unit": f"pair{p['i']:03d}", "round": 0,
                         "warmup": False, "variant": variant, "wall": wall, "cpu": None,
                         "rc": 0 if ok and wall == wall else 1, "tests": tests,
                         "image": image, "runner": job.get("runner_name"),
                         "run_id": rid, "job_id": job["id"], "step_started": start})
        # position: who actually started the step first
        first = min(info, key=info.get)
        for r in recs:
            r["position"] = 0 if r["variant"] == first else 1
        imgs = {r["image"] for r in recs}
        self.st.append([{"type": "meta", "unit": f"pair{p['i']:03d}",
                         "machine": " | ".join(sorted(i or "?" for i in imgs)), "ncpu": "?"}] + recs)
        p["done"] = True
        # Always delete: the slot's branches are reused by the next pair.
        self.git.delete_branches(c["fork"], {p["branches"][v]: p["commits"][v] for v in p["commits"]})
        w = {r["variant"]: r["wall"] for r in recs}
        log(f"pair {p['i']} done: base {w['base']:.0f}s target {w['target']:.0f}s"
            + ("" if all(r["rc"] == 0 for r in recs) else "  (failure; pair will be dropped)"))

    def loop(self):
        c = self.cfg
        stop_launching = self.st.data.get("stopped", False)
        while True:
            if self.poll():
                done = sum(p["done"] for p in self.pairs)
                res, _ = analysis(self.st.dir, c)
                if "metrics" in res and res["metrics"]:
                    m = res["metrics"]["wall"]
                    log(f"after {res['pairs']} usable pairs: {m['pct']:+.2f}% "
                        f"[{m['pct_lo']:+.2f}, {m['pct_hi']:+.2f}]  ({m['verdict']})")
                    if res["converged"] and done >= c["min_pairs"]:
                        log("converged; letting in-flight pairs finish")
                        stop_launching = True
                failures = sum(1 for p in self.pairs if p["done"]) - res.get("pairs", 0)
                if failures > c["max_failures"]:
                    log(f"{failures} failed pairs; stopping")
                    stop_launching = True
            inflight = sum(not p["done"] for p in self.pairs)
            if len(self.pairs) >= c["max_pairs"]:
                stop_launching = True
            while not stop_launching and inflight < c["parallel"] and len(self.pairs) < c["max_pairs"]:
                self.launch_pair()
                inflight += 1
            self.st.data["stopped"] = stop_launching
            self.st.save()
            if stop_launching and inflight == 0:
                return
            time.sleep(c["poll"])


# ------------------------------------------------------------------ vm mode

class VMMode:
    def __init__(self, cfg, st, gh, git):
        self.cfg, self.st, self.gh, self.git = cfg, st, gh, git
        self.waves = st.data.setdefault("waves", [])

    def launch_wave(self):
        c = self.cfg
        nonce = f"{c['tag']}-w{len(self.waves)}-{secrets.token_hex(3)}"
        self.gh.dispatch(c["harness_repo"], "compare.yml", c["harness_ref"], {
            "base": f"{c['base_repo']}@{c['base_sha']}",
            "target": f"{c['target_repo']}@{c['target_sha']}",
            "use_merge_base": "false", "mode": c["mode_ab"], "profile": c["profile"],
            "vms": str(c["vms"]), "rounds": str(c["rounds"]), "nonce": nonce})
        self.waves.append({"nonce": nonce, "run": None, "done": False, "launched": time.time()})
        self.st.save()
        log(f"dispatched wave {len(self.waves)} ({nonce})")

    def loop(self):
        c = self.cfg
        while True:
            w = self.waves[-1] if self.waves else None
            if w is None or w["done"]:
                if w is not None:
                    res, _ = analysis(self.st.dir, c)
                    m = res.get("metrics", {}).get("wall")
                    if m:
                        log(f"after {len(self.waves)} waves, {res['pairs']} pairs: {m['pct']:+.2f}% "
                            f"[{m['pct_lo']:+.2f}, {m['pct_hi']:+.2f}]  ({m['verdict']})")
                    if res.get("converged") or len(self.waves) >= c["max_waves"]:
                        return
                self.launch_wave()
                continue
            if w["run"] is None:
                w["run"] = self.gh.find_dispatched(c["harness_repo"], "compare.yml", w["nonce"])
                if w["run"] is None and time.time() - w["launched"] > 300:
                    raise RuntimeError("dispatched wave did not appear")
            elif self.gh.run(c["harness_repo"], w["run"])["status"] == "completed":
                dest = self.st.dir / f"wave-{w['run']}"
                self.gh.download(c["harness_repo"], w["run"], "trials-*", dest)
                w["done"] = True
            self.st.save()
            if not w["done"]:
                time.sleep(c["poll"])


# ------------------------------------------------------------------ local mode

DEFAULT_LOCAL_CMD = "meson test --no-rebuild -q --print-errorlogs --no-suite setup"
DEFAULT_LOCAL_SETUP = "meson test -q --suite setup --logbase setup"   # builds as needed + tmp_install


class LocalMode:
    """RMIT on this machine: each round runs both build dirs, in random order."""

    def __init__(self, cfg, st, gh=None, git=None):
        self.cfg, self.st = cfg, st
        import run_trials
        self.rt = run_trials
        self.prof = {"test": cfg["cmd"], "clean": cfg["clean"], "testlog": cfg["testlog"],
                     "env": {}, "_env": dict(os.environ)}
        self.dirs = {"base": cfg["base_dir"], "target": cfg["target_dir"]}

    def keep_awake(self):
        # Overnight runs on a laptop: stop macOS idle-sleeping while we live.
        if sys.platform == "darwin" and Path("/usr/bin/caffeinate").exists():
            subprocess.Popen(["/usr/bin/caffeinate", "-i", "-w", str(os.getpid())])

    def wait_for_quiet(self):
        lim = self.cfg.get("max_load")
        if not lim or not hasattr(os, "getloadavg"):
            return
        warned = False
        while os.getloadavg()[0] > lim:
            if not warned:
                log(f"load average {os.getloadavg()[0]:.1f} > {lim}; waiting for the machine to calm down")
                warned = True
            time.sleep(30)

    def trial(self, variant):
        self.wait_for_quiet()
        rec = self.rt.run_once(self.prof, self.dirs[variant])
        if hasattr(os, "getloadavg"):
            rec["load1"] = os.getloadavg()[0]
        return rec

    def loop(self):
        c, st, data = self.cfg, self.st, self.st.data
        self.keep_awake()
        if not data.get("setup_done"):
            if c["setup_cmd"]:
                for v, d in self.dirs.items():
                    if v == "target" and c["aa"]:
                        break
                    log(f"setup in {d}")
                    self.rt.sh(c["setup_cmd"], d, self.prof["_env"])
            st.append([{"type": "meta", "unit": c["unit"], "host": os.uname().nodename,
                        "machine": f"{platform.system()} {platform.machine()}",
                        "ncpu": os.cpu_count()}])
            data["setup_done"] = True
            st.save()

        rng = random.Random()
        # Warm-up on every (re)start: caches are cold after a pause.
        for _ in range(c["warmup"]):
            for v in rng.sample(["base", "target"], 2):
                log(f"warm-up {v}")
                self.trial(v)

        failures = data.setdefault("failures", 0)
        while True:
            r = data.setdefault("rounds_done", 0)
            recs = []
            for pos, v in enumerate(rng.sample(["base", "target"], 2)):
                rec = self.trial(v)
                rec.update({"type": "trial", "unit": c["unit"], "round": r, "warmup": False,
                            "variant": v, "position": pos, "ts": time.time()})
                recs.append(rec)
            st.append(recs)
            data["rounds_done"] = r + 1
            w = {x["variant"]: x for x in recs}
            if any(x["rc"] != 0 for x in recs):
                failures = data["failures"] = failures + 1
                log(f"round {r}: test failure (rc base={w['base']['rc']} target={w['target']['rc']}); "
                    f"round dropped")
                if failures > c["max_failures"]:
                    log("too many failures; stopping")
                    st.save()
                    return
            else:
                log(f"round {r}: base {w['base']['wall']:.1f}s  target {w['target']['wall']:.1f}s  "
                    f"({(w['target']['wall'] / w['base']['wall'] - 1) * 100:+.1f}%)")
            st.save()
            if r + 1 >= c["min_pairs"]:
                res, _ = analysis(st.dir, c)
                m = res.get("metrics", {}).get("wall")
                if m:
                    log(f"  after {res['pairs']} rounds: {m['pct']:+.2f}% "
                        f"[{m['pct_lo']:+.2f}, {m['pct_hi']:+.2f}]  ({m['verdict']})")
                    if res["converged"]:
                        log("converged")
                        return
            if r + 1 >= c["max_pairs"]:
                log("reached --max-pairs without converging")
                return


# ------------------------------------------------------------------ CLI

def split_spec(s):
    if "@" not in s:
        raise SystemExit(f"expected owner/repo@ref, got {s!r}")
    repo, ref = s.rsplit("@", 1)
    return repo, ref


def resolve(cfg, git):
    br, bref = split_spec(cfg["base"])
    cfg["base_repo"], cfg["base_sha"] = br, git.fetch(br, bref)
    if cfg["aa"]:
        cfg["target_repo"], cfg["target_sha"] = br, cfg["base_sha"]
    else:
        tr, tref = split_spec(cfg["target"])
        cfg["target_repo"], cfg["target_sha"] = tr, git.fetch(tr, tref)
        if cfg["merge_base"]:
            cfg["base_sha"] = git.merge_base(cfg["base_sha"], cfg["target_sha"])
    log(f"base   {cfg['base_repo']}@{cfg['base_sha'][:12]}")
    log(f"target {cfg['target_repo']}@{cfg['target_sha'][:12]}" + ("  (A/A)" if cfg["aa"] else ""))


def setup_local(args):
    if not args.base_dir:
        raise SystemExit("--base-dir is required in local mode")
    if not args.aa and not args.target_dir:
        raise SystemExit("--target-dir is required unless --aa")
    base = Path(args.base_dir).resolve()
    target = base if args.aa else Path(args.target_dir).resolve()
    for d in {base, target}:
        if not d.is_dir():
            raise SystemExit(f"no such directory: {d}")
    if base == target and not args.aa:
        raise SystemExit("--base-dir and --target-dir are the same; use --aa for a calibration run")
    cmd = args.test_cmd + "".join(f" --suite {x}" for x in args.suite)
    cfg = {"mode": "local", "aa": args.aa, "base_dir": str(base), "target_dir": str(target),
           "cmd": cmd, "setup_cmd": args.setup_cmd, "clean": args.clean, "testlog": args.testlog,
           "warmup": args.warmup, "max_load": args.max_load, "precision": args.precision,
           "min_pairs": args.min_pairs, "max_pairs": args.max_pairs,
           "max_failures": args.max_failures, "unit": f"local-{os.uname().nodename}"}
    log(f"base   {base}")
    log(f"target {target}" + ("  (A/A)" if args.aa else ""))
    log(f"command: {cmd}")
    return cfg


def build_parser():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("run", help="start or resume a comparison")
    r.add_argument("name", help="name of this experiment (state dir, branch prefix)")
    r.add_argument("--mode", choices=["workflow", "vm", "local"], default=None,
                   help="default: local if --base-dir is given, else workflow")
    r.add_argument("--base", default="postgres/postgres@master", help="owner/repo@ref")
    r.add_argument("--target", help="owner/repo@ref (omit with --aa)")
    r.add_argument("--aa", action="store_true", help="A/A calibration: base vs itself")
    r.add_argument("--no-merge-base", dest="merge_base", action="store_false")
    r.add_argument("--precision", type=float, default=None,
                   help="stop when 95%% CI half-width (log ratio) <= this "
                        "(default 0.03; 0.01 in local mode)")
    r.add_argument("--state-dir", default="pg-ci-perf-state")
    r.add_argument("--poll", type=int, default=60, help="seconds between polls")
    w = r.add_argument_group("workflow mode")
    w.add_argument("--fork", help="owner/repo you can push to, with PG_CI_ENABLED=1")
    w.add_argument("--os", default="macos", help="ci-os-only selector")
    w.add_argument("--job", default="macOS - Meson", help="job name prefix")
    w.add_argument("--step", default="Test world", help="step name")
    w.add_argument("--parallel", type=int, default=1,
                   help="pairs in flight; slot 1 uses branches pg-ci-perf-base/-target, "
                        "slot k uses pg-ci-perf-base-k/-target-k")
    w.add_argument("--min-pairs", type=int, default=10, help="(also local mode: min rounds)")
    w.add_argument("--max-pairs", type=int, default=None,
                   help="(also local mode: max rounds) default 40; 100 in local mode")
    w.add_argument("--max-failures", type=int, default=5)
    v = r.add_argument_group("vm mode")
    v.add_argument("--harness-repo", help="owner/repo containing compare.yml")
    v.add_argument("--harness-ref", default="main")
    v.add_argument("--profile", default="macos")
    v.add_argument("--vms", type=int, default=4)
    v.add_argument("--rounds", type=int, default=6)
    v.add_argument("--max-waves", type=int, default=5)

    lo = r.add_argument_group("local mode")
    lo.add_argument("--base-dir", help="existing build directory for the base (e.g. meson build dir)")
    lo.add_argument("--target-dir", help="existing build directory for the target (omit with --aa)")
    lo.add_argument("--cmd", dest="test_cmd", default=DEFAULT_LOCAL_CMD,
                    help="command run in each build dir for every trial (default: %(default)s)")
    lo.add_argument("--suite", action="append", default=[],
                    help="add --suite X to the default meson command (repeatable)")
    lo.add_argument("--setup-cmd", default=DEFAULT_LOCAL_SETUP,
                    help="run once in each build dir before trials; '' to skip (default: %(default)s)")
    lo.add_argument("--clean", default="rm -rf testrun", help="run before every trial")
    lo.add_argument("--testlog", default="meson-logs/testlog.json",
                    help="per-test results, relative to the build dir")
    lo.add_argument("--warmup", type=int, default=1, help="discarded rounds at each (re)start")
    lo.add_argument("--max-load", type=float, default=None,
                    help="wait before each trial until the 1-min load average is below this")

    a = sub.add_parser("report", help="print the analysis for an experiment")
    a.add_argument("name")
    a.add_argument("--state-dir", default="pg-ci-perf-state")
    a.add_argument("--precision", type=float, default=None)
    return p


def main(argv=None, gh=None):
    args = build_parser().parse_args(argv)
    st = State(Path(args.state_dir) / args.name)

    if args.cmd == "report":
        cfg = dict(st.data.get("cfg", {}))
        if args.precision:
            cfg["precision"] = args.precision
        cfg.setdefault("precision", 0.03)
        _, md = analysis(st.dir, cfg)
        print(md)
        return 0

    if "cfg" in st.data:
        cfg = st.data["cfg"]
        log(f"resuming '{args.name}' ({cfg['mode']} mode)")
    else:
        args.mode = args.mode or ("local" if args.base_dir else "workflow")
        if args.precision is None:
            args.precision = 0.01 if args.mode == "local" else 0.03
        if args.max_pairs is None:
            args.max_pairs = 100 if args.mode == "local" else 40
        if args.mode == "local":
            cfg = setup_local(args)
        else:
            if not args.aa and not args.target:
                raise SystemExit("--target is required unless --aa")
            if args.mode == "workflow" and not args.fork:
                raise SystemExit("--fork is required in workflow mode")
            if args.mode == "vm" and not args.harness_repo:
                raise SystemExit("--harness-repo is required in vm mode")
            cfg = {k: v for k, v in vars(args).items() if k not in ("cmd", "name", "state_dir")}
            cfg["tag"] = f"{args.name}-{secrets.token_hex(2)}"
            cfg["mode_ab"] = "aa" if args.aa else "ab"
            resolve(cfg, Git(st.dir / "git"))
        st.data["cfg"] = cfg
        st.save()

    if cfg["mode"] == "local":
        gh = git = None
        mode = LocalMode
    else:
        gh = gh or GitHub()
        git = Git(st.dir / "git")
        mode = WorkflowMode if cfg["mode"] == "workflow" else VMMode
    try:
        mode(cfg, st, gh, git).loop()
    except KeyboardInterrupt:
        log("interrupted; state saved. Re-run the same command to resume.")
        return 130
    _, md = analysis(st.dir, cfg)
    (st.dir / "report.md").write_text(md)
    print(md)
    log(f"report written to {st.dir / 'report.md'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

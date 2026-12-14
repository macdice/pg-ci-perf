#!/usr/bin/env python3
"""
Build a base and a target tree, then run randomized multiple interleaved
trials (RMIT, Abedi & Brecht 2017) of a test command on this machine.

Each round runs both variants once, in random order.  One JSON object per
line is appended to the output file, so partial results survive a timeout.

Subcommands:
  setup   run the profile's one-off machine setup
  build   build both trees with the profile's build command
  run     run warm-up + measured rounds

Only the standard library is required; psutil is used if available to
record VM-wide CPU time.
"""
import argparse
import json
import os
import platform
import random
import socket
import subprocess
import sys
import time

try:
    import psutil  # optional
except ImportError:  # pragma: no cover
    psutil = None


def load_profile(path):
    with open(path) as f:
        prof = json.load(f)
    env = dict(os.environ)
    for k, v in prof.get("env", {}).items():
        os.environ[k] = env[k] = os.path.expandvars(os.path.expanduser(v))
    prof["_env"] = env
    return prof


def env_for(prof, tree):
    """Profile env with "{tree}" replaced by the tree's absolute path, so each
    variant uses its own in-tree files (e.g. TEMP_CONFIG=src/tools/ci/...)."""
    t = os.path.abspath(tree)
    env = dict(prof["_env"])
    for k in prof.get("env", {}):
        env[k] = env[k].replace("{tree}", t)
    return env


def sh(cmd, cwd, env, check=True):
    return subprocess.run(["bash", "-eo", "pipefail", "-c", cmd],
                          cwd=cwd, env=env, check=check)


def busy_cpu_seconds():
    """VM-wide non-idle CPU seconds (all processes), or None."""
    if psutil is None:
        return None
    t = psutil.cpu_times()
    idle = getattr(t, "idle", 0.0) + getattr(t, "iowait", 0.0)
    return sum(t) - idle


def parse_testlog(path):
    """Meson's testlog.json is JSON-lines: one object per test."""
    tests = {}
    if not os.path.exists(path):
        return tests
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                t = json.loads(line)
            except json.JSONDecodeError:
                continue
            name = t.get("name")
            if not name or t.get("result") == "SKIP":
                continue
            tests[name] = {"d": t.get("duration"), "r": t.get("result")}
    return tests


def run_once(prof, tree):
    env = env_for(prof, tree)
    if prof.get("clean"):
        sh(prof["clean"], tree, env)
    testlog = os.path.join(tree, prof.get("testlog", "build/meson-logs/testlog.json"))
    if os.path.exists(testlog):
        os.remove(testlog)
    c0 = busy_cpu_seconds()
    t0 = time.monotonic()
    rc = sh(prof["test"], tree, env, check=False).returncode
    wall = time.monotonic() - t0
    c1 = busy_cpu_seconds()
    return {
        "wall": wall,
        "cpu": None if c0 is None else c1 - c0,
        "rc": rc,
        "tests": parse_testlog(testlog),
    }


def cmd_setup(a, prof):
    if prof.get("setup"):
        sh(prof["setup"], os.getcwd(), prof["_env"])


def cmd_build(a, prof):
    for tree in (a.base, a.target):
        print(f"::group::build {tree}", flush=True)
        sh(prof["build"], tree, env_for(prof, tree))
        print("::endgroup::", flush=True)


def cmd_run(a, prof):
    rng = random.Random(a.seed)
    deadline = time.monotonic() + a.budget_minutes * 60
    trees = {"base": a.base, "target": a.target}
    os.makedirs(os.path.dirname(os.path.abspath(a.out)), exist_ok=True)
    with open(a.out, "a") as out:
        def emit(obj):
            out.write(json.dumps(obj) + "\n")
            out.flush()

        emit({"type": "meta", "unit": a.unit, "host": socket.gethostname(),
              "machine": platform.machine(), "system": platform.platform(),
              "ncpu": os.cpu_count(), "seed": a.seed,
              "base_sha": a.base_sha, "target_sha": a.target_sha})
        round_times = []
        for i in range(-a.warmup, a.rounds):
            if round_times:
                est = max(round_times)
                if time.monotonic() + est > deadline:
                    print(f"stopping before round {i}: time budget", flush=True)
                    break
            r0 = time.monotonic()
            order = ["base", "target"]
            rng.shuffle(order)
            for pos, variant in enumerate(order):
                print(f"::group::round {i} {variant}", flush=True)
                rec = run_once(prof, trees[variant])
                print(f"wall={rec['wall']:.1f}s cpu={rec['cpu']} rc={rec['rc']}", flush=True)
                print("::endgroup::", flush=True)
                rec.update({"type": "trial", "unit": a.unit, "round": i,
                            "warmup": i < 0, "variant": variant,
                            "position": pos, "ts": time.time()})
                emit(rec)
            round_times.append(time.monotonic() - r0)


def main():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("phase", choices=["setup", "build", "run"])
    p.add_argument("--profile", required=True)
    p.add_argument("--base", default="base")
    p.add_argument("--target", default="target")
    p.add_argument("--rounds", type=int, default=8)
    p.add_argument("--warmup", type=int, default=1)
    p.add_argument("--budget-minutes", type=float, default=300)
    p.add_argument("--seed", type=int, default=None)
    p.add_argument("--unit", default="local", help="id of this VM, e.g. runid-vm")
    p.add_argument("--base-sha", default="")
    p.add_argument("--target-sha", default="")
    p.add_argument("--out", default="results/trials.jsonl")
    a = p.parse_args()
    if a.seed is None:
        a.seed = random.SystemRandom().randrange(2**31)
    prof = load_profile(a.profile)
    {"setup": cmd_setup, "build": cmd_build, "run": cmd_run}[a.phase](a, prof)


if __name__ == "__main__":
    sys.exit(main())

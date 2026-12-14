"""Offline test of pg-ci-perf.py workflow mode against a simulated GitHub."""
import importlib.util, json, math, random, sys, tempfile, itertools
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("pg_ci_perf", ROOT / "pg-ci-perf.py")
pcp = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pcp)

TESTS = [f"suite{i}/t{i}" for i in range(40)]


def fake_log(variant, slow_test, factor, rng, image):
    lines = ["Current runner version: '2.330.0'", "Runner Image", f"  Image: {image}",
             "  Version: 20261201.3", "##[group]Run meson test ...",
             "  1/41 postgresql:setup / tmp_install   OK   0.80s"]
    for k, name in enumerate(TESTS, 2):
        d = (5 + k) * rng.lognormvariate(0, 0.08)
        if variant == "target" and name == slow_test:
            d *= factor
        lines.append(f"{k:3d}/41 postgresql:{name.split('/')[0]} / {name}{' ' * 10}OK{' ' * 12}{d:.2f}s")
    return "\n".join(f"2026-12-14T00:00:{i % 60:02d}.1234567Z {l}" for i, l in enumerate(lines))


class FakeGit:
    """Remote branches live in self.remote: {branch: (sha, message)}."""
    c = itertools.count()
    def __init__(self, preexisting=None):
        self.remote = dict(preexisting or {})
        self.msgs, self.branch_of, self.created = {}, {}, []
    def fetch(self, repo, ref): return f"{abs(hash((repo, ref))):040x}"[:40]
    def merge_base(self, a, b): return a
    def empty_commit_on(self, sha, msg):
        c = f"c{next(self.c):039d}"; self.msgs[c] = msg; return c
    def remote_tip(self, repo, b): return self.remote.get(b)
    def create_branches(self, repo, m):
        if any(b in self.remote for b in m):
            raise RuntimeError("lease: branch exists")
        assert len(set(self.remote) | set(m)) <= 6, "too many branches alive"
        for b, sha in m.items():
            self.remote[b] = (sha, self.msgs[sha]); self.branch_of[sha] = b; self.created.append(b)
    def delete_branches(self, repo, m):
        for b, sha in m.items():
            if self.remote.get(b, (None,))[0] == sha:
                del self.remote[b]


class FakeGH:
    def __init__(self, effect, slow_test=None, slow_factor=1.0, seed=0):
        self.rng = random.Random(seed)
        self.effect, self.slow_test, self.slow_factor = effect, slow_test, slow_factor
        self.runs, self.by_commit, self.ids = {}, {}, itertools.count(1000)
        self.git = None

    def _ensure(self, sha):
        if sha in self.by_commit:
            return
        msg = self.git.msgs[sha]
        variant = "base" if msg.startswith("pg-ci-perf: base") else "target"
        rid = next(self.ids)
        # pair-level shared factor (launched together) + independent VM noise
        pair_key = msg.split(" for pair ")[1].split()[0]
        shared = self.shared.setdefault(pair_key, self.rng.lognormvariate(0, 0.04))
        wall = 1200 * shared * self.rng.lognormvariate(0, 0.06) * (self.effect if variant == "target" else 1)
        image = self.rng.choice(["macos-26-arm64"] * 9 + ["macos-26-arm64-beta"])
        self.runs[rid] = {"variant": variant, "wall": wall, "polls": 0, "image": image}
        self.by_commit[sha] = rid

    shared = {}

    def runs_for_commit(self, repo, sha):
        self._ensure(sha)
        return [{"id": self.by_commit[sha], "path": ".github/workflows/pg-ci.yml"}]

    def run(self, repo, rid):
        r = self.runs[rid]; r["polls"] += 1
        return {"status": "completed" if r["polls"] > 1 else "in_progress"}

    def jobs(self, repo, rid):
        r = self.runs[rid]
        start = 1_800_000_000
        iso = lambda t: __import__("datetime").datetime.fromtimestamp(t, __import__("datetime").timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return [{"id": rid * 10, "name": "Linux - Meson", "conclusion": "skipped", "steps": []},
                {"id": rid * 10 + 1, "name": "macOS - Meson macos-26", "conclusion": "success",
                 "runner_name": f"GitHub Actions {rid}",
                 "steps": [{"name": "Build", "started_at": iso(start - 300), "completed_at": iso(start), "conclusion": "success"},
                           {"name": "Test world", "started_at": iso(start), "completed_at": iso(start + r["wall"]),
                            "conclusion": "success"}]}]

    def job_log(self, repo, jid):
        r = self.runs[jid // 10]
        return fake_log(r["variant"], self.slow_test, self.slow_factor, self.rng, r["image"])


def experiment(name, effect, slow_factor=1.0, extra=(), preexisting=None):
    d = tempfile.mkdtemp()
    gh = FakeGH(effect, "suite20/t20", slow_factor, seed=hash(name) & 0xffff)
    fg = FakeGit(preexisting); gh.git = fg; experiment.git = fg
    pcp.Git = lambda path: fg
    args = ["run", name, "--state-dir", d, "--fork", "me/postgres", "--target", "me/postgres@x",
            "--poll", "0", *(("--parallel", "3") if "--parallel" not in extra else ()), "--min-pairs", "10", "--max-pairs", "30", *extra]
    rc = pcp.main(args, gh=gh)
    res, _ = pcp.analysis(Path(d) / name, {"precision": 0.03})
    return rc, res, Path(d) / name


if __name__ == "__main__":
    import contextlib, io
    for name, eff, sf in [("aa-like", 1.0, 1.0), ("faster-8pct", 0.92, 1.0), ("one-test-slower", 1.0, 1.6)]:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc, res, sd = experiment(name, eff, sf)
        m = res["metrics"]["wall"]
        top = res["tests"][0]
        print(f"{name:16s} rc={rc} pairs={res['pairs']:2d} wall {m['pct']:+6.2f}% [{m['pct_lo']:+.2f},{m['pct_hi']:+.2f}] "
              f"{m['verdict']:22s} converged={res['converged']}  corr={res['unpaired']['pair_corr']:+.2f} "
              f"top test {top['test']} {top['pct']:+.1f}% q={top['q']:.2g}  img-mismatch={res.get('image_mismatch_pairs', 0)}")
        if name == "faster-8pct":
            g = experiment.git
            print(f"   branches used: {sorted(set(g.created))}; left on remote: {sorted(g.remote)}")

    # report subcommand works on saved state
    out = __import__("subprocess").run([sys.executable, str(ROOT / "pg-ci-perf.py"), "report", name,
                                        "--state-dir", str(sd.parent)], capture_output=True, text=True).stdout
    print("report subcommand:", "ok" if "Per test" in out else "FAIL")

    # clobber protection
    for owner_msg, expect in [("my precious work", "not created by pg-ci-perf"),
                              ("pg-ci-perf: base ...\n\npg-ci-perf-experiment: other-1234\n", "another pg-ci-perf experiment")]:
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                experiment("clobber", 1.0, preexisting={"pg-ci-perf-target": ("deadbeef", owner_msg)})
            print("clobber protection: FAIL (no error)")
        except RuntimeError as e:
            ok = expect in str(e) and experiment.git.remote["pg-ci-perf-target"][0] == "deadbeef"
            print(f"clobber protection ({expect.split()[0]}...): {'ok' if ok else 'FAIL'}")

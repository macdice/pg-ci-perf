"""Offline test of local mode, using a stand-in `meson` that sleeps."""
import json, os, stat, subprocess, sys, tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FAKE_MESON = r'''#!/usr/bin/env python3
import json, os, random, sys, time
if "--suite" in sys.argv and sys.argv[sys.argv.index("--suite") + 1] == "setup":
    sys.exit(0)
f = float(open("factor").read())
os.makedirs("meson-logs", exist_ok=True)
drift = 1 + 0.3 * (time.time() % 7) / 7      # machine-wide drift, hits both variants
with open("meson-logs/testlog.json", "w") as o:
    for i in range(10):
        d = (0.01 + 0.006 * i) * drift * random.lognormvariate(0, 0.04) * (f if i == 9 else 1)
        time.sleep(d)
        o.write(json.dumps({"name": f"suite/t{i}", "duration": d, "result": "OK"}) + "\n")
'''


def run(*args, cwd):
    return subprocess.run([sys.executable, str(ROOT / "pg-ci-perf.py"), *args],
                          cwd=cwd, capture_output=True, text=True)


def main():
    d = Path(tempfile.mkdtemp())
    (d / "bin").mkdir()
    m = d / "bin" / "meson"
    m.write_text(FAKE_MESON)
    m.chmod(m.stat().st_mode | stat.S_IEXEC)
    os.environ["PATH"] = f"{d / 'bin'}:{os.environ['PATH']}"
    for name, factor in (("b1", 1.0), ("b2", 1.25)):
        (d / name).mkdir()
        (d / name / "factor").write_text(str(factor))

    ok = True
    p = run("run", "ab", "--state-dir", "st", "--base-dir", "b1", "--target-dir", "b2",
            "--precision", "0.02", cwd=d)
    res = "Target is **slower**" in p.stdout
    print("A/B detects slower target:", "ok" if res else "FAIL"); ok &= res
    q = subprocess.run([sys.executable, str(ROOT / "scripts" / "analyze.py"), str(d / "st" / "ab"),
                        "--min-test-seconds", "0.01", "--json", str(d / "v.json")],
                       capture_output=True, text=True)
    top = json.loads((d / "v.json").read_text())["tests"][0]
    res = top["test"] == "suite/t9" and top["q"] < 0.05
    print(f"per-test analysis singles out suite/t9 ({top['pct']:+.0f}%):", "ok" if res else "FAIL"); ok &= res

    p = run("run", "aa", "--state-dir", "st", "--base-dir", "b1", "--aa", "--precision", "0.02", cwd=d)
    res = "Target is" not in p.stdout       # i.e. no false "faster"/"slower"
    print("A/A reports no difference:", "ok" if res else f"FAIL\n{p.stdout[:400]}"); ok &= res

    p = run("run", "bad", "--state-dir", "st", "--base-dir", "b1", "--target-dir", "b1", cwd=d)
    res = p.returncode != 0 and "use --aa" in p.stderr
    print("same dir without --aa rejected:", "ok" if res else "FAIL"); ok &= res
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

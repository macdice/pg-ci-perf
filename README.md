# pg-ci-perf

Decide, with statistics, whether a PostgreSQL change makes a CI step (e.g.
`Test world` on macOS) faster or slower on GitHub-hosted runners.

`pg-ci-perf.py` runs **on your machine** for as long as it needs (hours or
overnight), drives GitHub Actions, pools the results, and stops when the
confidence interval is narrow enough or a maximum is reached. Every sample
or wave runs on fresh VMs, so no single job comes near the 6-hour limit.
State is saved after each step: Ctrl-C, then re-run the same command to resume.

## Three modes

| | `--mode workflow` (default) | `--mode vm` | `--mode local` |
|---|---|---|---|
| What runs | PostgreSQL's **own** `pg-ci.yml`, in your fork | this repo's `compare.yml` + a profile | any command, in two build dirs on this machine |
| Sees changes to `pg-ci.yml` (sysctls, env, runner, packages) | **yes** | no (profile is a snapshot) | n/a |
| Pairing | base & target launched together on *different* VMs | base & target interleaved on the *same* VM (RMIT) | interleaved on this machine (RMIT) |
| Noise | high: needs many samples | low: needs far fewer | usually lowest |
| Per-test data | parsed from the job log | meson `testlog.json` | meson `testlog.json` |

Use **workflow** mode when the change touches CI itself, or to confirm a
result end-to-end. Use **vm** mode for code changes that need a precise answer
on CI hardware. Use **local** mode for early experiments on an OS you have at
hand: no GitHub at all.

### workflow mode, in detail
For each sample, pg-ci-perf makes two empty commits: one on top of the base
commit and one on top of the target commit. Their messages contain
`ci-os-only: <os>` and a `pg-ci-perf-experiment: <id>` marker. It pushes
them **atomically, in one push**, to these branches in your fork:

| pair slot | branches |
|---|---|
| 1 (the only one with the default `--parallel 1`) | `pg-ci-perf-base`, `pg-ci-perf-target` |
| *k* (with `--parallel k` or more) | `pg-ci-perf-base-k`, `pg-ci-perf-target-k` |

`pg-ci.yml` cancels a branch's in-progress run when that branch gets a new
push. So each pair in flight needs its own branches, and a slot is reused
only after its previous pair has finished. When both runs finish:
* `Test world` duration comes from the jobs API (step `started_at` → `completed_at`);
* per-test durations come from meson's progress lines in the job log (needs `gh` auth);
* the runner image version is recorded from the log header, and pairs that ran on
  different image versions are flagged (`--same-image-only` drops them);
* the two branches are deleted.

**It never clobbers a branch.** Before using a slot it checks the fork:
* If a branch with that name exists and wasn't made by pg-ci-perf, it stops
  with an error and leaves the branch alone.
* If the branch belongs to *another* pg-ci-perf experiment, it also stops.
  That experiment may still be running, and pushing would cancel its run.
* Only leftovers from this same experiment (after a crash) are removed.

It enforces this with git, not just politeness:
* Branches are created with `--force-with-lease=<branch>:`, which means "must
  not exist", in an `--atomic` push.
* They are deleted with a lease on the exact commit it pushed. So if you
  push your own work to `pg-ci-perf-base` mid-run, it will not delete it.

### local mode, in detail
Point it at two existing build directories, for example two meson build
dirs from different worktrees, or the same source tree configured two ways:

```sh
./pg-ci-perf.py run my-idea --base-dir ~/pg/master/build --target-dir ~/pg/my-idea/build
./pg-ci-perf.py run my-idea-regress --base-dir ... --target-dir ... --suite regress --suite isolation
./pg-ci-perf.py run noise --base-dir ~/pg/master/build --aa         # calibrate this machine
```

* Before the first round it runs `--setup-cmd` once in each dir. The default
  is `meson test -q --suite setup --logbase setup`, which also rebuilds
  anything stale and refreshes `tmp_install`.
* Each round runs `--cmd` in both dirs in random order. The default is
  `meson test --no-rebuild -q --print-errorlogs --no-suite setup`, plus any
  `--suite` options. `--clean` (`rm -rf testrun`) runs before every trial.
  Any command works, e.g. `--cmd 'pgbench ...' --testlog ''`.
* It stops when the 95% CI half-width ≤ `--precision`, which defaults to
  0.01 (±1%) in local mode because a quiet machine can afford it, or at
  `--max-pairs` (100) rounds. The minimum is `--min-pairs` (10).
* There is a discarded warm-up round at each (re)start. Ctrl-C and rerun
  the same command to resume.
* On macOS it holds a `caffeinate -i` assertion so the machine doesn't idle-sleep.
  `--max-load 2` makes each trial wait until the 1-minute load average is
  below 2, which helps if you keep using the machine.
* The result applies to *this* machine. Interleaving cancels slow drift
  (thermal throttling, a backup kicking in), but not effects that hit only one
  variant. Close the browser, plug in the laptop, and on Linux consider the
  `performance` CPU governor.

## Statistics

* Per pair/round: `d = log(t_target / t_base)`. The estimate is the mean of
  `d` (a geometric-mean time ratio). In vm mode its CI comes from a two-level
  bootstrap over VMs, then rounds (Kalibera & Jones). Workflow mode (one pair
  per VM pair) and local mode (one machine) have no hierarchy to resample,
  so they use a Student-t interval on the paired differences. The percentile bootstrap is
  anti-conservative at small n: in simulated A/A runs it gave ~16% false
  positives at 6 pairs and ~10% at 10, vs ~5% for t. Wilcoxon signed-rank p
  is secondary.
* **Stopping is precision-based**: stop when the 95% CI half-width ≤
  `--precision`. Waiting for p < 0.05 would inflate false positives.
  The verdict uses an equivalence band of ±2×precision (`--rope` in
  `analyze.py`): *faster*, *slower*, *no meaningful change*, *inconclusive*.
  With a band of 2×precision, a converged run with no real effect normally
  reads *no meaningful change* rather than *inconclusive*.
* In workflow mode the report adds a **pairing check**: an unpaired estimate
  with a rank-sum p-value, plus the correlation between base and target runs
  launched together. If that correlation is near zero, launch-time pairing buys
  nothing and the unpaired (rank-sum) view is just as good.
* **Per-test** paired comparison with Benjamini–Hochberg FDR. It often
  pinpoints the effect long before the whole step converges.

## Setup

1. `gh auth login` and `gh auth setup-git` (to push over https).
   `pip install numpy scipy`.
2. **workflow mode:** have a fork of postgres with Actions enabled and the
   repository variable `PG_CI_ENABLED=1` (see `src/tools/ci/README`). Let CI
   run once on the fork's default branch, so the MacPorts/ccache caches
   exist; new branches can restore caches from the default branch.
3. **vm mode:** push this repo to GitHub (public repos get free macOS
   minutes). Profiles live in `profiles/`; `macos.json` mirrors the
   Dec 2026 `pg-ci.yml` macOS job, with `{tree}` standing for each tree's
   path, e.g. `TEMP_CONFIG`.

## Usage

```sh
# Always calibrate first: how noisy is it, and how many samples do we need?
./pg-ci-perf.py run cal-macos --aa --fork you/postgres

# A patch that changes pg-ci.yml (e.g. sets a sysctl):
./pg-ci-perf.py run sysctl-test --fork you/postgres --target you/postgres@ci-sysctl

# A code change, precise same-VM comparison:
./pg-ci-perf.py run fast-regress --mode vm --harness-repo you/pg-ci-perf \
    --target you/postgres@faster-regress

# Re-print the report at any time (also written to pg-ci-perf-state/<name>/report.md):
./pg-ci-perf.py report sysctl-test
```

Useful knobs: `--precision 0.03` (±3%), `--min-pairs` (default 10)
/ `--max-pairs`, `--parallel` (default 1; each extra slot adds a
`-k` branch pair, and macOS concurrency on free accounts is small), `--job "macOS - Meson" --step "Test world" --os macos` (other
jobs work too, e.g. `--os linux --job "Linux - Meson"`), `--no-merge-base`,
`--vms/--rounds/--max-waves` (vm mode).

## Files

```
pg-ci-perf.py                  orchestrator (all three modes)
scripts/run_trials.py          RMIT trial runner (vm and local modes)
scripts/analyze.py             statistics + markdown report (used everywhere)
.github/workflows/compare.yml  one vm-mode wave = one dispatch
profiles/*.json                vm-mode recipes
tests/test_pg_ci_perf.py       offline simulation of workflow mode
tests/test_local_mode.py       local mode against a stand-in `meson`
```

## Caveats

* Workflow mode measures whatever CI does, including cache restores. A cold
  MacPorts or ccache cache changes build steps, not `Test world`, but keep
  an eye on it.
* Image updates happen mid-experiment. Check the mismatch warning, and
  consider restarting if the image changed partway through.
* Fewer than 3 VMs per wave in vm mode can't capture host-to-host variation.
* Per-test timings in a parallel run include contention from other tests;
  treat them as pointers.
* If the patch changes which tests run, compare the per-test table, not the
  whole step.

## References

* A. Abedi, T. Brecht. *Conducting Repeatable Experiments in Highly Variable Cloud Computing Environments.* ICPE 2017.
* C. Laaber, J. Scheuner, P. Leitner. *Software Microbenchmarking in the Cloud. How Bad is it Really?* EMSE 2019.
* T. Kalibera, R. Jones. *Rigorous Benchmarking in Reasonable Time.* ISMM 2013.
* L. Bulej et al. *Duet Benchmarking: Improving Measurement Accuracy in the Cloud.* EMSE 2020.

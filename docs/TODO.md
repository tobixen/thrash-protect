# TODO List for thrash-protect

Updated 2026-02-12 with GitHub issue cross-references.

Background reading:
[incident-2026-08-09-io-starvation.md](incident-2026-08-09-io-starvation.md) —
a real false positive where IO starvation, not memory shortage, drove the
trigger; several items below come from it.  Fixes 1–3 from that document (PSI
swap floor, anon/file refault weighting, IO-pressure veto) are implemented,
fix 4 (the pgid rollup described under Fork Bomb Protection below) in part;
5–7 are still open.

[incident-2026-09-03-swap-exhaustion.md](incident-2026-09-03-swap-exhaustion.md) —
the mirror-image case: a hard freeze with swap 100 % full, where the tool
triggered continuously and did not help.  Fixes 1–4 there are implemented;
5 and 6 are the victim-decay and page-residency items below.

## Design principles

Recorded here because several TODO items only make sense against them, and
because a reader coming to the code cold tends to mistake the third one for a
bug.

* If the computer starts looking clogged, stop something.  If it still looks
  clogged, stop something else — and repeat until things look OK.  If it does
  not look clogged any more, resume a process.
* This presumes the meters being probed are accurate, have good resolution, and
  can say more or less immediately whether the last thing the script did made
  the situation better or worse.  A five-minute load average is useless for
  that; **PSI also lacks good enough resolution**.  Most of the hard problems in
  this list trace back to that gap.
* Processes occasionally getting frozen for half a second, and perhaps even the
  same process over and over again, **is acceptable**.  It is also a signal that
  it may be time to look into memory usage and add RAM or swap.  When judging
  whether a server has enough memory, the thrash-protect log is one of the first
  things to look at.  (On a laptop, a warning symbol in waybar when
  thrash-protect is doing something serves the same purpose.)
* Fairness towards the frozen processes was never a design goal.  Hitting the
  same process over and over is unacceptable *if some other process is creating
  havoc in the meantime*; otherwise it is merely unfair, which is not good but
  does not need fixing.
* The algorithm is primarily designed to make thrashing less harmful on a box
  with **sufficient** swap.  Extending it to delay OOM situations was a
  hypothesis, and may turn out to be wrong thinking — perhaps the answer there
  is to let the OOM killer do its job and/or make more swap available.  One
  thing is clear either way: if the previous stop was made because of rapid
  memory consumption, the process must not be resumed on the next tick just
  because the box is not thrashing.

## v1.1.0

SSD-backed swap may go full rather quickly.  I want to extend the scope of thrash-protect to not only protect against heavy thrashing, but also to protect against OOM-situations.

General idea: in addition to stopping processes when there are two-way swapping, thrash-protect should also stop processes when a linear projection of memory usage gives indications that all memory will be spent within (configurable value:) an hour.

The devil is in the details here.  Memory usage may go pretty fast up and down.  A "linear prediction" needs two observations, and under ordinary circumstances (no thrashing, plenty of memory, no stopped processes) it's needed with some distance between those two observation points.  We should have shorter distance between the observation points when there is less memory available.  We should have very small observation intervals when we're actively stopping and resuming processes.

It should be considered if those ideas are sane, and the details should be fleshed out before starting implementation.

## High Priority

### ~~SSD Auto-detection (GitHub #27)~~ ✅ Partially done

SSD auto-detection was implemented in v1.1.  zram is now detected as its own storage type and weighted like zswap.  The OOM predictor counts zram's free space only for the RAM it can save, using the live compression ratio.  Whether thrash-protect helps once zram is actually full is untested.

Known gaps, both closed:

* ~~The storage type and zram-awareness are decided once, at startup.~~
  /proc/swaps is now probed again once a minute (`SWAP_REPROBE_INTERVAL`),
  except while busy or while anything is frozen, so zram swap enabled after
  the daemon started is picked up.  Settings given explicitly, including
  `--storage-type`, are left alone, and a failed probe keeps the last known
  type.
* ~~zram writeback sends zram pages to disk, yet they are weighted and
  counted as compressed RAM.~~  Writeback is triggered from userspace, so a
  `backing_dev` alone puts nothing on disk.  A zram device whose
  `/sys/block/zramN/bd_stat` shows pages on the backing device now counts as
  disk swap on that device, both in detection and in the OOM predictor.
  It is all or nothing: a device with a few pages written back is weighted
  as disk.

### ~~Use /proc/pressure for Thrash Detection (GitHub #28)~~ ✅ Done

Implemented as PSI amplification on swap-based detection. Configurable via `--use-psi`/`--no-psi` and `--psi-threshold`. Falls back to swap counting on older kernels.

The amplifier is now gated, after it was found to convict on page-cache
refault pressure alone — see
[incident-2026-08-09-io-starvation.md](incident-2026-08-09-io-starvation.md).
It requires a minimum swap signal in both directions (`--psi-swap-floor`), is
scaled by the anonymous share of workingset refaults, and is vetoed outright
when IO pressure explains the stall (`--io-pressure-threshold`).

Two follow-ups from the review of that work:

- ~~The IO-pressure veto reads io `full`, while memory PSI deliberately reads
  `some`.  Needs a measurement from a multi-core host before changing.~~
  **Measured, no change needed.**  On the 8-core host of
  [incident-2026-09-03-swap-exhaustion.md](incident-2026-09-03-swap-exhaustion.md),
  during a genuine memory collapse, `iofull` read 5 → 6 → 13 → **2** → **0** %
  while `iosome` reached 61–76 %; tasks were stalled on memory, not on IO.
  Against the 1-vCPU Aug-09 host at `iofull` 84.8 %, `full` separates the two
  cases cleanly and the veto correctly stayed out of the way.  Switching to
  `some` would have vetoed a real emergency.
- ~~`/proc/vmstat` is now parsed three times per interval (`get_pagefaults`,
  `get_swapcount`, `get_workingset_refaults`), in a daemon that polls faster
  the busier it gets.  One read into a dict of the handful of keys of interest
  would do — related to fix 5 in the incident document, which criticises
  thrash-protect for adding to the IO load it is reacting to.~~
  **Done:** `read_vmstat()` reads the file once per `SystemState` sample and
  the three consumers take the parsed dict.

### Fork Bomb Protection (GitHub #39)

Thrash-protect does not protect sufficiently against fork bombs.  It should be more aggressive in suspending parent processes when a fork bomb is detected (rapid process creation from the same parent).

**Partly done:** `ForkBombProcessSelector` (`--fork-bomb-threshold`) catches
large families of same-named processes, such as runaway recursive scripts.  See
[incident-2026-10-16-fork-chain.md](incident-2026-10-16-fork-chain.md).  Wide
fork bombs and the batch-job case below are still open.

A test against a real 1500-deep chain on 2026-10-16 found two more gaps:

* ~~Descendants stopped by `stop_descendants()` keep their `oom_score_adj`.
  Only the family members seen in the scan get 1000.~~
  **Done:** children stopped after the scan are marked too, as are the
  selected pids when they are frozen.
* ~~A family must grow by `threshold // 10` between two consecutive fork bomb
  scans.  Those run only on ticks that freeze something, so this is roughly
  60 processes per second while memory is short.  A slower chain, such as
  a memory-heavy script that takes a while per level, is never detected.
  Comparing against an older sample instead of the previous one would help.~~
  **Done:** family growth is measured against a low-water baseline kept
  across scans, so slow growth accumulates until it crosses the threshold.

Related to #12 (parent process freezing).

The same rollup is needed for a non-malicious case: a fork-heavy batch job
(`find / | xargs -n100 grep`) respawns its worker so fast that victim selection
can never signal it, and falls through to innocent long-lived services instead.
Aggregating `/proc/<pid>/io:read_bytes` and fault counters by pgid/session/cgroup
would serve #39, #12 and that case at once.  See
[incident-2026-08-09-io-starvation.md](incident-2026-08-09-io-starvation.md),
fix 4.

**Partly done:** `ProcessGroupProcessSelector` (`--pgroup-share`) rolls major
faults, reaped children's included, up by pgid and freezes the whole group
when it caused most of them.  Still open:

* `read_bytes` is not counted, nor sessions or cgroups.  Reading
  `/proc/*/io` doubles the files read per scan, in a daemon already
  criticised for adding to the IO load it reacts to.
* Faults of a reaped child that no sample saw count for its parent's group,
  also when the child had a group of its own.  Those up to the last sample
  are taken off the parent's count again, but only the parent the child had
  then; a child reparented since is still counted twice, by its reaper.
* A group refrozen later (`LastFrozenProcessSelector`, the blacklist) is the
  stored pid list, less members that have left the group: workers started
  since are not added.  The stopped parents cannot start more, and one still
  running is found by the next group scan.
* Only a process group as a whole is frozen; the long-quantum and
  round-robin parts of the incident document's concentration test are not
  built.
* Tried on a laptop (SSD swap) only with the job in a memory-capped scope
  of its own: the group selector found the whole job, and froze no other
  group.  The per-pid selectors still froze bystanders in the same runs,
  and may freeze the job's scope before the group selector's turn.  A
  respawning job that shares its cgroup with other processes is not yet
  tried.

### Victim choice when the box re-clogs seconds after every resume

The preference for the last resumed process now lapses after
`--blacklist-expiry-time`, which settles the quiet-day pattern.  It does not
touch the fast cycle of
[incident-2026-09-03-swap-exhaustion.md](incident-2026-09-03-swap-exhaustion.md):
there the box clogged again within seconds of every resume, so the
256 MB-capped zimbra JVM was re-picked inside the window 41 times out of 66,
ratcheting its blacklist allowance to the cap, while bedework's 2.4 G JBoss —
the process the kernel eventually killed — was frozen once.  A re-clog right
after a resume is evidence against the resumed process only if refreezing it
helps; when it does not, the next pick should go to a different selector.
Whether that counts as a defect or as the incremental design working is open.

### Keeping the terminal alive needs page residency, not a whitelist

The `cmd_whitelist` only divides a process's score for being SIGSTOPped.  It
does nothing to keep that process's pages resident, so a whitelisted terminal is
still refaulting its own `.text` on every scheduling quantum once the kernel
starts evicting executable pages.  During
[incident-2026-09-03-swap-exhaustion.md](incident-2026-09-03-swap-exhaustion.md)
`sway` and `foot` were both whitelisted, both stayed unfrozen, and the desktop
was still completely unusable.

If "the sysadmin keeps a working terminal while the box degrades" is a goal —
and it is one of the stated reasons the project exists — then the mechanism has
to be something else.  `memory.min` on a protected cgroup v2 slice is the
purpose-built tool; `MemoryMin=` in a systemd drop-in for the session scope is
the cheap version.  Neither belongs inside the daemon necessarily; documenting
the recipe may be enough.

### The primary signal is weakest when swap is full

`swap_product` multiplies the swap-in delta by the swap-out delta.  A full swap
device drives both towards zero, so detection is at its weakest exactly when the
box is least recoverable — and recovers its strength the moment the OOM killer
frees enough anonymous memory for the kernel to write to swap again.  In
[incident-2026-09-03-swap-exhaustion.md](incident-2026-09-03-swap-exhaustion.md)
the busiest minute of the whole event was the one *after* the reaping.

The OOM predictor is supposed to cover this gap.  Options, none obviously right:
make the predictor level-sensitive as well as rate-sensitive (`oom_low_pct`
defaults to 100.0, which disables the level check entirely); bring in
`workingset_restore_file`, which counts pages that were active when evicted and
so distinguishes working-set thrashing from a streaming read; or accept per the
design principles that an out-of-swap box is the OOM killer's problem and say so
in the documentation.

Partly addressed: `--oom-floor-pct` (default 5) adds a level trigger, and
`--oom-floor-mem-pct` (default off) one on RAM alone once swap is exhausted.
A box run with full swap on purpose has to set `--oom-floor-pct 0`.

### OOM predictor observation window vs. the actual tick rate

`MemoryExhaustionPredictor._find_observation_at` accepts an observation only
within +/-window/2 of the target age, where the window derives from the
*configured* interval.  Under load the loop does not run at the configured rate:
during the second occurrence in
[incident-2026-09-03-swap-exhaustion.md](incident-2026-09-03-swap-exhaustion.md)
it managed 19 iterations in 51 seconds - 0.37/s against 2/s nominal - and every
scale reported "no past observation" for the whole descent.  A tolerance that
assumes the nominal rate goes blind exactly when it is needed.

Options: scale the tolerance by the observed inter-tick spacing, or drop the
fixed `_SCALES` in favour of fitting whatever observations actually exist, which
is the direction the class docstring already wonders about.  Note also that the
fast scale's 10 s horizon rejected an `eta=14s` projection one second before the
OOM killer ran, and that `oom_low_pct` defaults to 100.0, so 2.0 % of resources
remaining raises no alarm on its own.

### Parent Process Freezing / Job Control (GitHub #12)

Suspending a child process causes side-effects for the parent sometimes (notably, bash job control and sudo).  Current workarounds exist (resuming session/group process IDs, freezing parent before child for bash/sudo), but a more general solution is needed.

**Possible approach**: Always freeze the parent process before suspending a child (possibly recursively, but never freezing PID 1).  Needs more research and testing.

### Resume everything on SIGTERM

There is no SIGTERM handler, so `systemctl stop thrash-protect` (or a plain
`kill`) ends the daemon without the cleanup in `main()`, and leaves suspended
processes and frozen cgroups as they are.  The next start resumes them from
the state file, which hides it, but nothing does when the daemon stays
stopped, is uninstalled, or comes back with another `--state-file`.

A handler that raises `SystemExit` in the main loop is enough for `cleanup()`
to run.  To check: a stop during a freeze resumes everything and removes both
state files, and a stop in the middle of freezing a process group does not
leave some of it out.  The workaround in INSTALL.md, "Monitoring", can go then.

## Medium Priority

### Swap product threshold refactoring

Currently `check_swap_threshold` normalizes inside the product and compares to 1.0:

```python
swap_product = (combined_in / eff_threshold) * (combined_out / eff_threshold)
ret = swap_product * psi_weight > 1.0
```

The actual trigger condition is therefore `combined_in * combined_out * psi_weight > eff_threshold²`,
which is non-obvious. A cleaner formulation would remove `eff_threshold` from the product and compare
directly to a threshold value:

```python
swap_product = combined_in * combined_out
ret = swap_product * psi_weight > threshold
```

This makes the trigger level explicit in the comparison rather than hiding it in two denominator divisions.
The default `threshold` would change from 4 to something like `(4 * 8)²  = 1024` (eff_threshold² for unknown storage),
which is a breaking change in config semantics and needs a migration note.

### OOM Protection Tuning

The v1.1 OOM protection uses a simple two-point linear projection. Future improvements:
- Exponential smoothing or weighted moving average for more stable predictions
- Adaptive horizon based on system memory size
- Per-cgroup memory tracking for targeted predictions

### zram loose ends

Unverified side effects of making thrash-protect zram-aware, to be checked
against `--diagnostic` logs from a zram box before changing anything:

- `pgmajfault_scan_threshold` is derived as `swap_page_threshold * 4`, so on
  zram it went from 256 (when zram counted as SSD) to 2048, and the page-fault
  scan runs far less often.  Major faults on zram are zram swap-ins, which are
  cheap, so the higher bar may well be right.
- The OOM predictor values free zram space with the compression ratio measured
  on that tick.  A swing from 3.1 to 2.9 on 8 GiB of free zram moves "available"
  by about 180 MB at once, which the short scale might read as a trend.  If the
  logs show it, smooth the ratio over the observation window.
- `detect_swap_storage_type()` reports "ssd" for zram next to swap it cannot
  classify, and a swap *file* is always unclassifiable (`rotational` is only
  read for block devices).  A swap file on a spinning disk next to zram
  therefore gets the SSD weight of 8 instead of 128.  Resolving a swap file to
  the block device holding it would fix both this and the plain swap-file case.

### ~~Visual Feedback When Throttling (GitHub #38)~~ ✅ Done

Feature request: provide visual feedback (e.g. mouse cursor change) when thrash-protect is actively throttling processes.  Solved outside the daemon by the waybar module and sway window-title indicator in `extras/`.  Other desktop environments are open to contributions.

## Low Priority

### An unstamped `make install` still reports a stale dist-info's version

`make install` stamps `__version__` only when it knows a version: from a
`.tag.*` file, `git describe` or `version=` on the command line.  From a
tarball without `.git` none of these exist, the literal stays `DEVELOPMENT`,
and a `*.dist-info` left behind by a removed package answers instead.  Always
stamping something (`0+unknown`, say) would close that, but it changes what
such installs report.

### Nix flake checks in CI

`nix flake check` builds the package, runs the unit tests in the Nix sandbox
and boots a NixOS VM with the service enabled, but nothing runs it except a
human.  The sandbox is where the pid-collision test failure (pytest running
as pid 200) showed up, on a host rebuild rather than in CI.  A GitHub Actions
job with `cachix/install-nix-action` running `nix flake check -L` would catch
that class of breakage; the VM test needs KVM, which the hosted Ubuntu runners
provide.

### Package Structure

Consider restructuring as a proper Python package:

```
src/
  thrash_protect/
    __init__.py
    __main__.py
    core.py
    selectors.py
    config.py
```

This would allow:
- Cleaner imports
- Better separation of concerns
- Easier testing

### Review Process Whitelist

The default `cmd_whitelist` may need updating for modern systems:
```python
[
    "sshd",
    "bash",
    "xinit",
    "X",
    "spectrwm",
    "screen",
    "SCREEN",
    "mutt",
    "ssh",
    "xterm",
    "rxvt",
    "urxvt",
    "Xorg.bin",
    "Xorg",
    "systemd-journal",
]
```

Consider adding:
- `systemd`
- `dbus-daemon`
- `polkitd`
- Common container runtimes

## Completed

- ✅ Hold OOM-driven freezes past the swap-based all-clear (`--oom-hold-ticks`)
- ✅ Escalating hold for repeat offenders (`--blacklist-escalation-cap`)
- ✅ Scheduling priority for the daemon in the packaged systemd unit
- ✅ SSD auto-detection for swap threshold (done in v1.1)
- ✅ OOM protection / memory exhaustion prediction (done in v1.1)
- ✅ Add type annotations (done in v1.1)
- ✅ Fix bare except clauses (done in v1.1)
- ✅ Encapsulate globals into ThrashProtectState class (done in v1.1)
- ✅ PSI-based thrash detection (done in v1.0)
- ✅ Remove Python 2 compatibility code (done in 0.15.x)
- ✅ Migrate tests from nose to pytest (done in 0.15.x)
- ✅ Add pyproject.toml with modern build system (done in 0.15.x)
- ✅ Add GitHub Actions CI/CD (done in 0.15.x)
- ✅ Automatic versioning via setuptools-scm (done in 0.15.x)
- ✅ PSI-based thrash detection (GitHub #28, done in 1.0.x)

## GitHub Issues Summary

| Issue | Title | Status | TODO Section |
|-------|-------|--------|-------------|
| #12 | Parent process getting frozen | Open | High: Parent Process Freezing |
| #26 | Store temp files on /dev/shm | **Closed** | ✅ Done (`--state-file`) |
| #27 | Configuration for ZRAM/SSD swap | Open | High: SSD/ZRAM Default Settings |
| #28 | Detect thrashing using PSI | **Closed** | ✅ Done |
| #29 | Audio stuttering | **Closed** | N/A |
| #38 | Mouse cursor visual feedback | **Closed** | ✅ Done (`extras/`) |
| #39 | Fork bomb protection | Open | High: Fork Bomb Protection |

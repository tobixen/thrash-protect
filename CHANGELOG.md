# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project should adhere to [Semantic Versioning](https://semver.org/spec/v2.0.0.html) - though PEP440 takes precedence for pre-releases.

For changes prior to v1.0.0, see the ChangeLog file in the v0.15.8 release.

## [Unreleased]

Most of this release is about thrash-protect suspending processes when it
should not:

* on a busy but healthy box reading a lot of file data;
* on zram swap, where it both over-weighted swap traffic and miscounted free
  memory;
* and, after an OOM-driven suspension, resuming the process again at once
  while swap was full.

### Added

* A Nix flake with a package and a NixOS module
  (`services.thrash-protect`).
* `--psi-swap-floor`, `--io-pressure-threshold` and
  `--io-pressure-veto`/`--no-io-pressure-veto` - see the first item under Fixed.
* `--oom-hold-ticks`, holding releases after an OOM-driven suspension.
* Fork bomb protection (https://github.com/tobixen/thrash-protect/issues/39).
  When 300 or more processes of the same name descend from each other, or are
  orphaned under the same parent in the same control group, and the group
  keeps growing, its newest processes and everything they have started since
  are suspended, and kept suspended for a minute (`--fork-bomb-hold`) whatever
  the memory situation, since resuming a fork bomb restarts it.  That stops a
  runaway recursive script.  A big but steady group, such as the workers of a
  database or web server, is left alone.  The whole group is also made the
  kernel OOM killer's first choice (`oom_score_adj` 1000, which stays after
  the processes are resumed), so it kills the fork bomb rather than everything
  else on the box.  `--fork-bomb-threshold` sets the size, and 0 turns it off.
* Whole process groups as victims (`--pgroup-share`, default 50; 0 turns it
  off).  A batch job that keeps starting new short-lived workers, such as
  `find / | xargs grep`, could not be suspended: the worker causing the
  trouble had exited before it could be stopped, and an innocent long-lived
  process was suspended instead.  Page faults are now also added up per
  process group, those of workers that have already exited included, and
  when one group caused more than half of them, at a rate that counts as
  thrashing (`--swap-page-threshold` per `--interval`), the whole group is
  suspended, parent first.  The blacklist does not count towards that
  half, it only decides between groups above it.  A group holding a whitelisted
  process other than a shell, such as the window manager, is suspended only
  when it caused 64 times (`--whitelist-score-divider`) as many faults as
  everything else.
* `--blacklist-escalation-cap`, bounding the growing hold on repeat offenders.
* `--storage-type zram`, auto-detected.
* `--oom-floor-pct` (default 5) and `--oom-floor-mem-pct` (default off), an
  absolute floor for OOM protection.  The predictor only reacts to memory being used
  up fast, so a box parked at the edge with nothing moving never triggers it -
  on one machine available memory sat at 3 % with swap full for sixteen
  minutes before the OOM killer ran.  Now the biggest memory consumer is
  suspended whenever available memory plus weighted free swap is below 5 % of
  the weighted total and available memory below 10 % of RAM;
  `--oom-floor-mem-pct` does the same for RAM alone once swap is exhausted.
  The aim is friction that buys time, not stopping everything: at most one
  suspension per `--oom-hold-ticks`, and at most three processes suspended for
  the floor (`--oom-floor-max-frozen`), after which they are only held until
  the floor clears.  Reaching the floor is logged once, as a level rather
  than a prediction.  On a box that runs with full swap on purpose, set
  `--oom-floor-pct 0` to disable it.
* `--log-file` and `--state-file` (`THRASH_PROTECT_LOG_FILE`,
  `THRASH_PROTECT_STATE_FILE`) move the log and the list of suspended
  processes (https://github.com/tobixen/thrash-protect/issues/26).

### Fixed

Thrash-protect could suspend processes on a busy system that was not
thrashing at all.  Anything that reads more file data than fits in the page
cache - a backup, a virus scan, a `find` across the whole disk - drives memory
pressure up through page-cache refault, and that pressure was enough to
amplify a couple of stray swap pages past the trigger.  The result was healthy
services being stopped and restarted for hours while the process actually
responsible ran undisturbed.

Three things now have to agree before pressure counts as thrashing:

* swap has to be moving in both directions, not just a page or two
  (`--psi-swap-floor`, default 2 pages);
* the pages coming back have to be anonymous rather than file-backed, on
  kernels that report the two separately (Linux 5.9+);
* the disk must not be so busy that it explains the stall on its own
  (`--io-pressure-threshold`, default 50%; `--no-io-pressure-veto` to switch
  this off).

Swap traffic heavy enough to trigger unamplified is never suppressed, and
kernels too old to report the new counters behave as before.  Amplification is
now reduced in proportion to how file-backed the refaults are, so a box that is
genuinely thrashing *and* reading a lot of file data is detected less eagerly
than it was - deliberately, since that is the case the old code got wrong.

A process suspended because memory was being consumed rapidly could be resumed
on the very next tick, on the grounds that the box was not thrashing.  With
swap full there is no swap traffic to observe, so that all-clear was answering
a question it had never measured, and the process it had just stopped was let
straight back in.  After an OOM-driven suspension nothing is now resumed for a
few ticks (`--oom-hold-ticks`, default 4; 0 disables it).  The hold is
system-wide rather than per-process - a prediction says the whole box is in
trouble - and it is not armed by a prediction that found nothing to suspend.

A process that caused the box to clog again immediately after being resumed was
supposed to stay suspended longer the next time round, but the repeat-offender
blacklist reset its allowance on every re-offence, so the hold never grew.  The
allowance now grows with each re-offence, up to
`--blacklist-escalation-cap` times `--blacklist-max-skip-count` (default 8 x 3),
and a process that behaves for a whole expiry window starts over.  Expiry is
now checked once per cycle rather than only when something is resumed, so an
escalated hold really does lapse during a long event.

After a resume, the resumed process stayed the first suspect until it exited,
so a clog minutes later sent thrash-protect back to it instead of to the actual
memory hog.  The preference now lapses `--blacklist-expiry-time` (default 60 s)
after the resume.

That preference also offered a process that had already been suspended again:
the check for "already suspended" never matched an ordinary entry.  It now
does, so the cycle goes on to pick another process.

zram swap was detected as an SSD, and every page compressed into it was
weighted eight times as heavily as the same page compressed into zswap.  On a
zram-only laptop that froze processes on bursts of writes to zram with almost
nothing coming back - 37 times in eleven hours of ordinary use, with no memory
pressure to speak of; weighted like zswap it would have been 3.  zram is now
recognised as its own storage type (`--storage-type zram`) and counted like
zswap.  A zram device that shares the box with disk swap still gets the disk
weighting, as the kernel counts both in the same counters, and so does an
explicitly configured `swap_page_threshold`, which was chosen with that
weighting in mind.  So does a zram device once it has written pages back to
its `backing_dev` (writeback is triggered from userspace; `bd_stat` shows
what is on the disk).  The storage type is probed again once a minute, when
nothing is frozen, so zram swap enabled after thrash-protect started is
picked up.

The example configuration files set `swap_page_threshold = 4`, the HDD value,
so a copy of them in `/etc` defeated the SSD auto-detection: on an SSD it
triggered at 32 pages instead of 512.  The setting is now commented out.  If
you copied an example file, remove that line from your copy.

After every OOM-driven suspension the OOM predictor threw away its whole
observation history, so its 60-second scale had no sample to compare against
for the next 30 seconds.  With suspensions every few seconds it never had one,
and only the short scales, which need a steep decline to fire, were left -
blind to the slow, steady slide that ends with the OOM killer.  The history is
now kept.  An observation from before the suspension still only counts once
memory has kept falling since it, and at that slower pace if it is slower, so
a suspension that stopped the decline does not trigger another.

The OOM predictor counted free zram space as headroom on top of free RAM,
although zram lives in that same RAM, and it read every page moved into zram as
a loss of more than two pages even when the move freed memory.  On a zram
laptop it froze processes four times with over 5.7 GiB of RAM available.  Free
zram space now only counts for the RAM it can actually save, using the live
compression ratio of the device.

`sudo make install-sway-extras` put the sway indicator's systemd user unit in
root's home directory, so `systemctl --user enable` reported that it did not
exist.  It now goes to `/usr/local/lib/systemd/user/`.  The unit also hooked
into `sway-session.target`, which nothing defines on a stock install; it now
uses the standard `graphical-session.target` (see `extras/README.md` for
plain sway without a session manager).

The sway indicator rarely marked anything: it looked for a window owned by
the frozen process itself, but the processes thrash-protect freezes are
usually browser renderers, programs in a terminal and the like, which own no
window.  It now marks the window of the nearest ancestor, and for a process
in a tmux pane, the terminal of each tmux client showing that pane.  Where
that ancestor owns several windows, all of them are marked `[FROZEN?]`.

A runaway shell script that kept calling itself built a chain of over a
thousand nested bash processes, and thrash-protect crashed with a
`RecursionError` when it looked up the shells above the process it was about
to suspend.  The lookup is now a loop, and it suspends at most 32 shells
along with the process.

In the same incident thrash-protect suspended the user's own `systemd --user`
manager, freezing its whole cgroup, and with it every user service.  Systemd
managers and init are now never suspended.  When the frozen cgroup later
disappeared, thrash-protect retried resuming it twice a second and resumed
nothing else.  A cgroup that is gone is now dropped from the list.

A standalone install (`make install version=X.Y.Z`) on a box where an
uninstalled package had left its `*.dist-info` behind reported that package's
version rather than its own, which also kept the diagnostic logging for
development builds switched off.  The version set at install time now wins.

Stopping thrash-protect (`systemctl stop`, or a plain `kill`) while something
was suspended left it suspended until the next start.  On SIGTERM it now
resumes everything and removes its state files before it exits, and likewise
on SIGHUP, when the terminal it runs in is closed.  Ctrl-C did that already,
but could miss a process being suspended at that very moment.

### Changed

Shells doing job control are recognised by what they do, whatever their name
(https://github.com/tobixen/thrash-protect/issues/12).  They are suspended
along with the process they run, since they would otherwise take the terminal
back.  A shell that only runs a script is normally no longer suspended for the
sake of its children.  `--cmd-jobctrllist` now defaults to sudo alone; names given
there are suspended along with their children, as before.

Informational messages are now logged by default.  Without `--diagnostic` the
log level used to be left at warning, so a default install never logged
suspending or resuming a process (other than to its own log file), nor the OOM
predictor's "memory exhaustion predicted", which is the line to look for after
an unexpected suspension.  A default install therefore writes to the journal
on every suspension and resumption - during a long thrash that can be every
half second.  `--diagnostic` adds the per-interval arithmetic and the
process-selection scoring on top.  "Nothing to freeze found" is demoted to
debug, as it can repeat every tick during a long thrash.

The packaged systemd unit now asks for `Nice=-15` and `OOMScoreAdjust=-900`,
and limits its own restart rate.  The daemon has to be able to observe and act
while the machine is stalled, which is exactly when it is least likely to be
scheduled; `mlockall()` kept its pages resident but nothing protected its CPU
share.

`--diagnostic` output now reports `anon_fraction` alongside `io_vetoed` in the
`check_swap_threshold` line - it scales how hard memory PSI amplifies the swap
signal, and was previously visible only with `--debug`.  It reads `n/a` when
the sample never got as far as computing it.

In the same line, `disk_in`/`disk_out` are now called `pswp_in`/`pswp_out`,
after the kernel counters they come from: on zram they are not disk traffic.
The OOM predictor no longer says "within horizon" about an estimate that is
beyond it.  Two routine messages have been demoted - "relatively big time
delta observed" is now only shown with `--diagnostic` or `--debug`, and a
process vanishing before its details could be logged is info, not an error.

`--diagnostic` is far quieter.  It wrote six lines every half second whether
anything was happening or not - 184,000 lines in eleven hours on a laptop,
nearly all of them saying nothing triggered.  The OOM predictor now writes one
line per check instead of up to five, and quiet checks are reduced to a
once-a-minute heartbeat.  Anything near a threshold, and every check while
something is suspended, is still logged.

`/proc/vmstat` is now read once per interval instead of three times, the
parsed counters being shared by the page-fault, swap and refault checks.

The default whitelist now covers `sshd-session` and `sshd-auth` (the
per-connection processes of newer OpenSSH), the tmux server and clients,
Hyprland, Xwayland, `systemd-logind` and `polkitd`.  Names are matched exactly,
so the existing `sshd`, `tmux` and `hyprland` did not protect these.

### Removed

The `ubuntu` Makefile target.  It needed debhelper and took its version from
`debian/changelog` rather than from `make`, and it did not work reliably; the
`debian` target builds a package that installs on Ubuntu as well.

## [1.1.2] - 2026-04-12

SSDs are different things than HDDs.  Some observations:

* It may take a long time to fill up a swap partition on an old
  spinning disk, but SSDs get filled up really fast.
* Thrash-protect is checking the IO-load to figure how badly thrashed
  a computer is.  This is not tuned for SSD - the box typically doesn't
  appear to be thrashed at all until it's suddenly out of memory (and
  at that time, thrash-protect goes crazy stopping basically
  everything)

This release is partially working around or solving some of those problems.

### Added

- **OOM protection**: Proactive memory exhaustion prediction.  The idea
  is that thrash-protect should progressively work harder to slow down the processes growing memory usage fastest before running out of memory - and hopefully trigger alarms or alerting the user so action can be taken before the OOM-killer strikes.  Configurable via `--oom-protection`/`--no-oom-protection`,
  `--oom-observation-window` (default 60s), `--oom-horizon` (default 600s),
  `--oom-swap-weight`, `--oom-low-pct` (default 100 = always predict; lower to
  predict only when available memory is below that percentage).
- **Repeat-offender blacklist**: Processes that are unfrozen and immediately
  cause re-thrashing (detected by `LastFrozenProcessSelector`) are blacklisted
  and kept frozen longer by skipping a configurable number of unfreeze cycles.
  Includes a deadlock guard for when all frozen items are blacklisted.
  Configurable via `--blacklist-expiry-time` (default 60s) and
  `--blacklist-max-skip-count` (default 3).
- **SSD auto-detection**: Automatically detects if swap is on SSD via
  `/proc/swaps` + `/sys/block/*/queue/rotational`. When SSD is detected,
  `swap_page_threshold` is raised from 4 to 64 to avoid false positives.
  Configurable via `--storage-type auto|ssd|hdd`.
- **zswap-aware thrash detection**: The swap product formula now includes zswap
  counters (`zswpin`/`zswpout` from `/proc/vmstat`, Linux 6.3+). Disk swap pages
  are weighted by `pswp_weight` (auto-detected: HDD=128, SSD=8) relative to zswap
  pages, reflecting the large speed difference between disk I/O and in-RAM compression.
  The effective zswap trigger level (`swap_page_threshold × pswp_weight`) is
  storage-type-independent (both HDD and SSD yield 512 pages). Configurable via
  `--pswp-weight`. Falls back gracefully to disk-only detection on kernels without
  `zswpin`/`zswpout` (pre-6.3).

### Changed

- **ThrashProtectState class**: Encapsulated global state (`frozen_items`,
  `frozen_cgroup_paths`, `num_unfreezes`, process selector, memory predictor)
  into a `ThrashProtectState` class with a module-level singleton. Module-level
  backward-compatible functions still available.
- `load_config()` now returns `(config_dict, explicitly_set_keys)` to support
  SSD auto-detection without overriding explicit user settings.
- **Diagnostic logging auto-enabled for dev builds**: When the version string
  contains pre-release markers (dev, alpha, beta, rc, .dirty), diagnostic
  logging is automatically enabled unless the user has explicitly disabled it.

### Code quality

- **Type annotations**: Full type hints throughout with `from __future__ import annotations`.
- Bare `except:` clauses replaced with `except Exception:` (4 occurrences).
  E722 now enforced via ruff.

## [1.1.1] - 2026-04-12

See v1.1.2.

## [1.1.0] - 2026-04-12

See v1.1.2.  I again forgot my good-old-rule to never release anything right before bedtime.  Only change between v1.1.0 and v1.1.2 is the last-minute polishing of the CHANGELOG entry.

## [1.0.5] - 2026-04-09

Some bugfixes and whitelistings added, as I've been having some troubles with thrash-protect lately.

### Fixed

- **Cgroup freeze bugs**: prevent self-freezing deadlock (thrash-protect could freeze its own
  cgroup, causing a deadlock), re-insert items on failed unfreeze instead of silently losing
  track of them (which caused an ever-growing frozen list under certain conditions), persist
  frozen cgroup paths to `/tmp/thrash-protect-frozen-cgroup-list` for crash recovery.
- Fix version embedding for standalone installs: switch to `importlib.metadata` with a
  `DEVELOPMENT` sentinel replaced by `sed` during install (avoids broken `_version.py` imports).
- **Extended whitelist for modern Wayland desktops**: `waybar`, `wireplumber`, `pipewire`,
  `swaync`, `swayidle`, `dbus-broker` are now protected from being frozen. Previously, freezing
  `waybar` could stall the sway compositor event loop via a full IPC socket buffer.

### Added

- **Sway/waybar integration extras**: visual indicator scripts and a systemd user service
  showing when thrash-protect is actively throttling processes (`extras/`).

### Removed

- Debian sysvinit init script (superseded by systemd service).

## [1.0.4] - 2026-02-12

My priority now is to produce rpm and deb packages.  This is done via the Makefile and a "make release" is needed for every attempt - hence I may need to change version numbers frequently until it works.

### Changed

- Auto-detect version from `.tag.*` files so package targets work without `version=X.Y.Z`

## [1.0.3] - 2026-02-12

### Fixed

- **cgroup freezing**: thrash-protect could freeze its own cgroup and deadlock;
  it now falls back to SIGSTOP for that one process.  A failed cgroup unfreeze
  no longer loses track of the frozen item, and frozen cgroups are recorded in
  `/tmp/thrash-protect-frozen-cgroup-list` so they are released after a crash.

## [1.0.2] - 2026-02-11

First attempt at the version auto-detection described under 1.0.4.

## [1.0.1] - 2026-02-10

v.1.0.1 is a "meta-release", no changes to the business logic, only Makefile, linting, etc.

### Fixed

- Fix ruff SIM102 lint error: combine nested `if` in `freeze_something()`
- Apply ruff format to pre-existing formatting issues.  (The pypi release workflow
  did not go through due to this).

### Changed

- Update Makefile references from `thrash-protect.py` to `thrash_protect.py`
- Fix `dist` tarball self-inclusion bug
- Pass version to rpm sub-make; make version substitution always run
- Replace `dpkg-buildpackage` with `dpkg-deb` for cross-distro .deb builds
- Remove `dch` dependency (not available on all platforms)
- Update RPM specs: `python` → `python3 >= 3.9`, remove deprecated `Group:` tag
- Update debian packaging: compat 12, Standards-Version 4.6.0, `python3 (>= 3.9)`
- Update `debian/copyright` with correct source URL and year range
- Add `debian/changelog` entry for v1.0.0
- Add `debian` to `.PHONY` in Makefile (directory name conflict)
- Add `gh release create` to `make release` target

## [1.0.0] - 2026-02-10

LOTS of changes done in v1.0.0.  This has been tested on my personal laptop, but nowhere else so far, so if you're dependent on thrash-protect you may want to wait for a while before upgrading.  Most of the changes was done by AI.

Claude Code tends to require quite much memory sometimes, and I tend to have multiple consoles open - so despite having fairly much memory on my laptop I've had incidents with thrashing and OOM'ing lately - and discovered that thrash-protect did make the situation worse rather than better due to changes in my software stack:
* I'm using a local "spiced up" bash version (tabashco), which was not on the list of shells, causing the job-control-workaround to fail.  But even when fixing that issue I still had problems ...
* tmux broke my job-control-workaround.  My earlier logic (stop bash and application at the same time to prevent the job control to kick in) failed because tmux would resume bash.
* I'm no longer using Xorg, but sway and wayland.  They were not on the whitelist, and was among the processes targeted by thrash-protect and "forgotten" in the middle of the dequeue.

The v1.0.0 release solves all those problems for me, as well as bringing many other benefits and improvements.

### Added

- **Cgroup freezing for .scope cgroups**: Use `cgroup.freeze` instead of SIGSTOP for processes
  in `.scope` cgroups (e.g., tmux, screen sessions). This provides atomic freezing that can't
  be bypassed by terminal multiplexers.
- An attempt on **PSI-based thrash detection**: Use Pressure Stall
  Information (`/proc/pressure/memory`) to amplify swap page counting
  for more accurate thrash detection. Available on Linux 4.20+.
  Configurable via `--use-psi`/`--no-psi` and `--psi-threshold`.
  However, the "10s average" is not much useful, so I've reverted to the old behaviour and only adjusting the thresholds according to the PSI stats.
- **CgroupPressureProcessSelector**: New process selector that uses per-cgroup memory pressure
  (`/sys/fs/cgroup/.../memory.pressure`) to identify which cgroup is causing memory stalls.
- **Multi-format config file support**: Configuration files in INI, JSON, YAML, and TOML formats.
  Auto-detected by file extension.
- **Full CLI options**: All configuration parameters now available as `--long-options`.
- **Dynamic default whitelist**: Shells are now read from `/etc/shells` instead of hardcoded list.
- **Modernized static whitelist**: Added Wayland compositors (sway, wayfire, hyprland),
  modern terminals (alacritty, kitty, foot), login, and supervisord.
- **Example config files**: `thrash-protect.conf.example` (INI) and `thrash-protect.yaml.example` (YAML).
- **Optional dependencies**: PyYAML for YAML config, tomli for TOML config on Python < 3.11.
- **GitHub Actions**: CI for linting/testing, automatic PyPI release on tags.
- **Pre-commit hooks**: ruff linting and formatting, lychee link checker.
- **Documentation**: `docs/CODE_REVIEW.md`, `docs/TODO.md`, `docs/cgroup-enhancement-ideas.md`.
- **Diagnostic logging**: `--diagnostic` flag enables detailed logging of process selection
  decisions, swap/PSI values, and scoring. Zero-cost when disabled (no string formatting).

### Changed

- **Configuration priority**: CLI > environment variables > config file > defaults.
- **Unified CONFIG_SCHEMA**: Single source of truth for configuration keys, types, and mappings.
- **Helper functions**: Added `normalize_pids()`, `apply_score_adjustments()`, `unpack_frozen_item()`
  to reduce code duplication.
- **Log functions refactored**: `log_frozen()` and `log_unfrozen()` now share common helpers.
- **Build system**: Migrated from setuptools-scm to Hatch with hatch-vcs.
- **Python requirements**: Python 3.9+ required (removed Python 2 compatibility code).
- **File renamed**: `thrash-protect.py` renamed to `thrash_protect.py` for setuptools compatibility.
- **Test framework**: Migrated from nose to pytest.
- **Code formatting**: Applied ruff linting and formatting throughout.
- **Millisecond precision**: Log timestamps now include milliseconds.

### Fixed

- **Skip kernel threads from process selection**: Kernel threads (kthreadd and its children)
  are now excluded from all process selectors. Freezing kthreadd (pid 2) would prevent the
  kernel from spawning new threads, causing a system freeze. Also added kthreadd to the
  static whitelist as defense-in-depth.
- **Job control detection for login shells**: Fixed detection of shells with `-` prefix
  (e.g., `-bash` for login shells).

### Removed

- **Python 2 compatibility**: Removed all Python 2 compatibility code.
- **setup.py**: Replaced by pyproject.toml.
- **ChangeLog**: Replaced by this CHANGELOG.md (Keep a Changelog format).

## [0.15.8] - 2025-12-16

See the ChangeLog file in this release for the complete history of changes
from v0.6 (2013) through v0.15.8.

[Unreleased]: https://github.com/tobixen/thrash-protect/compare/v1.1.2...HEAD
[1.1.2]: https://github.com/tobixen/thrash-protect/compare/v1.1.1...v1.1.2
[1.1.1]: https://github.com/tobixen/thrash-protect/compare/v1.1.0...v1.1.1
[1.1.0]: https://github.com/tobixen/thrash-protect/compare/v1.0.5...v1.1.0
[1.0.5]: https://github.com/tobixen/thrash-protect/compare/v1.0.4...v1.0.5
[1.0.4]: https://github.com/tobixen/thrash-protect/compare/v1.0.3...v1.0.4
[1.0.3]: https://github.com/tobixen/thrash-protect/compare/v1.0.2...v1.0.3
[1.0.2]: https://github.com/tobixen/thrash-protect/compare/v1.0.1...v1.0.2
[1.0.1]: https://github.com/tobixen/thrash-protect/compare/v1.0.0...v1.0.1
[1.0.0]: https://github.com/tobixen/thrash-protect/compare/v0.15.8...v1.0.0
[0.15.8]: https://github.com/tobixen/thrash-protect/releases/tag/v0.15.8

## TODO: I had to add a symlink from thrash-protect to thrash_protect to get this to work ...

import argparse
import importlib.util
import inspect
import json
import logging
import os
import pty
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from io import BytesIO, StringIO
from pathlib import Path
from subprocess import CalledProcessError
from unittest.mock import MagicMock, patch

import pytest

import thrash_protect

# Save reference to real function before autouse fixture patches it
_real_detect_swap_storage_type = thrash_protect.detect_swap_storage_type
_real_read_zram_swap = thrash_protect.read_zram_swap
_real_fork_bomb_scan = thrash_protect.ForkBombProcessSelector.scan


@pytest.fixture(autouse=True)
def reset_global_state(monkeypatch):
    """Reset global state before each test.

    Mocks detect_swap_storage_type to return None so SSD auto-detection
    doesn't change swap_page_threshold during tests (tests are calibrated
    for the default threshold=4).  The caller's own THRASH_PROTECT_*
    settings, which extras/README.md tells desktop users to export, are left out.
    """
    thrash_protect._tp.reset()
    ## main() blocks the stop signals for good
    signal_mask = signal.pthread_sigmask(signal.SIG_BLOCK, ())
    for name in [n for n in os.environ if n.startswith("THRASH_PROTECT_")]:
        monkeypatch.delenv(name)
    with patch("thrash_protect.detect_swap_storage_type", return_value=None):
        with patch("thrash_protect.read_zram_swap", return_value=None):
            # The fork bomb selector writes oom_score_adj; tests that mock
            # readStat but not /proc would otherwise hit real processes.
            with patch("thrash_protect.ForkBombProcessSelector.scan", return_value=None):
                # Tests use made-up pids, and the code refuses to touch its own
                # pid and parent; above the kernel's pid_max (4194304) neither
                # can collide, whatever pid pytest got in a build sandbox.
                with patch("thrash_protect.getpid", return_value=4194305):
                    with patch("thrash_protect.getppid", return_value=4194306):
                        yield
    # Clean up after test
    signal.pthread_sigmask(signal.SIG_SETMASK, signal_mask)
    thrash_protect._tp.reset()


class FileMockup:
    def __init__(self, files_override={}, write_failure=False):
        self.file_mocks = {}
        self.write_failure = write_failure
        self.files = {
            "/proc/10/stat": b"10 (cat) R 9 11054 16079 34823 11054 4202496 122 0 321 0 0 0 0 0 20 0 1 0 26355394 21721088 272 18446744073709551615 4194304 4239532 140734890833696 140734890833192 139859681691520 0 0 0 0 0 0 0 17 1 0 0 0 0 0 6340112 6341396 9216000 140734890837648 140734890837668 140734890837668 140734890840043 0\n",
            "/proc/9/stat": b"9 (bash) S 16077 16079 16079 34823 19840 4202496 5108 15681 0 1 22 3 64 17 20 0 1 0 20562390 31199232 1440 18446744073709551615 4194304 4959876 140736853723312 140736853721992 139725430523274 0 65536 3670020 1266777851 18446744071579314463 0 0 17 0 0 0 7 0 0 7060960 7076956 39927808 140736853724444 140736853724449 140736853724449 140736853725166 0\n",
            ## this stat file actually contains broken utf-8, ref https://github.com/tobixen/thrash-protect/issues/25#issuecomment-473707329
            "/proc/16077/stat": b"16077 (\xd0\x99\xd0\xa6\xd0\xa3\xd0\x9a\xd0\x95\xd0\x9d\xd0\x93\xd0) S 3451 16077 16077 0 -1 4202496 1915 87 0 0 49 21 0 0 20 0 1 0 20562367 89366528 2592 18446744073709551615 4194304 4674684 140733398864064 140733398863096 139952016082147 0 0 2097153 86022 18446744071580791049 0 0 17 0 0 0 0 0 0 6774128 6808520 20299776 140733398867312 140733398867318 140733398867318 140733398867945 0",
            "/tmp/thrash-protect-frozen-pid-list": b"1234 2345 3456",
        }
        self.files.update(files_override)

    def open(self, fn, mode="r"):
        if mode.startswith("r") and fn in self.files:
            if mode == "rb":
                return BytesIO(self.files[fn])
            else:
                return StringIO(self.files[fn].decode("utf-8", "ignore"))
        elif mode.startswith("r"):
            raise FileNotFoundError
        elif mode.startswith("w") or mode.startswith("a"):
            if self.write_failure:
                raise OSError
            else:
                if fn not in self.file_mocks:
                    self.file_mocks[fn] = MagicMock()
                return self.file_mocks[fn]
        else:
            raise NotImplementedError


class TestUnitTest:
    """
    pure unit tests.  Should not have any side effects.
    """

    @patch("thrash_protect.kill")
    @patch("thrash_protect.open")
    @patch("thrash_protect.unlink")
    def test_simple_freeze_unfreeze(self, unlink, open, kill):
        """This test should assert that os.kill is called appropriately when
        freezing and unfreezing pids.  We'll keep it there as for now.
        Pure unit test, no side effects or system calls should be done
        here.
        """
        ## Freezing something 6 times (to make sure we pass the default
        ## unfreeze_pop_ratio)
        for i in range(1, 7):
            thrash_protect.freeze_something(i * 10)

        assert kill.call_args_list == [((i * 10, signal.SIGSTOP),) for i in range(1, 7)]

        ## Unfreeze
        for i in range(0, 6):
            thrash_protect.unfreeze_something()

        ## we do no asserts of in which order the pids were reanimated.
        call_list = kill.call_args_list
        assert len(call_list) == 12
        for i in range(1, 7):
            assert ((i * 10, signal.SIGSTOP),) in call_list

    @patch("logging.critical")
    @patch("thrash_protect.kill")
    @patch("thrash_protect.unlink")
    def test_unfreeze_log_failure(self, unlink, kill, critical):
        """A logging failure during unfreeze should not cause the application
        to exit, but should log criticals. Note: log_frozen is important and
        will raise on failure, while log_unfrozen uses @ignore_failure.
        """
        with patch("thrash_protect.open", new=FileMockup().open):
            # Freeze works normally
            thrash_protect.freeze_something((10, 20, 30))

        # Now make open fail for unfreeze logging
        with patch("thrash_protect.open", new=FileMockup(write_failure=True).open):
            thrash_protect.unfreeze_something()

        # Should have logged critical for the failed unfreeze log
        assert critical.call_count >= 1

    @patch("logging.critical")
    @patch("thrash_protect.kill")
    @patch("thrash_protect.unlink")
    def test_tuple_freeze_unfreeze(self, unlink, kill, critical):
        with patch("thrash_protect.open", new=FileMockup().open) as open:
            self._test_tuple_freeze_unfreeze(kill)
            assert ("10 20 30\n",) == open("/tmp/thrash-protect-frozen-pid-list", "w").__enter__().write.call_args.args
            assert critical.call_count == 0

    def _test_tuple_freeze_unfreeze(self, kill):
        """In some cases the parent pid does not like the child to be
        suspended (processes implementing job control, like an
        interactive bash session).  To cater for this, we'll need to
        make sure the parent is suspended before the child, and that
        the child is resumed before the parent.  Such pairs (or even
        longer chains) should be handled as tuples.
        """
        thrash_protect.freeze_something((10, 20, 30))
        thrash_protect.unfreeze_something()

        assert kill.call_args_list == [
            ((10, signal.SIGSTOP),),
            ((20, signal.SIGSTOP),),
            ((30, signal.SIGSTOP),),
            ((30, signal.SIGCONT),),
            ((20, signal.SIGCONT),),
            ((10, signal.SIGCONT),),
        ]

    @patch("thrash_protect.open", new=FileMockup().open)
    @patch("thrash_protect.kill")
    def test_unfreeze_from_tmpfile(self, kill):
        thrash_protect.unfreeze_from_tmpfile()
        assert kill.call_args_list == [((1234, signal.SIGCONT),), ((2345, signal.SIGCONT),), ((3456, signal.SIGCONT),)]

    @patch("thrash_protect.open", new=FileMockup().open)
    def test_read_stat(self):
        stat_ret = thrash_protect.ProcessSelector().readStat("/proc/10/stat")
        assert stat_ret.cmd == "cat"
        assert stat_ret.state == "R"
        assert stat_ret.majflt == 321
        assert stat_ret.ppid == 9
        stat_ret2 = thrash_protect.ProcessSelector().readStat(10)
        assert stat_ret == stat_ret2

    @patch("thrash_protect.open", new=FileMockup().open)
    def test_check_parents(self):
        assert thrash_protect.ProcessSelector().checkParents(9) == (9,)
        assert thrash_protect.ProcessSelector().checkParents(9, 16077) == (9,)
        assert thrash_protect.ProcessSelector().checkParents(10) == (9, 10)
        assert thrash_protect.ProcessSelector().checkParents(10, 9) == (9, 10)

    def test_check_parents_login_shell(self):
        """Login shells have a '-' prefix (e.g., '-bash' instead of 'bash')."""
        login_shell_files = {
            "/proc/100/stat": b"100 (claude) S 99 100 99 34823 100 0 0 0 0 0 0 0 0 0 20 0 1 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0",
            "/proc/99/stat": b"99 (-bash) S 1 99 99 34823 100 0 0 0 0 0 0 0 0 0 20 0 1 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0",
        }
        with patch("thrash_protect.open", new=FileMockup(login_shell_files).open):
            # The parent shell is '-bash' (login shell), should still be detected
            result = thrash_protect.ProcessSelector().checkParents(100)
            assert result == (99, 100), f"Expected (99, 100), got {result}"

    @staticmethod
    def _chain(pid, procs, **config):
        """checkParents(pid), with procs as {pid: (cmd, ppid, pgrp, session, tty)}"""
        config.setdefault("cmd_jobctrllist", ["sudo"])
        files = {
            "/proc/%d/stat" % p: b"%d (%s) S %d %d %d %d -1 0 0 0 0 0 0 0 0 0 20 0 1 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0"
            % (p, cmd.encode(), ppid, pgrp, session, tty)
            for p, (cmd, ppid, pgrp, session, tty) in procs.items()
        }
        with patch.multiple(thrash_protect.config, **config):
            with patch("thrash_protect.open", new=FileMockup(files).open):
                return thrash_protect.ProcessSelector().checkParents(pid)

    def test_check_parents_job_control_by_any_name(self):
        """A job control shell is found by what it does, not by its name."""
        procs = {99: ("mysh", 1, 99, 99, 34823), 100: ("cat", 99, 100, 99, 34823)}
        assert self._chain(100, procs) == (99, 100)

    def test_check_parents_shell_running_a_script(self):
        """A shell that runs a script has its children in its own process
        group, and doesn't react when one of them stops."""
        procs = {
            98: ("bash", 1, 98, 98, 34823),
            99: ("bash", 98, 99, 98, 34823),
            100: ("cat", 99, 99, 98, 34823),
        }
        assert self._chain(100, procs) == (100,)
        assert self._chain(99, procs) == (98, 99)

    @pytest.mark.parametrize(
        "parent",
        [
            pytest.param(("daemon", 1, 99, 99, 0), id="no terminal"),
            pytest.param(("bash", 1, 99, 98, 34823), id="another session"),
        ],
    )
    def test_check_parents_without_job_control(self, parent):
        procs = {99: parent, 100: ("cat", 99, 100, 99, parent[4])}
        assert self._chain(100, procs) == (100,)

    def test_check_parents_listed_name(self):
        """sudo may run the command in another session, so it goes by name;
        the shell above it is found as usual."""
        procs = {
            98: ("bash", 1, 98, 98, 34823),
            99: ("sudo", 98, 99, 98, 34823),
            100: ("cat", 99, 100, 100, 34824),
        }
        assert self._chain(100, procs) == (98, 99, 100)
        assert self._chain(100, procs, cmd_jobctrllist=[]) == (100,)

    def test_check_parents_real_shell(self, tmp_path):
        """An interactive bash under another name, on a real terminal."""
        bash = shutil.which("bash")
        if not bash:
            pytest.skip("needs bash")
        (tmp_path / "mysh").symlink_to(bash)
        shell, fd = pty.fork()
        if not shell:
            os.execv(tmp_path / "mysh", ["mysh", "--norc", "--noprofile", "-i"])
        try:
            os.write(fd, b"sleep 60\n")
            selector = thrash_protect.ProcessSelector()
            children = Path("/proc/%d/task/%d/children" % (shell, shell))
            deadline = time.monotonic() + 10
            child = None
            while time.monotonic() < deadline:
                pids = [int(p) for p in children.read_text().split()]
                child = next((p for p in pids if getattr(selector.readStat(p), "cmd", "") == "sleep"), None)
                if child:
                    break
                time.sleep(0.05)
            assert child, "the shell did not start sleep"
            assert selector.readStat(shell).cmd == "mysh"
            assert selector.checkParents(child) == (shell, child)
        finally:
            os.kill(shell, signal.SIGKILL)
            os.close(fd)
            os.waitpid(shell, 0)

    @staticmethod
    def _bash_stat(pid, ppid):
        """Job control shells, nested on one terminal"""
        return b"%d (bash) S %d %d 1000 34823 -1 0 0 0 0 0 0 0 0 0 20 0 1 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0" % (
            pid,
            ppid,
            pid,
        )

    def test_check_parents_deep_chain(self):
        """Thousands of nested shells (`bash -i` or `set -m`, run away).
        Walking them must neither hit Python's recursion limit nor return
        the whole chain."""
        files = {"/proc/%d/stat" % pid: self._bash_stat(pid, pid - 1) for pid in range(1001, 6001)}
        files["/proc/1000/stat"] = self._bash_stat(1000, 1)
        with patch("thrash_protect.open", new=FileMockup(files).open):
            result = thrash_protect.ProcessSelector().checkParents(6000)
        assert result[-1] == 6000
        assert result == tuple(range(6001 - len(result), 6001))
        assert len(result) <= thrash_protect.MAX_JOBCTRL_CHAIN + 1

    def test_check_parents_ppid_cycle(self):
        """A ppid cycle (pid reuse between two reads) must terminate."""
        files = {"/proc/50/stat": self._bash_stat(50, 51), "/proc/51/stat": self._bash_stat(51, 50)}
        with patch("thrash_protect.open", new=FileMockup(files).open):
            result = thrash_protect.ProcessSelector().checkParents(50)
        assert result == (51, 50)

    def test_is_kernel_thread(self):
        """Test _is_kernel_thread() detects kthreadd and its children."""
        ps = thrash_protect.ProcessSelector()
        procstat = ps.procstat

        # pid 2 (kthreadd itself, ppid 0)
        assert ps._is_kernel_thread(2, procstat(cmd="kthreadd", state="S", majflt=0, ppid=0))
        # kernel worker thread (ppid 2)
        assert ps._is_kernel_thread(123, procstat(cmd="kworker/0:1", state="S", majflt=0, ppid=2))
        # normal userspace process
        assert not ps._is_kernel_thread(1000, procstat(cmd="cat", state="R", majflt=100, ppid=999))

    def test_never_freeze(self):
        """Kernel threads, init and systemd user managers are never candidates."""
        ps = thrash_protect.ProcessSelector()
        procstat = ps.procstat
        assert ps._never_freeze(123, procstat(cmd="kworker/0:1", state="S", majflt=0, ppid=2))
        assert ps._never_freeze(1, procstat(cmd="systemd", state="S", majflt=0, ppid=0))
        assert ps._never_freeze(919, procstat(cmd="systemd", state="S", majflt=500, ppid=1))
        assert not ps._never_freeze(1000, procstat(cmd="cat", state="R", majflt=100, ppid=999))

    @patch("thrash_protect.glob.glob", return_value=["/proc/919/stat", "/proc/1000/stat"])
    def test_pagefault_selector_skips_user_manager(self, _glob):
        files = {
            "/proc/919/stat": b"919 (systemd) S 1 919 919 0 -1 0 0 0 900 0 0 0 0 0 20 0 1 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0",
            "/proc/1000/stat": b"1000 (cat) S 1 1000 1000 0 -1 0 0 0 7 0 0 0 0 0 20 0 1 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0",
        }
        with patch("thrash_protect.open", new=FileMockup(files).open):
            assert thrash_protect.PageFaultingProcessSelector().scan() == (1000,)

    def test_is_frozen_sigstop(self):
        """Test _is_frozen detects SIGSTOP-frozen processes."""
        ps = thrash_protect.ProcessSelector()
        procstat = ps.procstat
        assert ps._is_frozen(100, procstat(cmd="cat", state="T", majflt=0, ppid=1))
        assert not ps._is_frozen(100, procstat(cmd="cat", state="R", majflt=0, ppid=1))

    def test_is_frozen_cgroup(self):
        """Test _is_frozen detects cgroup-frozen processes."""
        ps = thrash_protect.ProcessSelector()
        procstat = ps.procstat
        cgroup_path = "/sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/tmux.scope"

        # Not frozen when frozen_cgroup_paths is empty
        with patch("thrash_protect.get_cgroup_path", return_value=cgroup_path):
            assert not ps._is_frozen(100, procstat(cmd="cat", state="S", majflt=0, ppid=1))

        # Frozen when cgroup is in frozen_cgroup_paths
        thrash_protect._tp.frozen_cgroup_paths.add(cgroup_path)
        with patch("thrash_protect.get_cgroup_path", return_value=cgroup_path):
            assert ps._is_frozen(100, procstat(cmd="cat", state="S", majflt=0, ppid=1))

    def test_oom_scan_skips_kernel_threads(self):
        """Test that OOMScoreProcessSelector.scan() skips kernel threads."""
        kernel_files = {
            # kthreadd (pid 2, ppid 0) with high oom_score
            "/proc/2/stat": b"2 (kthreadd) S 0 0 0 0 -1 2129984 0 0 0 0 0 0 0 0 20 0 1 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0",
            "/proc/2/oom_score": b"900\n",
            # kworker (pid 50, ppid 2) with high oom_score
            "/proc/50/stat": b"50 (kworker/0:1) S 2 0 0 0 -1 69238880 0 0 0 0 0 0 0 0 20 0 1 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0",
            "/proc/50/oom_score": b"800\n",
            # normal process (pid 500, ppid 1) with low oom_score
            "/proc/500/stat": b"500 (cat) R 1 500 500 0 -1 4202496 50 0 100 0 0 0 0 0 20 0 1 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0",
            "/proc/500/oom_score": b"100\n",
        }
        with patch("thrash_protect.open", new=FileMockup(kernel_files).open):
            with patch("glob.glob", return_value=["/proc/2/oom_score", "/proc/50/oom_score", "/proc/500/oom_score"]):
                result = thrash_protect.OOMScoreProcessSelector().scan()
                # Should select pid 500 (normal process), not 2 or 50 (kernel threads)
                assert result is not None
                assert 500 in result
                assert 2 not in result
                assert 50 not in result

    @patch("thrash_protect.kill")
    @patch("thrash_protect.unlink")
    def test_cleanup(self, unlink, kill):
        # Use the unified frozen_items format: ('sigstop', pids) tuples
        thrash_protect._tp.frozen_items = [
            ("sigstop", (10,)),
            ("sigstop", (20, 30)),
            ("sigstop", (40,)),
        ]
        thrash_protect.cleanup()
        assert len(kill.call_args_list) == 4
        # 2 unlinks: FROZEN_PID_FILE and FROZEN_CGROUP_FILE
        assert len(unlink.call_args_list) == 2


class TestUncleanUnitTest:
    """
    Those unit tests will do some probing into the system, but should
    not require root and should not have any side effects.  Because
    mockups are tedious.
    """

    def _find_unused_pid(self):
        """Some tests requires a pid that is not in use.  Let's do an attempt
        on finding a pid that is unlikely to be in use.
        """
        pid = os.getpid()
        if pid < 1024:
            pid += 30000
        while True:
            pid -= 1
            ## Either we're running on a very weird very overloaded system,
            ## or something is wrong in this very algorithm
            assert pid > 1
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                self.unused_pid = pid
                return pid
            except PermissionError:
                pass

    def setup_method(self):
        self._find_unused_pid()

    def test_read_stat_self(self):
        read_stat = thrash_protect.ProcessSelector().readStat
        my_stats = read_stat(os.getpid())
        logging.info("my cmd is " + my_stats.cmd)
        parent_stats = read_stat(my_stats.ppid)
        logging.info("my parent cmd is " + parent_stats.cmd)
        ## No asserts done here.  Probably cmd is "pytest" and parent cmd
        ## is "bash", but we cannot assert that.
        ## read_stats can accept both a file name and an integer
        my_stats2 = read_stat("/proc/%i/stat" % os.getpid())
        assert my_stats2.cmd == my_stats.cmd
        assert my_stats2.ppid == my_stats.ppid

    def test_read_stat_non_existent(self):
        read_stat = thrash_protect.ProcessSelector().readStat
        should_be_none = read_stat(self.unused_pid)
        assert should_be_none is None

    def test_oom_score_process_selector_process_not_found(self):
        ## this could earlier crash if a process exited while the algorithm was running
        with patch("glob.glob", return_value=["/proc/%i/oom_score" % self.unused_pid]):
            thrash_protect.OOMScoreProcessSelector().scan()


@pytest.mark.skipif(os.geteuid() != 0, reason="Functional tests require root")
class TestRootFuncTest:
    """Making good unit tests that doesn't have side effects is sometimes
    not really trivial.  We'll allow the methods in this class to have
    side effects.  Also, those tests have to be run as root.  That's
    not recommended practice.  Don't run this as root in a production
    environment, and don't blame me if anything goes kaboom when
    running this as root.
    """

    @patch("thrash_protect.log_frozen")
    @patch("thrash_protect.log_unfrozen")
    def test_simple_freeze_unfreeze(self, log_unfrozen, log_frozen):
        """This test should assert that suspension and resuming works."""
        ## Freezing something 6 times (to make sure we pass the default
        ## unfreeze_pop_ratio)
        my_frozen_pids = []
        prev = thrash_protect.SystemState()
        time.sleep(1)
        current = thrash_protect.SystemState()
        for i in range(0, 6):
            thrash_protect._tp.process_selector.update(prev, current)
            my_frozen_pids.append(thrash_protect.freeze_something())

        frozen_calls = log_frozen.call_args_list
        assert len(frozen_calls) >= 6

        my_frozen_pids = [x for x in my_frozen_pids if x]
        assert my_frozen_pids

        for pids in my_frozen_pids:
            for pid in pids:
                assert thrash_protect.ProcessSelector().readStat(pid).state == "T"

        ## Unfreeze
        for i in range(0, 6):
            thrash_protect.unfreeze_something()

        assert log_frozen.call_args_list == frozen_calls
        assert len(log_unfrozen.call_args_list) == len(log_frozen.call_args_list)

        thrash_protect._tp.process_selector.update(current, thrash_protect.SystemState())

        ## once again, to make sure the "unfreeze_last_frozen" also gets excersised
        for i in range(0, 6):
            my_frozen_pids.append(thrash_protect.freeze_something())
        my_frozen_pids = [x for x in my_frozen_pids if x]
        assert my_frozen_pids
        ## Unfreeze
        for i in range(0, 6):
            thrash_protect.unfreeze_something()


class TestConfigurationSystem:
    """Tests for the new configuration system."""

    def test_parse_bool(self):
        """Test _parse_bool helper function."""
        # Boolean inputs
        assert thrash_protect._parse_bool(True) is True
        assert thrash_protect._parse_bool(False) is False

        # Integer inputs
        assert thrash_protect._parse_bool(1) is True
        assert thrash_protect._parse_bool(0) is False

        # String inputs (true values)
        assert thrash_protect._parse_bool("true") is True
        assert thrash_protect._parse_bool("True") is True
        assert thrash_protect._parse_bool("TRUE") is True
        assert thrash_protect._parse_bool("yes") is True
        assert thrash_protect._parse_bool("1") is True
        assert thrash_protect._parse_bool("on") is True

        # String inputs (false values)
        assert thrash_protect._parse_bool("false") is False
        assert thrash_protect._parse_bool("no") is False
        assert thrash_protect._parse_bool("0") is False
        assert thrash_protect._parse_bool("off") is False
        assert thrash_protect._parse_bool("anything_else") is False

    def test_parse_list(self):
        """Test _parse_list helper function."""
        # List input (pass through)
        assert thrash_protect._parse_list(["a", "b", "c"]) == ["a", "b", "c"]

        # String input (space-separated)
        assert thrash_protect._parse_list("sshd bash tmux") == ["sshd", "bash", "tmux"]

        # Empty/None values
        assert thrash_protect._parse_list("") == []
        assert thrash_protect._parse_list("   ") == []
        assert thrash_protect._parse_list(None) == []

    def test_get_shells_from_etc(self):
        """Test get_shells_from_etc() with mock /etc/shells."""
        mock_shells = """# /etc/shells
/bin/bash
/bin/sh
/bin/zsh
/usr/bin/fish
"""
        with patch("builtins.open", return_value=StringIO(mock_shells)):
            shells = thrash_protect.get_shells_from_etc()
            assert "bash" in shells
            assert "sh" in shells
            assert "zsh" in shells
            assert "fish" in shells

    def test_get_shells_from_etc_fallback(self):
        """Test fallback when /etc/shells is missing."""
        with patch("builtins.open", side_effect=FileNotFoundError):
            shells = thrash_protect.get_shells_from_etc()
            assert shells == ["bash", "sh", "zsh", "fish"]

    def test_get_default_whitelist(self):
        """Test get_default_whitelist() includes static whitelist and shells."""
        with patch("thrash_protect.get_shells_from_etc", return_value=["bash", "zsh"]):
            whitelist = thrash_protect.get_default_whitelist()
            # Should include static whitelist entries
            assert "sshd" in whitelist
            assert "tmux" in whitelist
            assert "sway" in whitelist
            # Should include shells
            assert "bash" in whitelist
            assert "zsh" in whitelist

    def test_static_whitelist_includes_login_and_supervisord(self):
        """Test that login and supervisord are in STATIC_WHITELIST."""
        assert "login" in thrash_protect.STATIC_WHITELIST
        assert "supervisord" in thrash_protect.STATIC_WHITELIST

    @pytest.mark.parametrize(
        "name",
        [
            "sshd-session",
            "sshd-auth",
            "tmux: server",
            "tmux: client",
            "Hyprland",
            "Xwayland",
            "systemd-logind",
            "polkitd",
        ],
    )
    def test_static_whitelist_has_names_seen_on_modern_systems(self, name):
        """The match is exact, so "sshd" and "tmux" cover none of these."""
        assert name in thrash_protect.STATIC_WHITELIST

    def test_static_whitelist_names_fit_the_kernel_limit(self):
        """The kernel cuts process names at 15 characters; a longer entry never matches."""
        assert [n for n in thrash_protect.STATIC_WHITELIST if len(n) > 15] == []

    def test_get_default_jobctrllist(self):
        """Shells are recognised by their job control, sudo by its name."""
        assert thrash_protect.get_default_jobctrllist() == ["sudo"]

    def test_get_defaults(self):
        """Test get_defaults() returns expected structure."""
        with patch("thrash_protect.get_default_whitelist", return_value=["sshd", "bash"]):
            with patch("thrash_protect.get_default_jobctrllist", return_value=["bash", "sudo"]):
                defaults = thrash_protect.get_defaults()

                assert defaults["interval"] == 0.5
                assert defaults["swap_page_threshold"] == 4
                assert defaults["cmd_whitelist"] == ["sshd", "bash"]
                assert defaults["cmd_jobctrllist"] == ["bash", "sudo"]
                assert defaults["blacklist_score_multiplier"] == 16
                assert defaults["whitelist_score_divider"] == 64
                assert defaults["debug_logging"] is False
                assert defaults["log_user_data_on_unfreeze"] is True

    def test_load_from_env(self):
        """Test loading configuration from environment variables."""
        test_env = {
            "THRASH_PROTECT_INTERVAL": "1.5",
            "THRASH_PROTECT_DEBUG_LOGGING": "true",
            "THRASH_PROTECT_SWAP_PAGE_THRESHOLD": "8",
            "THRASH_PROTECT_CMD_WHITELIST": "sshd bash tmux",
        }
        with patch.dict(os.environ, test_env, clear=False):
            env_config = thrash_protect.load_from_env()

            assert env_config["interval"] == 1.5
            assert env_config["debug_logging"] is True
            assert env_config["swap_page_threshold"] == 8
            assert env_config["cmd_whitelist"] == ["sshd", "bash", "tmux"]

    def test_load_ini_config(self):
        """Test loading INI config file."""
        ini_content = """[thrash-protect]
interval = 2.0
swap_page_threshold = 10
debug_logging = true
cmd_whitelist = sshd bash
"""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".conf", delete=False) as f:
            f.write(ini_content)
            f.flush()
            try:
                config = thrash_protect.load_from_file(f.name)
                assert config["interval"] == "2.0"  # INI returns strings
                assert config["swap_page_threshold"] == "10"
                assert config["debug_logging"] == "true"
            finally:
                os.unlink(f.name)

    def test_load_json_config(self):
        """Test loading JSON config file."""
        json_config = {
            "thrash-protect": {
                "interval": 2.0,
                "swap_page_threshold": 10,
                "debug_logging": True,
                "cmd_whitelist": ["sshd", "bash"],
            }
        }
        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
            json.dump(json_config, f)
            f.flush()
            try:
                config = thrash_protect.load_from_file(f.name)
                assert config["interval"] == 2.0
                assert config["swap_page_threshold"] == 10
                assert config["debug_logging"] is True
                assert config["cmd_whitelist"] == ["sshd", "bash"]
            finally:
                os.unlink(f.name)

    def test_normalize_file_config(self):
        """Test normalize_file_config() handles key normalization."""
        file_config = {
            "swap-page-threshold": "10",
            "debug-logging": "true",
            "cmd-whitelist": "sshd bash",
        }
        normalized = thrash_protect.normalize_file_config(file_config)
        assert normalized["swap_page_threshold"] == 10
        assert normalized["debug_logging"] is True
        assert normalized["cmd_whitelist"] == ["sshd", "bash"]

    def test_load_config_priority(self):
        """Test configuration priority: CLI > env > file > defaults."""
        # Set up environment
        test_env = {"THRASH_PROTECT_INTERVAL": "1.0"}

        # Create a temporary JSON config file
        json_config = {"thrash-protect": {"interval": 2.0}}
        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False) as f:
            json.dump(json_config, f)
            f.flush()
            config_file = f.name

        try:
            # Test: file should override default (no env set)
            with patch("thrash_protect.get_default_whitelist", return_value=["sshd"]):
                with patch("thrash_protect.get_default_jobctrllist", return_value=["bash"]):
                    args = argparse.Namespace(config=config_file, interval=None)
                    final, explicitly_set = thrash_protect.load_config(args)
                    assert final["interval"] == 2.0  # from file
                    assert "interval" in explicitly_set

            # Test: env should override file
            with patch.dict(os.environ, test_env, clear=False):
                with patch("thrash_protect.get_default_whitelist", return_value=["sshd"]):
                    with patch("thrash_protect.get_default_jobctrllist", return_value=["bash"]):
                        args = argparse.Namespace(config=config_file, interval=None)
                        final, _ = thrash_protect.load_config(args)
                        assert final["interval"] == 1.0  # from env (overrides file)

            # Test: CLI should override env
            with patch.dict(os.environ, test_env, clear=False):
                with patch("thrash_protect.get_default_whitelist", return_value=["sshd"]):
                    with patch("thrash_protect.get_default_jobctrllist", return_value=["bash"]):
                        args = argparse.Namespace(config=config_file, interval=3.0)
                        final, _ = thrash_protect.load_config(args)
                        assert final["interval"] == 3.0  # from CLI
        finally:
            os.unlink(config_file)

    def test_init_config(self):
        """Test init_config() populates config namespace."""
        with patch("thrash_protect.get_default_whitelist", return_value=["sshd"]):
            with patch("thrash_protect.get_default_jobctrllist", return_value=["bash"]):
                args = argparse.Namespace(config=None, interval=1.5, debug_logging=True)
                # Add all other expected args as None
                for attr in [
                    "debug_checkstate",
                    "swap_page_threshold",
                    "pgmajfault_scan_threshold",
                    "cmd_whitelist",
                    "cmd_blacklist",
                    "cmd_jobctrllist",
                    "blacklist_score_multiplier",
                    "whitelist_score_divider",
                    "unfreeze_pop_ratio",
                    "test_mode",
                    "log_user_data_on_freeze",
                    "log_user_data_on_unfreeze",
                    "date_human_readable",
                    "diagnostic_logging",
                ]:
                    setattr(args, attr, None)

                thrash_protect.init_config(args)

                assert thrash_protect.config.interval == 1.5
                assert thrash_protect.config.debug_logging is True
                assert thrash_protect.config.max_acceptable_time_delta == 1.5 / 8.0

    def test_argument_parser(self):
        """Test create_argument_parser() creates valid parser."""
        parser = thrash_protect.create_argument_parser()

        # Test parsing valid arguments
        args = parser.parse_args(["--interval", "2.0", "--debug"])
        assert args.interval == 2.0
        assert args.debug_logging is True

        # Test list arguments
        args = parser.parse_args(["--cmd-whitelist", "sshd", "bash", "tmux"])
        assert args.cmd_whitelist == ["sshd", "bash", "tmux"]

        # Test config file argument
        args = parser.parse_args(["--config", "/etc/custom.yaml"])
        assert args.config == "/etc/custom.yaml"

    def test_load_from_file_missing(self):
        """Test load_from_file() returns empty dict for missing files."""
        config = thrash_protect.load_from_file("/nonexistent/path/config.yaml")
        assert config == {}

    @pytest.mark.skipif(not thrash_protect.HAS_YAML, reason="PyYAML not installed")
    def test_load_yaml_config(self):
        """Test loading YAML config file."""
        yaml_content = """thrash-protect:
  interval: 2.0
  swap_page_threshold: 10
  debug_logging: true
  cmd_whitelist:
    - sshd
    - bash
"""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
            f.write(yaml_content)
            f.flush()
            try:
                config = thrash_protect.load_from_file(f.name)
                assert config["interval"] == 2.0
                assert config["swap_page_threshold"] == 10
                assert config["debug_logging"] is True
                assert config["cmd_whitelist"] == ["sshd", "bash"]
            finally:
                os.unlink(f.name)

    @pytest.mark.skipif(not thrash_protect.HAS_TOML, reason="TOML support not available")
    def test_load_toml_config(self):
        """Test loading TOML config file."""
        toml_content = """[thrash-protect]
interval = 2.0
swap_page_threshold = 10
debug_logging = true
cmd_whitelist = ["sshd", "bash"]
"""
        with tempfile.NamedTemporaryFile(mode="w", suffix=".toml", delete=False) as f:
            f.write(toml_content)
            f.flush()
            try:
                config = thrash_protect.load_from_file(f.name)
                assert config["interval"] == 2.0
                assert config["swap_page_threshold"] == 10
                assert config["debug_logging"] is True
                assert config["cmd_whitelist"] == ["sshd", "bash"]
            finally:
                os.unlink(f.name)


class TestDiagnosticLogging:
    """Tests for diagnostic logging functionality."""

    def test_diagnostic_disabled_by_default(self):
        """Test that diagnostic_log is None (no-op) by default for release versions."""
        with patch.object(thrash_protect, "__version__", "1.2.0"):
            with patch("thrash_protect.load_from_file", return_value={}):
                thrash_protect.init_config(argparse.Namespace(config=None))
                assert thrash_protect.diagnostic_log is None

    def test_diagnostic_enabled(self):
        """Test that diagnostic_log is set to _diagnostic_log when enabled."""
        args = argparse.Namespace(config=None, diagnostic_logging=True)
        thrash_protect.init_config(args)
        assert thrash_protect.diagnostic_log is thrash_protect._diagnostic_log
        # Reset
        thrash_protect.init_config(argparse.Namespace(config=None))

    def test_diagnostic_logs_via_logging_info(self):
        """Test that diagnostic_log outputs via logging.info."""
        args = argparse.Namespace(config=None, diagnostic_logging=True)
        thrash_protect.init_config(args)
        try:
            with patch("logging.info") as mock_info:
                thrash_protect.diagnostic_log("test message")
                mock_info.assert_called_once_with("DIAGNOSTIC: %s" % "test message")
        finally:
            thrash_protect.init_config(argparse.Namespace(config=None))

    def test_diagnostic_argument_parser(self):
        """Test that --diagnostic flag is parsed correctly."""
        parser = thrash_protect.create_argument_parser()
        args = parser.parse_args(["--diagnostic"])
        assert args.diagnostic_logging is True

        args = parser.parse_args([])
        assert args.diagnostic_logging is None

    def test_diagnostic_auto_enabled_for_dev_version(self):
        """Test that diagnostic logging is auto-enabled for dev versions."""
        with patch.object(thrash_protect, "__version__", "1.1.0.dev5+gabcdef"):
            with patch("thrash_protect.load_from_file", return_value={}):
                thrash_protect.init_config(argparse.Namespace(config=None))
                assert thrash_protect.diagnostic_log is thrash_protect._diagnostic_log
        # Reset
        with patch.object(thrash_protect, "__version__", "1.2.0"):
            thrash_protect.init_config(argparse.Namespace(config=None))

    def test_diagnostic_not_auto_enabled_for_release_version(self):
        """Test that diagnostic logging is not auto-enabled for release versions."""
        with patch.object(thrash_protect, "__version__", "1.2.0"):
            with patch("thrash_protect.load_from_file", return_value={}):
                thrash_protect.init_config(argparse.Namespace(config=None))
                assert thrash_protect.diagnostic_log is None

    def test_diagnostic_explicit_disable_overrides_dev_version(self):
        """Test that explicitly disabling diagnostic overrides dev auto-enable."""
        with patch.object(thrash_protect, "__version__", "1.1.0.dev5"):
            args = argparse.Namespace(config=None, diagnostic_logging=False)
            thrash_protect.init_config(args)
            assert thrash_protect.diagnostic_log is None


class TestPSI:
    """Tests for PSI (Pressure Stall Information) functionality."""

    def test_is_psi_available(self):
        """Test PSI availability check."""
        # Reset the cache
        thrash_protect._psi_available = None
        result = thrash_protect.is_psi_available()
        # Should return True on modern Linux systems (4.20+)
        assert isinstance(result, bool)

    def test_get_memory_pressure(self):
        """Test reading memory pressure."""
        if not thrash_protect.is_psi_available():
            pytest.skip("PSI not available on this system")
        pressure = thrash_protect.get_memory_pressure()
        assert pressure is not None
        assert "some" in pressure
        assert "full" in pressure
        assert "avg10" in pressure["full"]
        assert "avg60" in pressure["full"]
        assert "avg300" in pressure["full"]
        assert "total" in pressure["full"]

    @patch("thrash_protect.is_psi_available")
    def test_get_memory_pressure_unavailable(self, mock_available):
        """Test get_memory_pressure when PSI not available."""
        mock_available.return_value = False
        result = thrash_protect.get_memory_pressure()
        assert result is None

    def test_hybrid_psi_amplifies_swap(self):
        """Test that PSI weight amplifies moderate swap to trigger detection."""
        thrash_protect.init_config(argparse.Namespace(config=None))

        prev = thrash_protect.SystemState.__new__(thrash_protect.SystemState)
        prev.cooldown_counter = 0
        prev.swapcount = (0, 0, 0, 0)
        prev.timer_alert = False

        current = thrash_protect.SystemState.__new__(thrash_protect.SystemState)
        # Moderate disk swap: delta_in=3, delta_out=3, no zswap activity.
        # pswp_weight=8 (unknown storage in tests), effective_threshold=32
        # combined = 3*8 + 0 + 0.1 = 24.1
        # swap_product = (24.1/32)^2 ≈ 0.567 (below 1.0)
        current.swapcount = (3, 3, 0, 0)
        # High PSI: avg10=15%, psi_weight = 1 + 15/5 = 4.0
        # final = 0.567 * 4.0 = 2.27 > 1.0 → triggers
        current.psi = {"some": {"avg10": 15.0}}

        result = current.check_thrashing(prev)
        assert result is True
        assert current.cooldown_counter == 1

    def test_hybrid_psi_without_swap_does_not_trigger(self):
        """Test that high PSI + zero swap does NOT trigger."""
        thrash_protect.init_config(argparse.Namespace(config=None))

        prev = thrash_protect.SystemState.__new__(thrash_protect.SystemState)
        prev.cooldown_counter = 0
        prev.swapcount = (100, 100, 0, 0)
        prev.timer_alert = False
        prev.timestamp = time.time() - 1.0

        current = thrash_protect.SystemState.__new__(thrash_protect.SystemState)
        # Zero swap delta (disk and zswap both idle)
        current.swapcount = (100, 100, 0, 0)
        # Very high PSI
        current.psi = {"some": {"avg10": 50.0}}
        current.timestamp = time.time()
        # combined = 0 + 0 + 0.1 = 0.1; swap_product = (0.1/32)^2 ≈ 9.8e-6
        # psi_weight = 1 + 50/5 = 11.0; final ≈ 1.07e-4 < 1.0 → does NOT trigger

        result = current.check_thrashing(prev)
        assert result is False

    def test_hybrid_requires_swap_evidence(self):
        """Test that PSI alone without swap evidence does not trigger."""
        thrash_protect.init_config(argparse.Namespace(config=None))

        prev = thrash_protect.SystemState.__new__(thrash_protect.SystemState)
        prev.cooldown_counter = 0
        prev.swapcount = (50, 50, 0, 0)
        prev.timer_alert = False
        prev.timestamp = time.time() - 1.0

        current = thrash_protect.SystemState.__new__(thrash_protect.SystemState)
        # Tiny disk swap delta (1 page each direction), no zswap activity
        current.swapcount = (51, 51, 0, 0)
        current.psi = {"some": {"avg10": 10.0}}
        current.timestamp = time.time()
        # combined = 1*8 + 0 + 0.1 = 8.1; swap_product = (8.1/32)^2 ≈ 0.064
        # psi_weight = 1 + 10/5 = 3.0; final ≈ 0.192 < 1.0 → does NOT trigger

        result = current.check_thrashing(prev)
        assert result is False

    def test_check_thrashing_no_psi(self):
        """Test that --no-psi uses pure swap counting."""
        args = argparse.Namespace(config=None, use_psi=False)
        thrash_protect.init_config(args)

        prev = thrash_protect.SystemState.__new__(thrash_protect.SystemState)
        prev.cooldown_counter = 0
        prev.swapcount = (0, 0, 0, 0)
        prev.timer_alert = False

        current = thrash_protect.SystemState.__new__(thrash_protect.SystemState)
        current.psi = {"some": {"avg10": 50.0}}  # High PSI (should be ignored)
        current.swapcount = (100, 100, 0, 0)  # High disk swap activity
        current.cooldown_counter = 0

        # With PSI disabled, should use pure swap counting
        result = current.check_thrashing(prev)
        assert result is True  # Swap activity alone should trigger

    def test_hybrid_swap_only_still_works(self):
        """Test that swap-only triggers work when PSI is not available."""
        thrash_protect.init_config(argparse.Namespace(config=None))

        prev = thrash_protect.SystemState.__new__(thrash_protect.SystemState)
        prev.cooldown_counter = 0
        prev.swapcount = (0, 0, 0, 0)
        prev.timer_alert = False

        current = thrash_protect.SystemState.__new__(thrash_protect.SystemState)
        # No PSI data at all
        current.psi = None
        # Large disk swap: delta=100 each direction
        # combined = 100*8 + 0 + 0.1 = 800.1; swap_product = (800.1/32)^2 ≈ 625 > 1.0
        current.swapcount = (100, 100, 0, 0)

        result = current.check_thrashing(prev)
        assert result is True
        assert current.cooldown_counter == 1

    def test_hybrid_cooldown_uses_swap_not_psi(self):
        """Test that cooldown decrements when swap stops, even if PSI is still elevated."""
        thrash_protect.init_config(argparse.Namespace(config=None))

        prev = thrash_protect.SystemState.__new__(thrash_protect.SystemState)
        prev.cooldown_counter = 3
        prev.swapcount = (100, 100, 0, 0)
        prev.timer_alert = False

        current = thrash_protect.SystemState.__new__(thrash_protect.SystemState)
        # All swap stopped (disk and zswap counters unchanged)
        current.swapcount = (100, 100, 0, 0)
        # PSI still elevated (stale avg10)
        current.psi = {"some": {"avg10": 20.0}}
        # Enough time has elapsed
        current.timestamp = time.time()
        prev.timestamp = current.timestamp - 1.0

        # Mock get_sleep_interval to return a small value so the time check passes
        with patch.object(current, "get_sleep_interval", return_value=0.5):
            result = current.check_thrashing(prev)
        assert result is False
        # Cooldown should have decremented despite PSI being elevated
        assert current.cooldown_counter == 2

    def test_psi_uses_some_not_full(self):
        """Test that PSI uses 'some' metric, not 'full'.

        'full' requires ALL CPUs to be stalled simultaneously, which can be
        near-zero even during heavy thrashing on multi-core systems.
        'some' triggers when at least one task is stalled.
        """
        thrash_protect.init_config(argparse.Namespace(config=None))

        prev = thrash_protect.SystemState.__new__(thrash_protect.SystemState)
        prev.cooldown_counter = 0
        prev.swapcount = (0, 0, 0, 0)
        prev.timer_alert = False

        # With 'some' PSI data + moderate disk swap → should trigger
        current = thrash_protect.SystemState.__new__(thrash_protect.SystemState)
        current.swapcount = (3, 3, 0, 0)
        current.psi = {"some": {"avg10": 15.0}}
        result = current.check_thrashing(prev)
        assert result is True

        # With only 'full' PSI data (no 'some') + moderate disk swap → should NOT amplify
        current2 = thrash_protect.SystemState.__new__(thrash_protect.SystemState)
        current2.swapcount = (3, 3, 0, 0)
        current2.psi = {"full": {"avg10": 15.0}}
        current2.cooldown_counter = 0
        current2.timestamp = time.time()
        prev2 = thrash_protect.SystemState.__new__(thrash_protect.SystemState)
        prev2.cooldown_counter = 0
        prev2.swapcount = (0, 0, 0, 0)
        prev2.timer_alert = False
        prev2.timestamp = current2.timestamp - 1.0
        result2 = current2.check_thrashing(prev2)
        # combined = 3*8 + 0 + 0.1 = 24.1; swap_product = (24.1/32)^2 ≈ 0.567 < 1.0
        # psi_weight = 1.0 (no 'some'); final = 0.567 → False
        assert result2 is False

    def test_zswap_only_triggers_thrash_detection(self):
        """Test that heavy zswap activity (no disk swap) can trigger thrash detection."""
        thrash_protect.init_config(argparse.Namespace(config=None))

        prev = thrash_protect.SystemState.__new__(thrash_protect.SystemState)
        prev.cooldown_counter = 0
        prev.swapcount = (0, 0, 0, 0)
        prev.timer_alert = False

        current = thrash_protect.SystemState.__new__(thrash_protect.SystemState)
        current.psi = None
        # Pure zswap activity: 600 pages each direction, no disk swap.
        # pswp_weight=8, effective_threshold=32
        # combined = 0*8 + 600 + 0.1 = 600.1; swap_product = (600.1/32)^2 ≈ 351 > 1.0
        current.swapcount = (0, 0, 600, 600)

        result = current.check_thrashing(prev)
        assert result is True
        assert current.cooldown_counter == 1

    def test_zswap_below_threshold_does_not_trigger(self):
        """Test that light zswap activity does not trigger (below effective threshold)."""
        thrash_protect.init_config(argparse.Namespace(config=None))

        prev = thrash_protect.SystemState.__new__(thrash_protect.SystemState)
        prev.cooldown_counter = 0
        prev.swapcount = (0, 0, 0, 0)
        prev.timer_alert = False
        prev.timestamp = time.time() - 1.0

        current = thrash_protect.SystemState.__new__(thrash_protect.SystemState)
        current.psi = None
        current.timestamp = time.time()
        # Light zswap activity: 10 pages each direction, no disk swap.
        # pswp_weight=8, effective_threshold=32
        # combined = 0*8 + 10 + 0.1 = 10.1; swap_product = (10.1/32)^2 ≈ 0.099 < 1.0
        current.swapcount = (0, 0, 10, 10)

        result = current.check_thrashing(prev)
        assert result is False

    def test_disk_swap_weighted_higher_than_zswap(self):
        """Test that a small number of disk swap pages triggers faster than equivalent zswap pages."""
        thrash_protect.init_config(argparse.Namespace(config=None))

        prev = thrash_protect.SystemState.__new__(thrash_protect.SystemState)
        prev.cooldown_counter = 0
        prev.swapcount = (0, 0, 0, 0)
        prev.timer_alert = False

        # 5 disk pages each direction triggers (pswp_weight=8, effective_threshold=32)
        # combined = 5*8 + 0 + 0.1 = 40.1; swap_product = (40.1/32)^2 ≈ 1.57 > 1.0
        current_disk = thrash_protect.SystemState.__new__(thrash_protect.SystemState)
        current_disk.psi = None
        current_disk.swapcount = (5, 5, 0, 0)
        result_disk = current_disk.check_thrashing(prev)
        assert result_disk is True

        # But 5 zswap pages alone does not (weight=1, not amplified)
        # combined = 0 + 5 + 0.1 = 5.1; swap_product = (5.1/32)^2 ≈ 0.025 < 1.0
        prev2 = thrash_protect.SystemState.__new__(thrash_protect.SystemState)
        prev2.cooldown_counter = 0
        prev2.swapcount = (0, 0, 0, 0)
        prev2.timer_alert = False
        prev2.timestamp = time.time() - 1.0
        current_zswap = thrash_protect.SystemState.__new__(thrash_protect.SystemState)
        current_zswap.psi = None
        current_zswap.timestamp = time.time()
        current_zswap.swapcount = (0, 0, 5, 5)
        result_zswap = current_zswap.check_thrashing(prev2)
        assert result_zswap is False


class TestIOStarvationFalsePositive:
    """Regression tests for docs/incident-2026-08-09-io-starvation.md.

    A whole-disk scan saturated the disk and evicted the page cache.  Memory
    PSI rose to 55% on page-cache refault -- not on swap shortage; pswpin was
    flat at zero -- and amplified a one-to-two page swap trickle past the
    trigger.  6-11 innocent services stayed frozen for over two hours while
    the scan responsible was never caught.
    """

    @staticmethod
    def _pair(
        swap_in,
        swap_out,
        psi_some=None,
        refault_anon=0,
        refault_file=0,
        io_full=None,
        interval=0.5,
    ):
        """Build a (prev, current) SystemState pair with explicit deltas."""
        now = time.time()

        prev = thrash_protect.SystemState.__new__(thrash_protect.SystemState)
        prev.cooldown_counter = 0
        prev.swapcount = (0, 0, 0, 0)
        prev.timer_alert = False
        prev.timestamp = now - interval
        prev.refaults = (0, 0)

        current = thrash_protect.SystemState.__new__(thrash_protect.SystemState)
        current.swapcount = (swap_in, swap_out, 0, 0)
        current.psi = {"some": {"avg10": psi_some}} if psi_some is not None else None
        current.timestamp = now
        current.refaults = (refault_anon, refault_file)
        current.io_psi = {"full": {"avg10": io_full}} if io_full is not None else None
        return prev, current

    ## --- fix 2: PSI may not amplify a swap trickle -------------------------

    def test_psi_not_amplified_below_swap_floor(self):
        """The incident sample: 1 page in, 2 out, memory PSI 55% -> no trigger.

        Without the floor this yields swap_product 0.127 * psi_weight 12.1
        = 1.54 > 1.0, which is exactly what froze postgres and spamd.
        """
        thrash_protect.init_config(argparse.Namespace(config=None))
        prev, current = self._pair(swap_in=1, swap_out=2, psi_some=55.53)

        assert current.check_thrashing(prev) is False

    def test_psi_still_amplifies_above_swap_floor(self):
        """The amplifier must survive: 3 pages each way + PSI still triggers."""
        thrash_protect.init_config(argparse.Namespace(config=None))
        # swap_product = (3/4)^2 = 0.5625; psi_weight = 1 + 15/5 = 4.0 -> 2.25
        prev, current = self._pair(swap_in=3, swap_out=3, psi_some=15.0)

        assert current.check_thrashing(prev) is True

    ## --- fix 1: memory PSI is only trusted insofar as it is anon-driven ----

    def test_psi_damped_when_refaults_are_file_dominated(self):
        """File-dominated refaults mean the memory PSI is page-cache churn.

        Swap deltas here clear the floor, so only the anon-fraction gate can
        stop this one.
        """
        thrash_protect.init_config(argparse.Namespace(config=None))
        prev, current = self._pair(swap_in=2, swap_out=2, psi_some=55.53, refault_anon=5, refault_file=5000)

        assert current.check_thrashing(prev) is False

    def test_psi_amplified_when_refaults_are_anon_dominated(self):
        """Genuine thrashing refaults anonymous pages -> full amplification."""
        thrash_protect.init_config(argparse.Namespace(config=None))
        prev, current = self._pair(swap_in=2, swap_out=2, psi_some=55.53, refault_anon=5000, refault_file=5)

        assert current.check_thrashing(prev) is True

    def test_absent_refault_counters_preserve_old_behaviour(self):
        """Pre-5.9 kernels have no workingset_refault_anon; do not damp there."""
        thrash_protect.init_config(argparse.Namespace(config=None))
        prev, current = self._pair(swap_in=2, swap_out=2, psi_some=55.53, refault_anon=0, refault_file=0)

        assert current.check_thrashing(prev) is True

    ## --- fix 3: IO starvation is not thrashing ----------------------------

    def test_io_pressure_vetoes_trigger_when_swap_is_idle(self):
        """Saturated disk + negligible swap = an IO problem, not thrashing."""
        thrash_protect.init_config(argparse.Namespace(config=None, psi_swap_floor=0))
        prev, current = self._pair(swap_in=1, swap_out=2, psi_some=55.53, io_full=84.82)

        assert current.check_thrashing(prev) is False

    def test_without_io_pressure_the_same_sample_still_triggers(self):
        """Control for the test above: the veto is what changed the outcome."""
        thrash_protect.init_config(argparse.Namespace(config=None, psi_swap_floor=0))
        prev, current = self._pair(swap_in=1, swap_out=2, psi_some=55.53, io_full=None)

        assert current.check_thrashing(prev) is True

    def test_io_pressure_does_not_veto_real_thrashing(self):
        """Real thrashing also saturates the disk -- it must still trigger."""
        thrash_protect.init_config(argparse.Namespace(config=None))
        prev, current = self._pair(
            swap_in=100,
            swap_out=100,
            psi_some=90.0,
            io_full=99.0,
            refault_anon=5000,
            refault_file=5,
        )

        assert current.check_thrashing(prev) is True

    ## --- fix 3, continued: the veto must not freeze the bookkeeping --------

    def test_io_pressure_veto_still_counts_down_the_cooldown(self):
        """A vetoed sample is a quiet sample: it must let frozen pids go.

        run() only unfreezes in the `not current.cooldown_counter` branch, so
        a veto that returns before the counter is decremented would keep
        whatever was suspended when the scan started suspended for the whole
        scan -- the exact outcome this class exists to prevent.
        """
        thrash_protect.init_config(argparse.Namespace(config=None))
        prev, current = self._pair(swap_in=0, swap_out=0, psi_some=55.53, io_full=84.82, interval=5.0)
        prev.cooldown_counter = 3

        assert current.check_thrashing(prev) is False
        assert current.cooldown_counter == 2

    def test_io_pressure_veto_can_be_switched_off(self):
        """--no-io-pressure-veto restores the unvetoed outcome."""
        thrash_protect.init_config(argparse.Namespace(config=None, psi_swap_floor=0, io_pressure_veto=False))
        prev, current = self._pair(swap_in=1, swap_out=2, psi_some=55.53, io_full=84.82)

        assert current.check_thrashing(prev) is True

    def test_io_pressure_threshold_boundary(self):
        """The veto bites strictly above io_pressure_threshold, not at it."""
        thrash_protect.init_config(argparse.Namespace(config=None, psi_swap_floor=0, io_pressure_threshold=50.0))

        prev, current = self._pair(swap_in=1, swap_out=2, psi_some=55.53, io_full=50.0)
        assert current.check_thrashing(prev) is True

        prev, current = self._pair(swap_in=1, swap_out=2, psi_some=55.53, io_full=50.1)
        assert current.check_thrashing(prev) is False

    ## --- fix 1, continued: the refault split must not lie -----------------

    def test_refault_read_failure_does_not_leak_lifetime_ratio(self):
        """A failed /proc/vmstat read must not be read as "no refaults".

        Otherwise the next interval computes its anon fraction against zero,
        i.e. against the lifetime counters, and damps (or fails to damp) on a
        ratio that has nothing to do with the interval.
        """
        thrash_protect.init_config(argparse.Namespace(config=None))
        prev, current = self._pair(swap_in=2, swap_out=2, psi_some=55.53, refault_anon=5, refault_file=5000)
        prev.refaults = None  # previous sample could not be read

        assert current.check_thrashing(prev) is True

    def test_anon_fraction_is_clamped(self):
        """A counter that goes backwards must not make psi_weight < 1.0."""
        thrash_protect.init_config(argparse.Namespace(config=None))
        prev, current = self._pair(swap_in=2, swap_out=2, psi_some=55.53, refault_anon=0, refault_file=5000)
        prev.refaults = (100, 0)  # anon went backwards, file shot up

        assert current.check_thrashing(prev) is True

    def test_get_workingset_refaults_read_failure(self):
        """A read failure reports None, distinct from the pre-5.9 zeros."""
        mock = FileMockup({})
        with patch("thrash_protect.open", new=mock.open):
            assert thrash_protect.get_workingset_refaults() is None

    ## --- the off switch has to survive the config layers -------------------

    def test_io_pressure_veto_is_settable_from_env(self):
        """argparse must not mask a config-file or environment setting."""
        parser = thrash_protect.create_argument_parser()
        args = parser.parse_args([])
        assert args.io_pressure_veto is None

        with patch.dict(os.environ, {"THRASH_PROTECT_IO_PRESSURE_VETO": "0"}):
            cfg, _ = thrash_protect.load_config(args)
        assert cfg["io_pressure_veto"] is False

    ## --- parsers -----------------------------------------------------------

    def test_get_workingset_refaults(self):
        """Parse workingset_refault_anon / _file out of /proc/vmstat."""
        vmstat = (
            b"nr_free_pages 12345\n"
            b"workingset_refault_anon 26729497\n"
            b"workingset_refault_file 251074206\n"
            b"pgmajfault 28682345\n"
        )
        mock = FileMockup({"/proc/vmstat": vmstat})
        with patch("thrash_protect.open", new=mock.open):
            assert thrash_protect.get_workingset_refaults() == (26729497, 251074206)

    def test_get_workingset_refaults_missing(self):
        """Kernels below 5.9 lack the split counters; report zeros."""
        mock = FileMockup({"/proc/vmstat": b"nr_free_pages 12345\npgmajfault 7\n"})
        with patch("thrash_protect.open", new=mock.open):
            assert thrash_protect.get_workingset_refaults() == (0, 0)

    def test_system_state_reads_vmstat_once(self):
        """One SystemState sample opens /proc/vmstat exactly once.

        The daemon polls faster the busier the box gets; parsing the same
        file three times per interval adds to the load it is reacting to.
        """
        vmstat = (
            b"pgmajfault 28682345\n"
            b"pswpin 11\n"
            b"pswpout 22\n"
            b"zswpin 33\n"
            b"zswpout 44\n"
            b"workingset_refault_anon 55\n"
            b"workingset_refault_file 66\n"
        )
        mock = FileMockup({"/proc/vmstat": vmstat})
        opened = []

        def counting_open(fn, mode="r"):
            opened.append(fn)
            return mock.open(fn, mode)

        with patch("thrash_protect.open", new=counting_open):
            state = thrash_protect.SystemState()
        assert opened.count("/proc/vmstat") == 1
        assert state.pagefaults == 28682345
        assert state.swapcount == (11, 22, 33, 44)
        assert state.refaults == (55, 66)

    def test_get_io_pressure(self):
        """Parse /proc/pressure/io in the same shape as memory pressure."""
        io = (
            b"some avg10=98.66 avg60=98.74 avg300=99.03 total=115710390755\n"
            b"full avg10=84.82 avg60=42.26 avg300=56.53 total=97542922807\n"
        )
        mock = FileMockup({"/proc/pressure/io": io})
        with patch("thrash_protect.open", new=mock.open):
            with patch("thrash_protect.is_psi_available", return_value=True):
                result = thrash_protect.get_io_pressure()
        assert result["full"]["avg10"] == 84.82
        assert result["some"]["avg10"] == 98.66


class TestCgroupPressureSelector:
    """Tests for CgroupPressureProcessSelector."""

    def test_get_cgroup_pressure(self):
        """Test reading cgroup pressure."""
        selector = thrash_protect.CgroupPressureProcessSelector()
        # Get our own cgroup
        pid = os.getpid()
        cgroup_path = thrash_protect.get_cgroup_path(pid)
        if cgroup_path:
            pressure = selector.get_cgroup_pressure(cgroup_path)
            # May be None if memory.pressure doesn't exist
            if pressure is not None:
                assert isinstance(pressure, float)
                assert pressure >= 0

    def test_cgroup_pressure_caching(self):
        """Test that cgroup pressure readings are cached."""
        selector = thrash_protect.CgroupPressureProcessSelector()
        pid = os.getpid()
        cgroup_path = thrash_protect.get_cgroup_path(pid)
        if not cgroup_path:
            pytest.skip("No cgroup path available")
        if not os.path.exists("/sys/fs/cgroup/cgroup.controllers"):
            pytest.skip("cgroupfs not mounted (e.g. a build sandbox)")

        # First call
        pressure1 = selector.get_cgroup_pressure(cgroup_path)
        # Second call should use cache
        pressure2 = selector.get_cgroup_pressure(cgroup_path)

        # Both should be the same (cached)
        assert pressure1 == pressure2
        # Cache should have one entry
        assert cgroup_path in selector.cgroup_pressure_cache

    def test_selector_in_global_collection(self):
        """Test that CgroupPressureProcessSelector is in the global collection."""
        global_selector = thrash_protect.GlobalProcessSelector()
        selector_types = [type(s).__name__ for s in global_selector.collection]
        assert "CgroupPressureProcessSelector" in selector_types
        # Should be after LastFrozenProcessSelector
        last_frozen_idx = selector_types.index("LastFrozenProcessSelector")
        cgroup_idx = selector_types.index("CgroupPressureProcessSelector")
        assert cgroup_idx == last_frozen_idx + 1

    def test_oom_score_unbiases_large_cgroups(self):
        """Test that OOM score prevents bias toward large aggregate cgroups.

        A chromium renderer in a large session cgroup (high aggregate pressure=5%,
        low oom_score=100) should lose to a claude process in a small cgroup
        (low pressure=2%, high oom_score=800).
        """
        selector = thrash_protect.CgroupPressureProcessSelector()

        files = {
            # chromium renderer: low oom_score, high cgroup pressure
            "/proc/1000/stat": b"1000 (chromium) S 1 1000 1000 0 -1 0 0 0 0 0 0 0 0 0 20 0 1 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0",
            "/proc/1000/oom_score": b"100\n",
            "/proc/1000/cgroup": b"0::/user.slice/user-1000.slice/session-1.scope\n",
            # claude: high oom_score, lower cgroup pressure
            "/proc/2000/stat": b"2000 (claude) S 1 2000 2000 0 -1 0 0 0 0 0 0 0 0 0 20 0 1 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0",
            "/proc/2000/oom_score": b"800\n",
            "/proc/2000/cgroup": b"0::/user.slice/user-1000.slice/user@1000.service/tmux-spawn-abc.scope\n",
        }
        cgroup_pressures = {
            "/sys/fs/cgroup/user.slice/user-1000.slice/session-1.scope": 5.0,
            "/sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/tmux-spawn-abc.scope": 2.0,
        }

        def mock_get_pressure(cgroup_path):
            return cgroup_pressures.get(cgroup_path)

        with patch("thrash_protect.open", new=FileMockup(files).open):
            with patch("thrash_protect.is_psi_available", return_value=True):
                with patch("glob.glob", return_value=["/proc/1000/stat", "/proc/2000/stat"]):
                    with patch.object(selector, "get_cgroup_pressure", side_effect=mock_get_pressure):
                        result = selector.scan()

        # claude (score=2*800=1600) should win over chromium (score=5*100=500)
        assert result is not None
        assert 2000 in result


class TestCgroupFreezing:
    """Tests for cgroup-based freezing functionality."""

    def test_get_cgroup_path_self(self):
        """Test getting cgroup path for the current process."""
        pid = os.getpid()
        cgroup_path = thrash_protect.get_cgroup_path(pid)
        # Should return a path or None (depending on system configuration)
        if cgroup_path:
            assert cgroup_path.startswith("/sys/fs/cgroup/")
            if not os.path.exists("/sys/fs/cgroup/cgroup.controllers"):
                pytest.skip("cgroupfs not mounted (e.g. a build sandbox)")
            assert os.path.exists(cgroup_path)

    def test_get_cgroup_path_nonexistent(self):
        """Test getting cgroup path for non-existent process."""
        cgroup_path = thrash_protect.get_cgroup_path(999999999)
        assert cgroup_path is None

    def test_is_cgroup_freezable(self):
        """Test cgroup freezable check."""
        # None path should not be freezable
        assert thrash_protect.is_cgroup_freezable(None) is False
        # Non-existent path should not be freezable
        assert thrash_protect.is_cgroup_freezable("/nonexistent/path") is False

    def test_should_use_cgroup_freeze_regular_process(self):
        """Test that regular processes don't use cgroup freezing."""
        # Current process is not in tmux/screen, should not use cgroup freeze
        pid = os.getpid()
        result = thrash_protect.should_use_cgroup_freeze(pid)
        # Unless we're actually running in tmux, this should be None
        # (The test might return a path if running inside tmux)
        if result:
            assert "tmux-spawn" in result or "screen-" in result

    @patch("thrash_protect.get_cgroup_path")
    @patch("thrash_protect.is_cgroup_freezable")
    def test_should_use_cgroup_freeze_scope(self, mock_freezable, mock_cgroup):
        """Test that .scope under user@service uses cgroup freezing."""
        mock_cgroup.return_value = "/sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/tmux-spawn-abc123.scope"
        mock_freezable.return_value = True
        result = thrash_protect.should_use_cgroup_freeze(12345)
        assert result == "/sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/tmux-spawn-abc123.scope"

    @patch("thrash_protect.get_cgroup_path")
    @patch("thrash_protect.is_cgroup_freezable")
    def test_should_use_cgroup_freeze_any_scope(self, mock_freezable, mock_cgroup):
        """Test that any .scope under user@service uses cgroup freezing."""
        mock_cgroup.return_value = "/sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/run-12345.scope"
        mock_freezable.return_value = True
        result = thrash_protect.should_use_cgroup_freeze(12345)
        assert result == "/sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/run-12345.scope"

    @patch("thrash_protect.get_cgroup_path")
    @patch("thrash_protect.is_cgroup_freezable")
    def test_should_not_freeze_session_scope(self, mock_freezable, mock_cgroup):
        """Test that session-N.scope (under user-N.slice, not user@) is rejected."""
        mock_cgroup.return_value = "/sys/fs/cgroup/user.slice/user-1000.slice/session-1.scope"
        mock_freezable.return_value = True
        result = thrash_protect.should_use_cgroup_freeze(12345)
        assert result is None

    @patch("thrash_protect.get_cgroup_path")
    @patch("thrash_protect.is_cgroup_freezable")
    def test_should_not_freeze_user_manager_scope(self, mock_freezable, mock_cgroup):
        """init.scope under user@N.service holds the user's systemd manager;
        freezing it stalls every user service and the session with it."""
        mock_cgroup.return_value = "/sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/init.scope"
        mock_freezable.return_value = True
        assert thrash_protect.should_use_cgroup_freeze(12345) is None

    @patch("thrash_protect.get_cgroup_path")
    @patch("thrash_protect.is_cgroup_freezable")
    def test_should_not_freeze_system_scope(self, mock_freezable, mock_cgroup):
        """Test that system .scope cgroups are rejected."""
        mock_cgroup.return_value = "/sys/fs/cgroup/system.slice/some-service.scope"
        mock_freezable.return_value = True
        result = thrash_protect.should_use_cgroup_freeze(12345)
        assert result is None

    @patch("thrash_protect.get_cgroup_path")
    @patch("thrash_protect.is_cgroup_freezable")
    def test_should_not_use_cgroup_freeze_slice(self, mock_freezable, mock_cgroup):
        """Test that .slice cgroups don't use cgroup freezing (shared by many processes)."""
        mock_cgroup.return_value = "/sys/fs/cgroup/user.slice/user-1000.slice"
        mock_freezable.return_value = True
        result = thrash_protect.should_use_cgroup_freeze(12345)
        assert result is None

    def test_get_all_frozen_pids_empty(self):
        """Test get_all_frozen_pids with no frozen processes."""
        result = thrash_protect.get_all_frozen_pids()
        assert result == []

    def test_get_all_frozen_pids_with_frozen(self):
        """Test get_all_frozen_pids with frozen processes."""
        # Use unified frozen_items format
        thrash_protect._tp.frozen_items = [
            ("sigstop", (10,)),
            ("sigstop", (20, 30)),
            ("cgroup", "/cgroup/path", (40, 50)),
        ]
        result = thrash_protect.get_all_frozen_pids()
        assert (10,) in result
        assert (20, 30) in result
        assert (40, 50) in result
        assert len(result) == 3

    @patch("thrash_protect.kill")
    @patch("thrash_protect.open")
    @patch("thrash_protect.unlink")
    @patch("thrash_protect.unfreeze_cgroup")
    def test_cleanup_with_cgroups(self, mock_unfreeze_cgroup, unlink, open, kill):
        """Test cleanup unfreezes both cgroups and regular pids."""
        # Use unified frozen_items format
        thrash_protect._tp.frozen_items = [
            ("sigstop", (10,)),
            ("sigstop", (20, 30)),
            ("cgroup", "/cgroup/path1", (40,)),
            ("cgroup", "/cgroup/path2", (50, 60)),
        ]
        thrash_protect.cleanup()
        # Should unfreeze both cgroups
        assert mock_unfreeze_cgroup.call_count == 2
        # Should SIGCONT regular pids (10, 30, 20 - in reverse order for tuples)
        assert kill.call_count == 3

    @patch("thrash_protect.freeze_cgroup", return_value=True)
    @patch("thrash_protect.should_use_cgroup_freeze")
    @patch("thrash_protect.open")
    @patch("thrash_protect.unlink")
    def test_no_duplicate_cgroup_frozen_items(self, unlink, open, mock_should_use, mock_freeze):
        """Test that freezing the same cgroup twice creates only one entry."""
        cgroup_path = "/sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/tmux-spawn-abc.scope"
        mock_should_use.return_value = cgroup_path

        thrash_protect.freeze_something((100,))
        thrash_protect.freeze_something((200,))

        cgroup_entries = [item for item in thrash_protect._tp.frozen_items if item[0] == "cgroup"]
        assert len(cgroup_entries) == 1
        assert cgroup_entries[0][1] == cgroup_path


class TestSwapStorageDetection:
    """Tests for SSD/HDD auto-detection and swap threshold adjustment."""

    def test_detect_ssd(self):
        """Test detection of SSD swap device."""
        proc_swaps = "Filename\t\t\t\tType\t\tSize\t\tUsed\t\tPriority\n/dev/sda2\tpartition\t8388604\t\t0\t\t-2\n"
        with patch("builtins.open", return_value=StringIO(proc_swaps)):
            with patch("thrash_protect._get_device_rotational", return_value=0):
                result = _real_detect_swap_storage_type()
                assert result == "ssd"

    def test_detect_hdd(self):
        """Test detection of HDD swap device."""
        proc_swaps = "Filename\t\t\t\tType\t\tSize\t\tUsed\t\tPriority\n/dev/sda2\tpartition\t8388604\t\t0\t\t-2\n"
        with patch("builtins.open", return_value=StringIO(proc_swaps)):
            with patch("thrash_protect._get_device_rotational", return_value=1):
                result = _real_detect_swap_storage_type()
                assert result == "hdd"

    def test_detect_mixed_returns_hdd(self):
        """Test that mixed SSD+HDD returns 'hdd' (conservative)."""
        proc_swaps = (
            "Filename\t\t\t\tType\t\tSize\t\tUsed\t\tPriority\n"
            "/dev/sda2\tpartition\t8388604\t\t0\t\t-2\n"
            "/dev/sdb1\tpartition\t4194304\t\t0\t\t-1\n"
        )
        rotational_values = {"/dev/sda2": 0, "/dev/sdb1": 1}

        def mock_rotational(device):
            return rotational_values.get(device)

        with patch("builtins.open", return_value=StringIO(proc_swaps)):
            with patch("thrash_protect._get_device_rotational", side_effect=mock_rotational):
                result = _real_detect_swap_storage_type()
                assert result == "hdd"

    def test_detect_no_swap(self):
        """Test detection with no swap devices."""
        proc_swaps = "Filename\t\t\t\tType\t\tSize\t\tUsed\t\tPriority\n"
        with patch("builtins.open", return_value=StringIO(proc_swaps)):
            result = _real_detect_swap_storage_type()
            assert result is None

    def test_detect_proc_swaps_missing(self):
        """Test detection when /proc/swaps is not available."""
        with patch("builtins.open", side_effect=FileNotFoundError):
            result = _real_detect_swap_storage_type()
            assert result is None

    def test_detect_unresolvable_device(self):
        """Test detection when device rotational info is unavailable."""
        proc_swaps = "Filename\t\t\t\tType\t\tSize\t\tUsed\t\tPriority\n/dev/nbd0\tpartition\t8388604\t\t0\t\t-2\n"
        with patch("builtins.open", return_value=StringIO(proc_swaps)):
            with patch("thrash_protect._get_device_rotational", return_value=None):
                result = _real_detect_swap_storage_type()
                assert result is None

    def test_detect_zram(self):
        """zram reports rotational=0 like an SSD, but it is compressed RAM."""
        proc_swaps = "Filename\t\t\t\tType\t\tSize\t\tUsed\t\tPriority\n/dev/zram0\tpartition\t8388604\t\t0\t\t100\n"
        with self._fake_files({"/proc/swaps": proc_swaps}):
            with patch("thrash_protect._get_device_rotational", return_value=0):
                assert _real_detect_swap_storage_type() == "zram"

    def test_detect_zram_with_ssd_returns_ssd(self):
        """zram and disk pages share pswpin/pswpout, so a disk alongside zram wins."""
        proc_swaps = (
            "Filename\t\t\t\tType\t\tSize\t\tUsed\t\tPriority\n"
            "/dev/zram0\tpartition\t8388604\t\t0\t\t100\n"
            "/dev/sda2\tpartition\t8388604\t\t0\t\t-2\n"
        )
        with self._fake_files({"/proc/swaps": proc_swaps}):
            with patch("thrash_protect._get_device_rotational", return_value=0):
                assert _real_detect_swap_storage_type() == "ssd"

    def test_detect_zram_with_hdd_returns_hdd(self):
        proc_swaps = (
            "Filename\t\t\t\tType\t\tSize\t\tUsed\t\tPriority\n"
            "/dev/zram0\tpartition\t8388604\t\t0\t\t100\n"
            "/dev/sdb1\tpartition\t4194304\t\t0\t\t-1\n"
        )
        rotational_values = {"/dev/zram0": 0, "/dev/sdb1": 1}
        with self._fake_files({"/proc/swaps": proc_swaps}):
            with patch("thrash_protect._get_device_rotational", side_effect=rotational_values.get):
                assert _real_detect_swap_storage_type() == "hdd"

    def test_detect_zram_with_swapfile_returns_ssd(self):
        """A swap file has no rotational flag of its own; next to zram it is still disk."""
        proc_swaps = (
            "Filename\t\t\t\tType\t\tSize\t\tUsed\t\tPriority\n"
            "/dev/zram0\tpartition\t8388604\t\t0\t\t100\n"
            "/swap.img\tfile\t\t2097148\t\t0\t\t-2\n"
        )
        rotational_values = {"/dev/zram0": 0}
        with self._fake_files({"/proc/swaps": proc_swaps}):
            with patch("thrash_protect._get_device_rotational", side_effect=rotational_values.get):
                assert _real_detect_swap_storage_type() == "ssd"

    def test_swapfile_named_zram_is_not_zram(self):
        proc_swaps = "Filename\t\t\t\tType\t\tSize\t\tUsed\t\tPriority\n/var/zram0\tfile\t2097148\t0\t-2\n"
        with patch("builtins.open", return_value=StringIO(proc_swaps)):
            with patch("thrash_protect._get_device_rotational", return_value=None):
                assert _real_detect_swap_storage_type() is None

    @staticmethod
    def _fake_files(files):
        def fake_open(path, *args, **kwargs):
            if path in files:
                return StringIO(files[path])
            raise FileNotFoundError(path)

        return patch("builtins.open", side_effect=fake_open)

    SWAPS_ZRAM = "Filename\t\t\t\tType\t\tSize\t\tUsed\t\tPriority\n/dev/zram0\tpartition\t8388604\t\t0\t\t100\n"

    def test_detect_zram_without_writeback_is_zram(self):
        files = {"/proc/swaps": self.SWAPS_ZRAM, "/sys/block/zram0/backing_dev": "none\n"}
        with self._fake_files(files):
            with patch("thrash_protect._get_device_rotational", return_value=0):
                assert _real_detect_swap_storage_type() == "zram"

    ## bd_stat: bd_count bd_reads bd_writes, in 4 KiB pages
    WRITTEN_BACK = {"/sys/block/zram0/backing_dev": "/dev/sdb1\n", "/sys/block/zram0/bd_stat": "128 3 128\n"}

    def test_detect_zram_with_backing_dev_but_nothing_written_back_is_zram(self):
        """Writeback is triggered from userspace: a backing_dev alone puts nothing on disk."""
        files = {
            "/proc/swaps": self.SWAPS_ZRAM,
            "/sys/block/zram0/backing_dev": "/dev/sdb1\n",
            "/sys/block/zram0/bd_stat": "0 0 0\n",
        }
        with self._fake_files(files):
            with patch("thrash_protect._get_device_rotational", return_value=1):
                assert _real_detect_swap_storage_type() == "zram"

    def test_detect_zram_with_backing_dev_without_bd_stat_is_zram(self):
        files = {"/proc/swaps": self.SWAPS_ZRAM, "/sys/block/zram0/backing_dev": "/dev/sdb1\n"}
        with self._fake_files(files):
            with patch("thrash_protect._get_device_rotational", return_value=1):
                assert _real_detect_swap_storage_type() == "zram"

    def test_detect_zram_with_ssd_backing_dev_is_ssd(self):
        """Pages written back to the backing device are on disk."""
        files = {"/proc/swaps": self.SWAPS_ZRAM, **self.WRITTEN_BACK}
        rotational = {"/dev/zram0": 0, "/dev/sdb1": 0}
        with self._fake_files(files):
            with patch("thrash_protect._get_device_rotational", side_effect=rotational.get):
                assert _real_detect_swap_storage_type() == "ssd"

    def test_detect_zram_with_hdd_backing_dev_is_hdd(self):
        files = {"/proc/swaps": self.SWAPS_ZRAM, **self.WRITTEN_BACK}
        rotational = {"/dev/zram0": 0, "/dev/sdb1": 1}
        with self._fake_files(files):
            with patch("thrash_protect._get_device_rotational", side_effect=rotational.get):
                assert _real_detect_swap_storage_type() == "hdd"

    def test_detect_zram_with_unresolvable_backing_dev_is_not_zram(self):
        """Unknown disk, like a lone swap file: None."""
        files = {"/proc/swaps": self.SWAPS_ZRAM, **self.WRITTEN_BACK, "/sys/block/zram0/backing_dev": "/dev/loop0\n"}
        rotational = {"/dev/zram0": 0}
        with self._fake_files(files):
            with patch("thrash_protect._get_device_rotational", side_effect=rotational.get):
                assert _real_detect_swap_storage_type() is None

    def test_reprobe_picks_up_zram_enabled_after_startup(self):
        """A swapon of zram after the daemon started left the SSD weights in place."""
        with patch("thrash_protect.detect_swap_storage_type", return_value="ssd"):
            thrash_protect.init_config(argparse.Namespace(config=None))
        assert thrash_protect.config.pswp_weight == 8.0
        assert thrash_protect._tp.memory_predictor.zram is False
        with patch("thrash_protect.detect_swap_storage_type", return_value="zram"):
            with patch("thrash_protect.read_zram_swap", return_value=(8388604, 0, 2.0)):
                thrash_protect.reprobe_swap_storage()
        assert thrash_protect.config._resolved_storage_type == "zram"
        assert thrash_protect.config.pswp_weight == 1.0
        assert thrash_protect.config.swap_page_threshold == 512
        assert thrash_protect.config.pgmajfault_scan_threshold == 512 * 4
        assert thrash_protect._tp.memory_predictor.zram is True

    def test_reprobe_back_to_hdd_restores_weights(self):
        with patch("thrash_protect.detect_swap_storage_type", return_value="zram"):
            with patch("thrash_protect.read_zram_swap", return_value=(8388604, 0, 2.0)):
                thrash_protect.init_config(argparse.Namespace(config=None))
        with patch("thrash_protect.detect_swap_storage_type", return_value="hdd"):
            thrash_protect.reprobe_swap_storage()
        assert thrash_protect.config.pswp_weight == 128.0
        assert thrash_protect.config.swap_page_threshold == 4
        assert thrash_protect.config.oom_swap_weight == 4.0
        assert thrash_protect._tp.memory_predictor.swap_weight == 4.0
        assert thrash_protect._tp.memory_predictor.zram is False

    def test_reprobe_keeps_explicit_settings(self):
        args = argparse.Namespace(config=None, swap_page_threshold=16, pswp_weight=3.0, oom_swap_weight=1.5)
        with patch("thrash_protect.detect_swap_storage_type", return_value="ssd"):
            thrash_protect.init_config(args)
        with patch("thrash_protect.detect_swap_storage_type", return_value="hdd"):
            thrash_protect.reprobe_swap_storage()
        assert thrash_protect.config.swap_page_threshold == 16
        assert thrash_protect.config.pswp_weight == 3.0
        assert thrash_protect.config.oom_swap_weight == 1.5
        assert thrash_protect._tp.memory_predictor.swap_weight == 1.5

    def test_reprobe_keeps_explicit_storage_type(self):
        thrash_protect.init_config(argparse.Namespace(config=None, storage_type="ssd"))
        with patch("thrash_protect.detect_swap_storage_type", return_value="zram") as detect:
            thrash_protect.reprobe_swap_storage()
        detect.assert_not_called()
        assert thrash_protect.config.pswp_weight == 8.0

    def test_reprobe_to_none_keeps_the_last_known_type(self):
        """None (a swapoff, a failed read) would get the HDD threshold with the SSD weight."""
        with patch("thrash_protect.detect_swap_storage_type", return_value="ssd"):
            thrash_protect.init_config(argparse.Namespace(config=None))
        with patch("thrash_protect.detect_swap_storage_type", return_value=None):
            thrash_protect.reprobe_swap_storage()
        assert thrash_protect.config._resolved_storage_type == "ssd"
        assert thrash_protect.config.swap_page_threshold == 64
        assert thrash_protect.config.pswp_weight == 8.0

    def test_reprobe_updates_predictor_zram_with_explicit_storage_type(self):
        thrash_protect.init_config(argparse.Namespace(config=None, storage_type="ssd"))
        assert thrash_protect._tp.memory_predictor.zram is False
        with patch("thrash_protect.read_zram_swap", return_value=(8388604, 0, 2.0)):
            thrash_protect.reprobe_swap_storage()
        assert thrash_protect._tp.memory_predictor.zram is True
        assert thrash_protect.config.pswp_weight == 8.0

    def test_writeback_state_is_cached_until_reprobe(self):
        """bd_stat is read once per device, not on every tick; a reprobe reads it again."""
        files = {
            "/proc/swaps": self.SWAPS_ZRAM,
            "/sys/block/zram0/mm_stat": "0 0 0 0 0 0 0 0 0\n",
            "/sys/block/zram0/backing_dev": "/dev/sdb1\n",
            "/sys/block/zram0/bd_stat": "0 0 0\n",
        }
        opened = []

        def fake_open(path, *args, **kwargs):
            opened.append(path)
            if path in files:
                return StringIO(files[path])
            raise FileNotFoundError(path)

        thrash_protect.init_config(argparse.Namespace(config=None))
        with patch("builtins.open", side_effect=fake_open):
            assert _real_read_zram_swap() is not None
            assert _real_read_zram_swap() is not None
            assert opened.count("/sys/block/zram0/bd_stat") == 1
            files["/sys/block/zram0/bd_stat"] = "128 0 128\n"
            with patch("thrash_protect.read_zram_swap", side_effect=_real_read_zram_swap):
                thrash_protect.reprobe_swap_storage()
            assert _real_read_zram_swap() is None
            assert opened.count("/sys/block/zram0/bd_stat") == 2

    def test_reprobe_waits_while_busy_or_frozen(self):
        """Thresholds must not change in the middle of an episode."""
        thrash_protect.init_config(argparse.Namespace(config=None))
        tp = thrash_protect._tp
        tp.next_swap_reprobe = 1000.0
        with patch("thrash_protect.reprobe_swap_storage") as reprobe:
            tp.maybe_reprobe_swap_storage(1000.0, busy=True)
            tp.frozen_items.append(("sigstop", (4194400,)))
            tp.maybe_reprobe_swap_storage(1001.0)
            assert reprobe.call_count == 0
            tp.frozen_items.clear()
            tp.maybe_reprobe_swap_storage(1002.0)
            assert reprobe.call_count == 1

    def test_reprobe_is_periodic(self):
        thrash_protect.init_config(argparse.Namespace(config=None))
        tp = thrash_protect._tp
        tp.next_swap_reprobe = 1000.0
        with patch("thrash_protect.reprobe_swap_storage") as reprobe:
            tp.maybe_reprobe_swap_storage(999.0)
            assert reprobe.call_count == 0
            tp.maybe_reprobe_swap_storage(1000.0)
            tp.maybe_reprobe_swap_storage(1000.0 + thrash_protect.SWAP_REPROBE_INTERVAL - 1)
            assert reprobe.call_count == 1
            tp.maybe_reprobe_swap_storage(1000.0 + thrash_protect.SWAP_REPROBE_INTERVAL)
            assert reprobe.call_count == 2

    def test_zram_weighted_like_zswap(self):
        """zram pages are counted once, like zswap pages, at the same 512-page trigger level."""
        with patch("thrash_protect.detect_swap_storage_type", return_value="zram"):
            thrash_protect.init_config(argparse.Namespace(config=None))
        assert thrash_protect.config.pswp_weight == 1.0
        assert thrash_protect.config.swap_page_threshold * thrash_protect.config.pswp_weight == 512

    def test_zram_with_explicit_threshold_keeps_ssd_weight(self):
        """An explicit swap_page_threshold (the example config shipped 4) was
        no longer scaled by any weight on zram: 4 pages instead of 32."""
        with patch("thrash_protect.detect_swap_storage_type", return_value="zram"):
            thrash_protect.init_config(argparse.Namespace(config=None, swap_page_threshold=4))
        assert thrash_protect.config.pswp_weight == 8.0
        thrash_protect.init_config(argparse.Namespace(config=None))

    def test_zram_with_explicit_threshold_and_weight(self):
        with patch("thrash_protect.detect_swap_storage_type", return_value="zram"):
            thrash_protect.init_config(argparse.Namespace(config=None, swap_page_threshold=4, pswp_weight=2.0))
        assert thrash_protect.config.pswp_weight == 2.0
        thrash_protect.init_config(argparse.Namespace(config=None))

    def test_zram_storage_type_cli(self):
        parser = thrash_protect.create_argument_parser()
        assert parser.parse_args(["--storage-type", "zram"]).storage_type == "zram"

    @staticmethod
    def _zram_check(swap_in, swap_out):
        with patch("thrash_protect.detect_swap_storage_type", return_value="zram"):
            thrash_protect.init_config(argparse.Namespace(config=None))
        prev = thrash_protect.SystemState.__new__(thrash_protect.SystemState)
        prev.cooldown_counter = 0
        prev.swapcount = (0, 0, 0, 0)
        prev.timer_alert = False
        prev.timestamp = time.time() - 1.0
        current = thrash_protect.SystemState.__new__(thrash_protect.SystemState)
        current.psi = None
        current.timestamp = time.time()
        current.swapcount = (swap_in, swap_out, 0, 0)
        return current.check_thrashing(prev)

    def test_zram_write_burst_does_not_trigger(self):
        """A one-way write-out to zram (measured live: 2 in / 4627 out per tick)
        scored 2.27 with the SSD weight and froze a process on an idle box."""
        assert self._zram_check(2, 4627) is False

    def test_zram_bidirectional_traffic_triggers(self):
        """Measured live under real pressure: 645 in / 1526 out per tick."""
        assert self._zram_check(645, 1526) is True

    def test_ssd_auto_adjusts_threshold(self):
        """Test that SSD detection auto-adjusts swap_page_threshold to 64."""
        with patch("thrash_protect.detect_swap_storage_type", return_value="ssd"):
            args = argparse.Namespace(config=None)
            thrash_protect.init_config(args)
            assert thrash_protect.config.swap_page_threshold == 64
            assert thrash_protect.config.pgmajfault_scan_threshold == 64 * 4

    def test_hdd_keeps_default_threshold(self):
        """Test that HDD detection keeps default swap_page_threshold."""
        with patch("thrash_protect.detect_swap_storage_type", return_value="hdd"):
            args = argparse.Namespace(config=None)
            thrash_protect.init_config(args)
            assert thrash_protect.config.swap_page_threshold == 4

    def test_pswp_weight_hdd_default(self):
        """Test that HDD detection sets pswp_weight to 128."""
        with patch("thrash_protect.detect_swap_storage_type", return_value="hdd"):
            args = argparse.Namespace(config=None)
            thrash_protect.init_config(args)
            assert thrash_protect.config.pswp_weight == 128.0

    def test_pswp_weight_ssd_default(self):
        """Test that SSD detection sets pswp_weight to 8."""
        with patch("thrash_protect.detect_swap_storage_type", return_value="ssd"):
            args = argparse.Namespace(config=None)
            thrash_protect.init_config(args)
            assert thrash_protect.config.pswp_weight == 8.0

    def test_pswp_weight_unknown_default(self):
        """Test that unknown storage type sets pswp_weight to 8 (SSD-safe default)."""
        with patch("thrash_protect.detect_swap_storage_type", return_value=None):
            args = argparse.Namespace(config=None)
            thrash_protect.init_config(args)
            assert thrash_protect.config.pswp_weight == 8.0

    def test_pswp_weight_effective_threshold_storage_independent(self):
        """Test that effective zswap threshold (swap_page_threshold * pswp_weight) is
        the same for HDD and SSD, making zswap detection sensitivity storage-type-independent."""
        with patch("thrash_protect.detect_swap_storage_type", return_value="hdd"):
            thrash_protect.init_config(argparse.Namespace(config=None))
            hdd_effective = thrash_protect.config.swap_page_threshold * thrash_protect.config.pswp_weight

        with patch("thrash_protect.detect_swap_storage_type", return_value="ssd"):
            thrash_protect.init_config(argparse.Namespace(config=None))
            ssd_effective = thrash_protect.config.swap_page_threshold * thrash_protect.config.pswp_weight

        assert hdd_effective == ssd_effective  # both 512

    def test_pswp_weight_cli_override(self):
        """Test that --pswp-weight CLI flag overrides auto-detection."""
        parser = thrash_protect.create_argument_parser()
        args = parser.parse_args(["--pswp-weight", "32"])
        assert args.pswp_weight == 32.0

    def test_explicit_threshold_not_overridden_by_ssd(self):
        """Test that explicitly set swap_page_threshold is not overridden by SSD detection."""
        with patch("thrash_protect.detect_swap_storage_type", return_value="ssd"):
            args = argparse.Namespace(config=None, swap_page_threshold=16)
            thrash_protect.init_config(args)
            assert thrash_protect.config.swap_page_threshold == 16

    def test_storage_type_cli_override(self):
        """Test --storage-type CLI flag overrides auto-detection."""
        parser = thrash_protect.create_argument_parser()
        args = parser.parse_args(["--storage-type", "hdd"])
        assert args.storage_type == "hdd"

    def test_load_config_tracks_explicitly_set_keys(self):
        """Test that load_config returns explicitly set keys."""
        args = argparse.Namespace(config=None, interval=2.0, swap_page_threshold=None)
        _, explicitly_set = thrash_protect.load_config(args)
        assert "interval" in explicitly_set
        assert "swap_page_threshold" not in explicitly_set


class TestOOMProtection:
    """Tests for OOM protection / memory exhaustion prediction."""

    def test_read_meminfo(self):
        """Test reading MemAvailable, SwapFree, MemTotal, SwapTotal from /proc/meminfo."""
        meminfo = (
            "MemTotal:       16384000 kB\n"
            "MemFree:         1000000 kB\n"
            "MemAvailable:    4000000 kB\n"
            "Buffers:          500000 kB\n"
            "SwapTotal:       8000000 kB\n"
            "SwapFree:        6000000 kB\n"
        )
        with patch("builtins.open", return_value=StringIO(meminfo)):
            result = thrash_protect.read_meminfo()
            assert result == (4000000, 6000000, 16384000, 8000000)

    def test_read_meminfo_missing(self):
        """Test read_meminfo when /proc/meminfo is not available."""
        with patch("builtins.open", side_effect=FileNotFoundError):
            result = thrash_protect.read_meminfo()
            assert result is None

    def test_predictor_first_observation(self):
        """Test that first observation returns None (need two points)."""
        predictor = thrash_protect.MemoryExhaustionPredictor(swap_weight=2.0, observation_window=60, horizon=600)
        with patch("thrash_protect.read_meminfo", return_value=(4000000, 6000000, 16000000, 8000000)):
            eta = predictor.update_and_predict()
            assert eta is None

    def test_predictor_stable_memory(self):
        """Test that stable memory returns None (not declining)."""
        predictor = thrash_protect.MemoryExhaustionPredictor(swap_weight=2.0, observation_window=60, horizon=600)

        with patch("thrash_protect.read_meminfo", return_value=(4000000, 6000000, 16000000, 8000000)):
            with patch("time.time", return_value=1000.0):
                predictor.update_and_predict()

        # Same values = not declining
        with patch("thrash_protect.read_meminfo", return_value=(4000000, 6000000, 16000000, 8000000)):
            with patch("time.time", return_value=1010.0):
                eta = predictor.update_and_predict()
                assert eta is None

    def test_predictor_increasing_memory(self):
        """Test that increasing memory returns None."""
        predictor = thrash_protect.MemoryExhaustionPredictor(swap_weight=2.0, observation_window=60, horizon=600)

        with patch("thrash_protect.read_meminfo", return_value=(4000000, 6000000, 16000000, 8000000)):
            with patch("time.time", return_value=1000.0):
                predictor.update_and_predict()

        # Memory increased
        with patch("thrash_protect.read_meminfo", return_value=(5000000, 6000000, 16000000, 8000000)):
            with patch("time.time", return_value=1010.0):
                eta = predictor.update_and_predict()
                assert eta is None

    def test_predictor_declining_memory_short_window(self):
        """Test ETA calculation with declining memory over the short-scale window.

        With observation_window=60, the short scale is 60/12=5s.
        Two observations 5s apart will be matched by the short-scale window.
        Short-scale horizon = 5 * (600/60) = 50s.
        """
        predictor = thrash_protect.MemoryExhaustionPredictor(swap_weight=2.0, observation_window=60, horizon=600)

        # available = 4M + 6M * 2 = 16M
        with patch("thrash_protect.read_meminfo", return_value=(4000000, 6000000, 16000000, 8000000)):
            with patch("time.time", return_value=1000.0):
                predictor.update_and_predict()

        # 5 seconds later: available = 3M + 5M * 2 = 13M (declined by 3M in 5s)
        # decline_rate = 3M / 5s = 600000 kB/s
        # eta = 13M / 600000 ≈ 21.67 seconds
        # Short-scale horizon = 50s, so 21.67 < 50 -> triggers
        with patch("thrash_protect.read_meminfo", return_value=(3000000, 5000000, 16000000, 8000000)):
            with patch("time.time", return_value=1005.0):
                eta = predictor.update_and_predict()
                assert eta is not None
                assert abs(eta - 21.67) < 0.1

    def test_predictor_declining_memory_main_window(self):
        """Test ETA calculation using the main (60s) observation window."""
        predictor = thrash_protect.MemoryExhaustionPredictor(swap_weight=2.0, observation_window=60, horizon=600)

        # First observation at t=0
        with patch("thrash_protect.read_meminfo", return_value=(4000000, 6000000, 16000000, 8000000)):
            with patch("time.time", return_value=1000.0):
                predictor.update_and_predict()

        # Fill some intermediate observations (memory declining steadily)
        for t in range(1010, 1060, 10):
            frac = (t - 1000) / 60
            mem = int(4000000 - 1000000 * frac)
            swap = int(6000000 - 500000 * frac)
            with patch("thrash_protect.read_meminfo", return_value=(mem, swap, 16000000, 8000000)):
                with patch("time.time", return_value=float(t)):
                    predictor.update_and_predict()

        # At t=1060 (60s after first): available should trigger main window
        # available at t=1000: 4M + 6M*2 = 16M
        # available at t=1060: 3M + 5.5M*2 = 14M (approx)
        with patch("thrash_protect.read_meminfo", return_value=(3000000, 5500000, 16000000, 8000000)):
            with patch("time.time", return_value=1060.0):
                eta = predictor.update_and_predict()
                # Main window: decline from 16M to 14M over 60s
                # decline_rate = 2M / 60 = 33333 kB/s
                # eta = 14M / 33333 ≈ 420s
                # Main horizon = 600s, so 420 < 600 -> triggers
                assert eta is not None
                assert eta < 600

    def test_predictor_slow_decline_no_trigger(self):
        """Test that a very slow decline doesn't trigger any window.

        A tiny decline over 60s should produce an ETA beyond even the main horizon.
        """
        predictor = thrash_protect.MemoryExhaustionPredictor(swap_weight=2.0, observation_window=60, horizon=600)

        # large available: 8M + 8M*2 = 24M
        with patch("thrash_protect.read_meminfo", return_value=(8000000, 8000000, 16000000, 8000000)):
            with patch("time.time", return_value=1000.0):
                predictor.update_and_predict()

        # 60s later: tiny decline of 10kB total
        # decline_rate = 10 / 60 = 0.167 kB/s
        # eta = ~24M / 0.167 ≈ 144M seconds -> way beyond 600s horizon
        with patch("thrash_protect.read_meminfo", return_value=(7999990, 8000000, 16000000, 8000000)):
            with patch("time.time", return_value=1060.0):
                eta = predictor.update_and_predict()
                assert eta is None

    def test_predictor_swap_weight_ssd_vs_hdd(self):
        """Test that swap_weight affects the prediction.

        Higher swap_weight (HDD) makes swap depletion more alarming.
        With swap nearly depleted, HDD should predict faster exhaustion.
        """
        predictor_ssd = thrash_protect.MemoryExhaustionPredictor(swap_weight=2.0, observation_window=60, horizon=600)
        predictor_hdd = thrash_protect.MemoryExhaustionPredictor(swap_weight=4.0, observation_window=60, horizon=600)

        # Scenario: swap is nearly depleted and declining
        for predictor in [predictor_ssd, predictor_hdd]:
            with patch("thrash_protect.read_meminfo", return_value=(1000000, 500000, 16000000, 8000000)):
                with patch("time.time", return_value=1000.0):
                    predictor.update_and_predict()

        # 5s later: swap dropped from 500k to 250k
        # SSD: 2M -> 1.5M (decline 500k in 5s), eta = 1.5M/100k = 15s
        # HDD: 3M -> 2M (decline 1M in 5s), eta = 2M/200k = 10s
        with patch("thrash_protect.read_meminfo", return_value=(1000000, 250000, 16000000, 8000000)):
            with patch("time.time", return_value=1005.0):
                eta_ssd = predictor_ssd.update_and_predict()
                eta_hdd = predictor_hdd.update_and_predict()

        assert eta_ssd is not None
        assert eta_hdd is not None
        assert eta_hdd < eta_ssd

    def test_predictor_should_freeze_rapid_decline(self):
        """Test should_freeze returns True on rapid decline."""
        predictor = thrash_protect.MemoryExhaustionPredictor(swap_weight=2.0, observation_window=60, horizon=600)

        # First observation
        with patch("thrash_protect.read_meminfo", return_value=(2000000, 1000000, 16000000, 8000000)):
            with patch("time.time", return_value=1000.0):
                predictor.should_freeze()

        # Rapid decline in 5s: available goes from 4M to 1.5M
        # Short window: decline_rate = 2.5M/5s = 500k/s, eta = 1.5M/500k = 3s
        # Short horizon = 50s, so 3 < 50 -> triggers
        with patch("thrash_protect.read_meminfo", return_value=(500000, 500000, 16000000, 8000000)):
            with patch("time.time", return_value=1005.0):
                result = predictor.should_freeze()
                assert result is True

    def test_predictor_should_not_freeze_tiny_decline(self):
        """Test should_freeze returns False when decline is negligible."""
        predictor = thrash_protect.MemoryExhaustionPredictor(swap_weight=2.0, observation_window=60, horizon=600)

        # large available
        with patch("thrash_protect.read_meminfo", return_value=(8000000, 8000000, 16000000, 8000000)):
            with patch("time.time", return_value=1000.0):
                predictor.should_freeze()

        # Tiny decline: 10kB in 5s -> ETA is huge, beyond any horizon
        with patch("thrash_protect.read_meminfo", return_value=(7999990, 8000000, 16000000, 8000000)):
            with patch("time.time", return_value=1005.0):
                result = predictor.should_freeze()
                assert result is False

    def test_predictor_multi_scale_only_short_triggers(self):
        """Test that a rapid short-term decline triggers even without long-term data.

        When the predictor has only been running for a few seconds, only the
        short-scale window has data. A rapid decline should still trigger.
        """
        predictor = thrash_protect.MemoryExhaustionPredictor(swap_weight=2.0, observation_window=60, horizon=600)

        # Two observations 3s apart, sharp decline (rogue process eating RAM)
        with patch("thrash_protect.read_meminfo", return_value=(1000000, 200000, 16000000, 8000000)):
            with patch("time.time", return_value=1000.0):
                predictor.update_and_predict()

        # available: 1M + 200k*2 = 1.4M -> 500k + 100k*2 = 700k in 3s
        # decline = 700k in 3s, rate = 233k/s, eta = 700k/233k = 3s
        # Short window horizon = 50s, 3 < 50 -> triggers
        with patch("thrash_protect.read_meminfo", return_value=(500000, 100000, 16000000, 8000000)):
            with patch("time.time", return_value=1003.0):
                eta = predictor.update_and_predict()
                assert eta is not None
                assert eta < 5  # should be ~3s

    def test_predictor_old_observations_pruned(self):
        """Test that observations older than max_age are pruned."""
        predictor = thrash_protect.MemoryExhaustionPredictor(swap_weight=2.0, observation_window=60, horizon=600)

        # Add observation at t=0
        with patch("thrash_protect.read_meminfo", return_value=(4000000, 6000000, 16000000, 8000000)):
            with patch("time.time", return_value=1000.0):
                predictor.update_and_predict()

        # Add observation at t=100 (well beyond max_age of 90s)
        with patch("thrash_protect.read_meminfo", return_value=(4000000, 6000000, 16000000, 8000000)):
            with patch("time.time", return_value=1100.0):
                predictor.update_and_predict()

        # The t=0 observation should have been pruned
        assert len(predictor._observations) == 1

    def test_predictor_no_false_positive_at_startup(self):
        """Test that observations 0.5s apart don't trigger predictions.

        This is the critical regression test: on startup, the deque only has
        recent observations.  The tolerance check must reject them because
        they're too recent to match either the 60s or 5s observation windows.
        """
        predictor = thrash_protect.MemoryExhaustionPredictor(swap_weight=2.0, observation_window=60, horizon=600)

        # Simulate the first few seconds of startup with declining memory
        # (normal cache/allocation activity)
        with patch("thrash_protect.read_meminfo", return_value=(4000000, 6000000, 16000000, 8000000)):
            with patch("time.time", return_value=1000.0):
                predictor.update_and_predict()

        # 0.5s later - moderate decline
        with patch("thrash_protect.read_meminfo", return_value=(3900000, 5990000, 16000000, 8000000)):
            with patch("time.time", return_value=1000.5):
                eta = predictor.update_and_predict()
                assert eta is None  # Must not trigger!

        # 1.0s later - still declining
        with patch("thrash_protect.read_meminfo", return_value=(3800000, 5980000, 16000000, 8000000)):
            with patch("time.time", return_value=1001.0):
                eta = predictor.update_and_predict()
                assert eta is None  # Must not trigger!

        # 2.0s later - still declining
        with patch("thrash_protect.read_meminfo", return_value=(3600000, 5960000, 16000000, 8000000)):
            with patch("time.time", return_value=1002.0):
                eta = predictor.update_and_predict()
                assert eta is None  # Must not trigger! 2s < 2.5s tolerance

    def test_predictor_low_pct_filters_high_memory(self):
        """Test that low_pct prevents prediction when memory is plentiful."""
        predictor = thrash_protect.MemoryExhaustionPredictor(
            swap_weight=2.0, observation_window=60, horizon=600, low_pct=10.0
        )

        # total = 16M + 8M*2 = 32M, 10% = 3.2M
        # available = 4M + 6M*2 = 16M -> 50% of total, well above 10%
        with patch("thrash_protect.read_meminfo", return_value=(4000000, 6000000, 16000000, 8000000)):
            with patch("time.time", return_value=1000.0):
                predictor.update_and_predict()

        # Declining but still above threshold: available = 3M + 5M*2 = 13M -> 40.6%
        with patch("thrash_protect.read_meminfo", return_value=(3000000, 5000000, 16000000, 8000000)):
            with patch("time.time", return_value=1005.0):
                eta = predictor.update_and_predict()
                assert eta is None

    def test_predictor_low_pct_allows_low_memory(self):
        """Test that prediction works when memory is actually low."""
        predictor = thrash_protect.MemoryExhaustionPredictor(
            swap_weight=2.0, observation_window=60, horizon=600, low_pct=10.0
        )

        # total = 16M + 8M*2 = 32M, 10% = 3.2M
        # available = 500k + 500k*2 = 1.5M -> 4.7% of total, below 10%
        with patch("thrash_protect.read_meminfo", return_value=(500000, 500000, 16000000, 8000000)):
            with patch("time.time", return_value=1000.0):
                predictor.update_and_predict()

        # Still declining and still below threshold
        with patch("thrash_protect.read_meminfo", return_value=(300000, 400000, 16000000, 8000000)):
            with patch("time.time", return_value=1005.0):
                eta = predictor.update_and_predict()
                # available = 300k + 400k*2 = 1.1M, 3.4% < 10%, should predict
                assert eta is not None

    def test_predictor_default_low_pct_fires_when_memory_declining(self):
        """Test that the default low_pct allows prediction when memory is declining.

        With the correct default of 100.0, prediction fires regardless of
        available memory percentage.  With the wrong default of 0.0, avail_pct
        is always >= 0.0, so update_and_predict() always returns None.
        """
        predictor = thrash_protect.MemoryExhaustionPredictor(
            swap_weight=2.0,
            observation_window=60,
            horizon=600,
            low_pct=thrash_protect.get_defaults()["oom_low_pct"],
        )

        # Memory still relatively plentiful (50% available) but declining fast
        with patch("thrash_protect.read_meminfo", return_value=(5000000, 5000000, 16000000, 5000000)):
            with patch("time.time", return_value=1000.0):
                predictor.update_and_predict()

        # Drop hard: only ~6% left and still declining toward zero
        with patch("thrash_protect.read_meminfo", return_value=(500000, 100000, 16000000, 5000000)):
            with patch("time.time", return_value=1005.0):
                eta = predictor.update_and_predict()
                # Default low_pct=100 means "always predict"; should not be None
                assert eta is not None

    def test_oom_config_defaults(self):
        """Test OOM protection config defaults."""
        args = argparse.Namespace(config=None)
        thrash_protect.init_config(args)
        assert thrash_protect.config.oom_protection is True
        assert thrash_protect.config.oom_observation_window == 60
        assert thrash_protect.config.oom_horizon == 600
        assert thrash_protect.config.oom_low_pct == 100.0
        assert thrash_protect.config.oom_swap_weight == 2.0  # default (no HDD detected)
        assert thrash_protect._tp.memory_predictor is not None

    def test_oom_disabled(self):
        """Test that --no-oom-protection disables the predictor."""
        args = argparse.Namespace(config=None, oom_protection=False)
        thrash_protect.init_config(args)
        assert thrash_protect._tp.memory_predictor is None

    def test_oom_swap_weight_hdd(self):
        """Test that HDD storage type sets swap_weight=4.0."""
        with patch("thrash_protect.detect_swap_storage_type", return_value="hdd"):
            args = argparse.Namespace(config=None)
            thrash_protect.init_config(args)
            assert thrash_protect.config.oom_swap_weight == 4.0
            assert thrash_protect._tp.memory_predictor.swap_weight == 4.0

    def test_oom_cli_arguments(self):
        """Test OOM-related CLI arguments."""
        parser = thrash_protect.create_argument_parser()

        args = parser.parse_args(["--no-oom-protection"])
        assert args.oom_protection is False

        args = parser.parse_args(["--oom-observation-window", "30"])
        assert args.oom_observation_window == 30

        args = parser.parse_args(["--oom-horizon", "1800"])
        assert args.oom_horizon == 1800

        args = parser.parse_args(["--oom-swap-weight", "3.0"])
        assert args.oom_swap_weight == 3.0

        args = parser.parse_args(["--oom-low-pct", "15.0"])
        assert args.oom_low_pct == 15.0

    def test_predictor_reset_keeps_observations(self):
        """reset() must not throw away the history the long scales need.

        On 2026-10-25 the deque was cleared after every OOM-driven freeze, so
        with freezes every few seconds the 60 s scale never had a sample.
        """
        predictor = thrash_protect.MemoryExhaustionPredictor(swap_weight=2.0, observation_window=60, horizon=600)

        with patch("thrash_protect.read_meminfo", return_value=(4000000, 6000000, 16000000, 8000000)):
            with patch("time.time", return_value=1000.0):
                predictor.update_and_predict()
        with patch("thrash_protect.read_meminfo", return_value=(3000000, 5000000, 16000000, 8000000)):
            with patch("time.time", return_value=1005.0):
                predictor.update_and_predict()

        assert len(predictor._observations) == 2
        predictor.reset()
        assert len(predictor._observations) == 2

    @staticmethod
    def _feed_slow_decline(predictor, start, end, rate=4000, mem_at_end=1600000):
        """One observation per second, mem_available falling `rate` kB/s and
        reaching `mem_at_end` at `end`; swap exhausted.  Total is 32M, so at
        1.6M the 60 s scale projects 400 s (< 600 s horizon) while the 5 s and
        1 s scales are well beyond their 50 s / 10 s horizons."""
        eta = None
        for t in range(start, end + 1):
            mem = mem_at_end + (end - t) * rate
            with patch("thrash_protect.read_meminfo", return_value=(mem, 0, 16000000, 8000000)):
                with patch("time.time", return_value=float(t)):
                    eta = predictor.update_and_predict()
        return eta

    def test_predictor_long_scale_survives_reset_when_decline_continues(self):
        """A freeze that did not stop the decline must not blind the 60 s scale."""
        predictor = thrash_protect.MemoryExhaustionPredictor(swap_weight=2.0, observation_window=60, horizon=600)
        assert self._feed_slow_decline(predictor, 1000, 1060) is not None
        predictor.reset()
        # Same pace after the freeze: the long-scale projection still stands.
        eta = self._feed_slow_decline(predictor, 1061, 1063, mem_at_end=1600000 - 3 * 4000)
        assert eta is not None
        assert eta < 600

    def test_predictor_long_scale_ignores_pre_freeze_trend_when_freeze_helped(self):
        """If memory stopped falling after the freeze, the pre-freeze trend is
        not representative and must not re-trigger."""
        predictor = thrash_protect.MemoryExhaustionPredictor(swap_weight=2.0, observation_window=60, horizon=600)
        assert self._feed_slow_decline(predictor, 1000, 1060) is not None
        predictor.reset()
        for t in range(1061, 1066):
            with patch("thrash_protect.read_meminfo", return_value=(1600000, 0, 16000000, 8000000)):
                with patch("time.time", return_value=float(t)):
                    assert predictor.update_and_predict() is None

    def test_predictor_long_scale_needs_post_freeze_decline_fast_enough(self):
        """A trickle after the freeze, far slower than before it, is judged by
        the post-freeze rate rather than the steeper pre-freeze one."""
        predictor = thrash_protect.MemoryExhaustionPredictor(swap_weight=2.0, observation_window=60, horizon=600)
        assert self._feed_slow_decline(predictor, 1000, 1060) is not None
        predictor.reset()
        # 100 kB/s after the freeze: 1.6M / 100 = 16000 s, beyond any horizon.
        assert self._feed_slow_decline(predictor, 1061, 1065, rate=100, mem_at_end=1600000 - 500) is None

    def test_predictor_reset_stops_prediction(self):
        """After reset, predictor must not re-trigger on stale trends."""
        predictor = thrash_protect.MemoryExhaustionPredictor(swap_weight=2.0, observation_window=60, horizon=600)

        # Build up a declining trend that triggers OOM prediction
        with patch("thrash_protect.read_meminfo", return_value=(2000000, 1000000, 16000000, 8000000)):
            with patch("time.time", return_value=1000.0):
                predictor.update_and_predict()
        with patch("thrash_protect.read_meminfo", return_value=(500000, 500000, 16000000, 8000000)):
            with patch("time.time", return_value=1005.0):
                assert predictor.should_freeze() is True

        # Reset (simulating post-freeze reset)
        predictor.reset()

        # Next observation should NOT trigger — only 1 data point
        with patch("thrash_protect.read_meminfo", return_value=(500000, 500000, 16000000, 8000000)):
            with patch("time.time", return_value=1005.5):
                assert predictor.should_freeze() is False

    def test_predictor_rapid_scale_detects_catastrophic_decline(self):
        """The 1/60 scale (~1s window, ~10s horizon) detects very rapid memory loss.

        After a reset, this is the first scale to have matching observations,
        giving fast feedback on whether a freeze helped.
        """
        predictor = thrash_protect.MemoryExhaustionPredictor(swap_weight=2.0, observation_window=60, horizon=600)

        # Simulate post-reset: first observation
        with patch("thrash_protect.read_meminfo", return_value=(500000, 200000, 16000000, 8000000)):
            with patch("time.time", return_value=1000.0):
                predictor.update_and_predict()

        # 1s later: catastrophic decline, available going from 900k to 200k
        # decline_rate = 700k/s, eta = 200k / 700k = 0.29s
        # 1/60 scale horizon = 10s, 0.29 < 10 → triggers
        with patch("thrash_protect.read_meminfo", return_value=(100000, 50000, 16000000, 8000000)):
            with patch("time.time", return_value=1001.0):
                eta = predictor.update_and_predict()
                assert eta is not None
                assert eta < 1  # sub-second ETA = emergency

    def test_predictor_rapid_scale_no_false_positive(self):
        """The 1/60 scale should NOT trigger on moderate memory fluctuations.

        A moderate decline over 1s projects ETA well beyond the 10s horizon.
        """
        predictor = thrash_protect.MemoryExhaustionPredictor(swap_weight=2.0, observation_window=60, horizon=600)

        # available = 4M + 6M*2 = 16M
        with patch("thrash_protect.read_meminfo", return_value=(4000000, 6000000, 16000000, 8000000)):
            with patch("time.time", return_value=1000.0):
                predictor.update_and_predict()

        # 1s later: small decline of 100kB → eta = 15.9M / 100k = 159s >> 10s
        with patch("thrash_protect.read_meminfo", return_value=(3950000, 5975000, 16000000, 8000000)):
            with patch("time.time", return_value=1001.0):
                eta = predictor.update_and_predict()
                assert eta is None

    def test_predictor_reset_then_stable_no_trigger(self):
        """After reset, stable memory should not trigger any scale."""
        predictor = thrash_protect.MemoryExhaustionPredictor(swap_weight=2.0, observation_window=60, horizon=600)

        # Build trend, trigger, reset
        with patch("thrash_protect.read_meminfo", return_value=(2000000, 1000000, 16000000, 8000000)):
            with patch("time.time", return_value=1000.0):
                predictor.update_and_predict()
        with patch("thrash_protect.read_meminfo", return_value=(500000, 500000, 16000000, 8000000)):
            with patch("time.time", return_value=1005.0):
                assert predictor.should_freeze() is True
        predictor.reset()

        # Post-freeze: memory stabilized (freeze helped)
        with patch("thrash_protect.read_meminfo", return_value=(500000, 500000, 16000000, 8000000)):
            with patch("time.time", return_value=1006.0):
                predictor.update_and_predict()
        with patch("thrash_protect.read_meminfo", return_value=(500000, 500000, 16000000, 8000000)):
            with patch("time.time", return_value=1007.0):
                assert predictor.should_freeze() is False


class TestOOMFloor:
    """The absolute floor: act on a box parked at the edge with no trend.

    Totals are 16M RAM + 8M swap at weight 2, so weighted total is 32M.
    """

    @staticmethod
    def _check(predictor, meminfo, t=1000.0, **kwargs):
        with patch("thrash_protect.read_meminfo", return_value=meminfo):
            with patch("time.time", return_value=t):
                return predictor.should_freeze(**kwargs)

    def _flat(self, predictor, meminfo, **kwargs):
        """Two identical readings a second apart: no trend at all."""
        self._check(predictor, meminfo, t=1000.0)
        return self._check(predictor, meminfo, t=1001.0, **kwargs)

    def test_floor_off_unless_passed_to_the_predictor(self):
        """The class itself has no floor; the configured default (5) is
        passed in by init_config() - see test_floor_config_defaults_and_wiring."""
        predictor = thrash_protect.MemoryExhaustionPredictor(swap_weight=2.0)
        # 3% weighted available, swap exhausted, flat - the 2026-10-25 shape.
        assert self._flat(predictor, (960000, 0, 16000000, 8000000)) is False

    def test_floor_pct_triggers_without_trend(self, caplog):
        predictor = thrash_protect.MemoryExhaustionPredictor(swap_weight=2.0, floor_pct=5.0)
        with caplog.at_level(logging.INFO):
            assert self._flat(predictor, (960000, 0, 16000000, 8000000)) is True
        messages = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
        assert any("floor" in m for m in messages), messages
        assert not any("predicted" in m for m in messages), messages

    def test_floor_pct_quiet_above_floor(self):
        predictor = thrash_protect.MemoryExhaustionPredictor(swap_weight=2.0, floor_pct=5.0)
        # 2M + 0 = 2M of 32M = 6.25%
        assert self._flat(predictor, (2000000, 0, 16000000, 8000000)) is False

    def test_floor_pct_counts_weighted_swap(self):
        predictor = thrash_protect.MemoryExhaustionPredictor(swap_weight=2.0, floor_pct=5.0)
        # 0.5M RAM but 4M swap free: 0.5M + 8M = 26% weighted
        assert self._flat(predictor, (500000, 4000000, 16000000, 8000000)) is False

    def test_floor_mem_pct_triggers_when_swap_exhausted(self, caplog):
        predictor = thrash_protect.MemoryExhaustionPredictor(swap_weight=2.0, floor_mem_pct=5.0)
        with caplog.at_level(logging.INFO):
            # 0.6M of 16M RAM = 3.75%, swap gone
            assert self._flat(predictor, (600000, 0, 16000000, 8000000)) is True
        assert any("floor" in r.getMessage() for r in caplog.records)

    def test_floor_mem_pct_quiet_while_swap_left(self):
        predictor = thrash_protect.MemoryExhaustionPredictor(swap_weight=2.0, floor_mem_pct=5.0)
        assert self._flat(predictor, (600000, 2000000, 16000000, 8000000)) is False

    def test_floor_mem_pct_without_swap(self):
        """No swap at all counts as swap exhausted."""
        predictor = thrash_protect.MemoryExhaustionPredictor(swap_weight=2.0, floor_mem_pct=5.0)
        assert self._flat(predictor, (600000, 0, 16000000, 0)) is True

    def test_floor_applies_from_the_first_reading(self):
        """The predictor needs two observations; the floor needs one."""
        predictor = thrash_protect.MemoryExhaustionPredictor(swap_weight=2.0, floor_pct=5.0)
        assert self._check(predictor, (960000, 0, 16000000, 8000000)) is True

    def test_floor_ignores_low_pct_gate(self):
        """low_pct gates the prediction only, not the floor."""
        predictor = thrash_protect.MemoryExhaustionPredictor(swap_weight=2.0, low_pct=1.0, floor_pct=5.0)
        assert self._flat(predictor, (960000, 0, 16000000, 8000000)) is True

    def test_floor_suppressed_when_not_allowed(self):
        predictor = thrash_protect.MemoryExhaustionPredictor(swap_weight=2.0, floor_pct=5.0)
        assert self._flat(predictor, (960000, 0, 16000000, 8000000), allow_floor=False) is False

    def test_floor_config_defaults_and_wiring(self):
        thrash_protect.init_config(argparse.Namespace(config=None))
        assert thrash_protect.config.oom_floor_pct == 5.0
        assert thrash_protect.config.oom_floor_mem_pct == 0.0
        thrash_protect.init_config(argparse.Namespace(config=None, oom_floor_pct=5.0, oom_floor_mem_pct=4.0))
        assert thrash_protect._tp.memory_predictor.floor_pct == 5.0
        assert thrash_protect._tp.memory_predictor.floor_mem_pct == 4.0

    def test_floor_cli_arguments(self):
        parser = thrash_protect.create_argument_parser()
        args = parser.parse_args(["--oom-floor-pct", "5", "--oom-floor-mem-pct", "3.5"])
        assert args.oom_floor_pct == 5.0
        assert args.oom_floor_mem_pct == 3.5

    def test_floor_fires_on_the_incident_numbers(self):
        """2026-10-25: 32 GB RAM, 13 GB swap at weight 2, swap gone and 2 GB
        available - 3.4% of the weighted total, 6.2% of RAM."""
        predictor = thrash_protect.MemoryExhaustionPredictor(swap_weight=2.0, floor_pct=5.0)
        assert self._flat(predictor, (2000000, 0, 32178176, 13631484)) is True

    def test_floor_quiet_with_ram_comfortably_free_on_big_swap(self):
        """8 GB RAM and 16 GB HDD swap at weight 4: 5% of the weighted total is
        3.6 GB, 45% of RAM.  3 GB free RAM with swap full is not an emergency."""
        predictor = thrash_protect.MemoryExhaustionPredictor(swap_weight=4.0, floor_pct=5.0)
        assert self._flat(predictor, (3000000, 0, 8000000, 16000000)) is False

    def test_floor_logged_once_per_episode(self, caplog):
        predictor = thrash_protect.MemoryExhaustionPredictor(swap_weight=2.0, floor_pct=5.0)
        low, ok = (960000, 0, 16000000, 8000000), (4000000, 0, 16000000, 8000000)
        with caplog.at_level(logging.INFO):
            for t, reading in enumerate([low, low, low, ok, low]):
                self._check(predictor, reading, t=1000.0 + t * 100)
        floor_lines = [r for r in caplog.records if r.levelno == logging.INFO and "floor reached" in r.getMessage()]
        assert len(floor_lines) == 2, [r.getMessage() for r in floor_lines]

    def test_should_freeze_reports_which_trigger(self):
        predictor = thrash_protect.MemoryExhaustionPredictor(swap_weight=2.0, floor_pct=5.0)
        assert self._flat(predictor, (960000, 0, 16000000, 8000000)) is True
        assert predictor.last_trigger == "floor"
        assert predictor.floor_active is True
        assert self._check(predictor, (4000000, 0, 16000000, 8000000), t=1300.0) is False
        assert predictor.last_trigger is None
        assert predictor.floor_active is False

    def test_floor_active_tracked_while_not_allowed(self):
        """The episode state follows the readings even under a hold."""
        predictor = thrash_protect.MemoryExhaustionPredictor(swap_weight=2.0, floor_pct=5.0)
        assert self._flat(predictor, (960000, 0, 16000000, 8000000), allow_floor=False) is False
        assert predictor.floor_active is True

    def test_floor_max_frozen_config(self):
        thrash_protect.init_config(argparse.Namespace(config=None))
        assert thrash_protect.config.oom_floor_max_frozen == 3
        args = thrash_protect.create_argument_parser().parse_args(["--oom-floor-max-frozen", "5"])
        assert args.oom_floor_max_frozen == 5
        with patch.dict(os.environ, {"THRASH_PROTECT_OOM_FLOOR_MAX_FROZEN": "2"}):
            thrash_protect.init_config(argparse.Namespace(config=None))
        assert thrash_protect.config.oom_floor_max_frozen == 2

    def test_floor_env_variables(self):
        env = {"THRASH_PROTECT_OOM_FLOOR_PCT": "5", "THRASH_PROTECT_OOM_FLOOR_MEM_PCT": "2.5"}
        with patch.dict(os.environ, env):
            thrash_protect.init_config(argparse.Namespace(config=None))
        assert thrash_protect.config.oom_floor_pct == 5.0
        assert thrash_protect.config.oom_floor_mem_pct == 2.5


class TestCgroupFreezeBugFixes:
    """Tests for cgroup freeze bug fixes: self-freeze prevention,
    unfreeze failure handling, and cgroup persistence/recovery."""

    @patch("thrash_protect.freeze_cgroup", return_value=True)
    @patch("thrash_protect.should_use_cgroup_freeze")
    @patch("thrash_protect.get_own_cgroup_path")
    @patch("thrash_protect.kill")
    @patch("thrash_protect.open")
    @patch("thrash_protect.unlink")
    def test_self_freeze_prevention(self, unlink, mock_open, kill, mock_own_cgroup, mock_should_use, mock_freeze):
        """Freezing a cgroup that contains thrash-protect itself should
        fall back to SIGSTOP instead of freezing the cgroup."""
        own_cgroup = "/sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/tmux-spawn-abc.scope"
        mock_should_use.return_value = own_cgroup
        mock_own_cgroup.return_value = own_cgroup

        result = thrash_protect.freeze_something((100,))

        # freeze_cgroup should NOT have been called (self-freeze avoided)
        mock_freeze.assert_not_called()
        # SIGSTOP should have been used instead
        kill.assert_any_call(100, signal.SIGSTOP)
        assert result == (100,)

    @patch("thrash_protect.freeze_cgroup", return_value=True)
    @patch("thrash_protect.should_use_cgroup_freeze")
    @patch("thrash_protect.get_own_cgroup_path")
    @patch("thrash_protect.open")
    @patch("thrash_protect.unlink")
    def test_different_cgroup_still_freezes(self, unlink, mock_open, mock_own_cgroup, mock_should_use, mock_freeze):
        """When the target cgroup is different from our own, cgroup freeze should proceed."""
        own_cgroup = "/sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/tmux-spawn-own.scope"
        target_cgroup = "/sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/tmux-spawn-other.scope"
        mock_should_use.return_value = target_cgroup
        mock_own_cgroup.return_value = own_cgroup

        result = thrash_protect.freeze_something((200,))

        # freeze_cgroup should have been called with the target cgroup
        mock_freeze.assert_called_once_with(target_cgroup)
        assert result == (200,)

    @patch("thrash_protect.os.path.isdir", return_value=True)
    @patch("thrash_protect.unfreeze_cgroup", return_value=False)
    @patch("thrash_protect.open")
    @patch("thrash_protect.unlink")
    def test_unfreeze_cgroup_failure_reinserts(self, unlink, mock_open, mock_unfreeze, _isdir):
        """When unfreeze_cgroup fails, the item should be re-inserted into frozen_items."""
        cgroup_path = "/sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/tmux-spawn-abc.scope"
        thrash_protect._tp.frozen_items = [("cgroup", cgroup_path, (100,))]
        thrash_protect._tp.frozen_cgroup_paths.add(cgroup_path)

        result = thrash_protect.unfreeze_something()

        # Should return None (failure)
        assert result is None
        # Item should still be in frozen_items
        assert len(thrash_protect._tp.frozen_items) == 1
        assert thrash_protect._tp.frozen_items[0][1] == cgroup_path
        # num_unfreezes should NOT have been incremented
        assert thrash_protect._tp.num_unfreezes == 0
        # cgroup_path should still be in frozen_cgroup_paths
        assert cgroup_path in thrash_protect._tp.frozen_cgroup_paths

    @patch("thrash_protect.unfreeze_cgroup", return_value=False)
    @patch("thrash_protect.open")
    @patch("thrash_protect.unlink")
    def test_unfreeze_vanished_cgroup_drops_item(self, unlink, mock_open, mock_unfreeze):
        """A cgroup that no longer exists has no processes left to resume.
        Re-inserting it retried every tick and blocked every other unfreeze."""
        gone = "/sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/gone.invalid.scope"
        thrash_protect._tp.frozen_items = [("cgroup", gone, (100,)), ("sigstop", (200,))]
        thrash_protect._tp.frozen_cgroup_paths.add(gone)

        result = thrash_protect.unfreeze_something()

        assert result == [100]
        assert thrash_protect._tp.frozen_items == [("sigstop", (200,))]
        assert gone not in thrash_protect._tp.frozen_cgroup_paths

    @patch("thrash_protect.unfreeze_cgroup", return_value=True)
    @patch("thrash_protect.open")
    @patch("thrash_protect.unlink")
    def test_unfreeze_cgroup_success_removes(self, unlink, mock_open, mock_unfreeze):
        """When unfreeze_cgroup succeeds, the item should be removed from frozen_items."""
        cgroup_path = "/sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/tmux-spawn-abc.scope"
        thrash_protect._tp.frozen_items = [("cgroup", cgroup_path, (100,))]
        thrash_protect._tp.frozen_cgroup_paths.add(cgroup_path)

        result = thrash_protect.unfreeze_something()

        # Should return the unfrozen pids
        assert result == [100]
        # Item should be removed from frozen_items
        assert len(thrash_protect._tp.frozen_items) == 0
        # num_unfreezes should have been incremented
        assert thrash_protect._tp.num_unfreezes == 1
        # cgroup_path should be removed from frozen_cgroup_paths
        assert cgroup_path not in thrash_protect._tp.frozen_cgroup_paths

    @patch("thrash_protect.unfreeze_cgroup")
    @patch("thrash_protect.kill")
    def test_unfreeze_from_tmpfile_with_cgroups(self, kill, mock_unfreeze):
        """Test that unfreeze_from_tmpfile handles both PID file and cgroup file."""
        files = {
            thrash_protect.FROZEN_PID_FILE: b"1234 2345\n",
            thrash_protect.FROZEN_CGROUP_FILE: b"/sys/fs/cgroup/path1\n/sys/fs/cgroup/path2\n",
        }
        with patch("thrash_protect.open", new=FileMockup(files).open):
            thrash_protect.unfreeze_from_tmpfile()

        # Should SIGCONT the PIDs
        assert ((1234, signal.SIGCONT),) in kill.call_args_list
        assert ((2345, signal.SIGCONT),) in kill.call_args_list
        # Should unfreeze the cgroups
        mock_unfreeze.assert_any_call("/sys/fs/cgroup/path1")
        mock_unfreeze.assert_any_call("/sys/fs/cgroup/path2")
        assert mock_unfreeze.call_count == 2

    @patch("thrash_protect.unfreeze_cgroup")
    @patch("thrash_protect.kill")
    def test_unfreeze_from_tmpfile_no_cgroup_file(self, kill, mock_unfreeze):
        """Test backward compatibility: only PID file, no cgroup file."""
        files = {
            thrash_protect.FROZEN_PID_FILE: b"1234 2345\n",
        }
        with patch("thrash_protect.open", new=FileMockup(files).open):
            thrash_protect.unfreeze_from_tmpfile()

        # Should SIGCONT the PIDs
        assert ((1234, signal.SIGCONT),) in kill.call_args_list
        assert ((2345, signal.SIGCONT),) in kill.call_args_list
        # Should NOT call unfreeze_cgroup (no cgroup file)
        mock_unfreeze.assert_not_called()

    @patch("thrash_protect.kill")
    def test_unfreeze_from_tmpfile_goes_on_after_an_error(self, kill, caplog):
        """A pid that may not be signalled must not stop the rest from being
        resumed, or every restart by systemd would end at the same pid.
        """

        def deny_400(pid, sig):
            if pid == 400:
                raise PermissionError(1, "Operation not permitted")

        kill.side_effect = deny_400
        files = {thrash_protect.FROZEN_PID_FILE: b"400 100\n"}
        with patch("thrash_protect.open", new=FileMockup(files).open):
            thrash_protect.unfreeze_from_tmpfile()
        assert [call.args for call in kill.call_args_list] == [(400, signal.SIGCONT), (100, signal.SIGCONT)]
        assert "failed to resume pid 400" in caplog.text

    @patch("thrash_protect.kill")
    def test_unfreeze_from_tmpfile_stale_pids(self, kill):
        """Test that stale PIDs (from reboot) don't crash unfreeze_from_tmpfile."""
        kill.side_effect = ProcessLookupError("No such process")
        files = {
            thrash_protect.FROZEN_PID_FILE: b"99999 99998\n",
        }
        with patch("thrash_protect.open", new=FileMockup(files).open):
            # Should not raise
            thrash_protect.unfreeze_from_tmpfile()

    @patch("thrash_protect.open")
    @patch("thrash_protect.unlink")
    @patch("thrash_protect.kill")
    def test_update_frozen_pid_file_writes_cgroup_file(self, kill, unlink, mock_open):
        """Test that _update_frozen_pid_file also writes the cgroup file."""
        cgroup_path = "/sys/fs/cgroup/user.slice/test.scope"
        thrash_protect._tp.frozen_cgroup_paths.add(cgroup_path)

        thrash_protect._update_frozen_pid_file([(100,)])

        # Should have opened both files for writing
        mock_open.assert_any_call(thrash_protect.FROZEN_PID_FILE, "w")
        mock_open.assert_any_call(thrash_protect.FROZEN_CGROUP_FILE, "w")


class TestConfigurablePaths:
    """The log and state files can be moved: https://github.com/tobixen/thrash-protect/issues/26"""

    @pytest.fixture
    def paths(self, tmp_path):
        log, state = tmp_path / "tp.log", tmp_path / "frozen"
        with (
            patch.object(thrash_protect.config, "log_file", str(log)),
            patch.object(thrash_protect.config, "state_file", str(state)),
        ):
            yield log, state, tmp_path / "frozen.cgroups"
        thrash_protect._tp.frozen_cgroup_paths.clear()

    def _load(self, argv=(), **env):
        with patch.dict(os.environ, env), patch("thrash_protect.load_from_file", return_value={}):
            args = thrash_protect.create_argument_parser().parse_args(list(argv))
            return thrash_protect.load_config(args)[0]

    def test_defaults(self):
        cfg = self._load()
        assert cfg["log_file"] == "/var/log/thrash-protect.log"
        assert cfg["state_file"] == "/tmp/thrash-protect-frozen-pid-list"

    def test_from_environment_and_options(self):
        env = {"THRASH_PROTECT_LOG_FILE": "/x/log", "THRASH_PROTECT_STATE_FILE": "/x/state"}
        cfg = self._load(**env)
        assert (cfg["log_file"], cfg["state_file"]) == ("/x/log", "/x/state")
        cfg = self._load(["--log-file", "/y/log", "--state-file", "/y/state"], **env)
        assert (cfg["log_file"], cfg["state_file"]) == ("/y/log", "/y/state")

    def test_from_config_file(self):
        cfg = thrash_protect.normalize_file_config({"log-file": "/x/log", "state_file": "/x/state"})
        assert cfg == {"log_file": "/x/log", "state_file": "/x/state"}

    @pytest.mark.parametrize("value", ["", " ", "frozen", "./frozen"])
    def test_an_empty_or_relative_path_is_ignored(self, value):
        """An empty value in a service file must not leave the daemon without a state file."""
        cfg = self._load(THRASH_PROTECT_LOG_FILE=value, THRASH_PROTECT_STATE_FILE=value)
        assert cfg["log_file"] == "/var/log/thrash-protect.log"
        assert cfg["state_file"] == "/tmp/thrash-protect-frozen-pid-list"

    @pytest.mark.parametrize("value", [None, "", "frozen"])
    def test_no_usable_path_in_the_config_file(self, value):
        """`state_file:` without a value is None in YAML."""
        assert thrash_protect.normalize_file_config({"state_file": value}) == {}

    @pytest.mark.parametrize("option", ["--log-file", "--state-file"])
    @pytest.mark.parametrize("value", ["", "frozen"])
    def test_an_empty_or_relative_path_is_refused_on_the_command_line(self, option, value, capsys):
        with pytest.raises(SystemExit):
            thrash_protect.create_argument_parser().parse_args([option, value])
        assert "absolute" in capsys.readouterr().err

    @pytest.mark.parametrize("option", ["--log-file", "--state-file"])
    @pytest.mark.parametrize("path", ["{tmp}/nosuch/file", "{tmp}"])
    def test_an_unusable_path_stops_the_start(self, option, path, tmp_path):
        """Otherwise the daemon dies at the first freeze, in the middle of the emergency."""
        paths = {"--log-file": str(tmp_path / "log"), "--state-file": str(tmp_path / "state")}
        paths[option] = path.format(tmp=tmp_path)
        with (
            patch("sys.argv", ["thrash-protect"]),
            patch("thrash_protect.init_config"),
            patch("thrash_protect.setup_logging"),
            patch.object(thrash_protect.config, "log_file", paths["--log-file"]),
            patch.object(thrash_protect.config, "state_file", paths["--state-file"]),
            patch("thrash_protect.unfreeze_from_tmpfile") as recover,
            patch("thrash_protect.thrash_protect") as run,
            patch("thrash_protect.cleanup"),
            pytest.raises(SystemExit, match=str(tmp_path)) as e,
        ):
            thrash_protect.main()
        assert option in str(e.value)
        recover.assert_not_called()
        run.assert_not_called()

    def test_the_cgroup_list_never_is_the_state_file(self):
        for state, cgroups in [
            ("/tmp/thrash-protect-frozen-pid-list", "/tmp/thrash-protect-frozen-cgroup-list"),
            ("/x/thrash-protect-frozen-cgroup-list", "/x/thrash-protect-frozen-cgroup-list.cgroups"),
            ("/x/one", "/x/one.cgroups"),
            ("/x/two", "/x/two.cgroups"),
        ]:
            with patch.object(thrash_protect.config, "state_file", state):
                assert thrash_protect.cgroup_state_file() == cgroups

    def test_files_are_written_and_removed_there(self, paths):
        log, state, cgroups = paths
        thrash_protect._tp.frozen_cgroup_paths.add("/sys/fs/cgroup/a")
        thrash_protect._write_log_entry("frozen", 100, False, [(100,)])
        thrash_protect._update_frozen_pid_file([(100,)])
        assert "frozen pid 100" in log.read_text()
        assert state.read_text() == "100\n"
        assert cgroups.read_text() == "/sys/fs/cgroup/a\n"
        thrash_protect._tp.frozen_cgroup_paths.clear()
        thrash_protect._update_frozen_pid_file([])
        assert not state.exists()
        assert not cgroups.exists()

    @patch("thrash_protect.unfreeze_cgroup")
    @patch("thrash_protect.kill")
    def test_recovery_reads_them_from_there(self, kill, unfreeze_cgroup, paths):
        _, state, cgroups = paths
        state.write_text("1234\n")
        cgroups.write_text("/sys/fs/cgroup/a\n")
        thrash_protect.unfreeze_from_tmpfile()
        kill.assert_called_once_with(1234, signal.SIGCONT)
        unfreeze_cgroup.assert_called_once_with("/sys/fs/cgroup/a")

    def test_cleanup_removes_them_there(self, paths):
        _, state, cgroups = paths
        state.write_text("1234\n")
        cgroups.write_text("/sys/fs/cgroup/a\n")
        thrash_protect.ThrashProtectState().cleanup()
        assert not state.exists()
        assert not cgroups.exists()

    def test_cleanup_keeps_listing_what_it_could_not_resume(self, paths, tmp_path):
        """The next start tries again.  A process or cgroup that is gone needs no resuming."""
        _, state, cgroups = paths
        stuck = tmp_path / "stuck"
        stuck.mkdir()
        gone = tmp_path / "gone"
        thrash_protect._tp.frozen_items = [
            ("sigstop", (10, 20, 30)),
            ("cgroup", str(stuck), (40,)),
            ("cgroup", str(gone), (50,)),
            ("sigstop", (60,)),
        ]
        thrash_protect._tp.frozen_cgroup_paths.update([str(stuck), str(gone)])
        state.write_text("10 20 30 40 50 60\n")
        cgroups.write_text(f"{stuck}\n{gone}\n")

        def fail(pid, sig):
            if pid in (20, 30):
                raise PermissionError if pid == 20 else ProcessLookupError

        with (
            patch("thrash_protect.kill", side_effect=fail) as kill,
            patch("thrash_protect.unfreeze_cgroup", return_value=False),
        ):
            thrash_protect.cleanup()
        assert [c.args[0] for c in kill.call_args_list] == [30, 20, 10, 60]
        assert state.read_text() == "20 40\n"
        assert cgroups.read_text() == f"{stuck}\n"

    def _extra(self, script):
        path = Path(__file__).parent.parent / "extras" / f"{script}.py"
        spec = importlib.util.spec_from_file_location("extra", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    @pytest.mark.parametrize("script", ["waybar-thrash-protect", "sway-frozen-indicator"])
    def test_the_extras_follow_the_state_file(self, script, monkeypatch):
        monkeypatch.delenv("THRASH_PROTECT_STATE_FILE", raising=False)
        assert self._extra(script).FROZEN_PID_FILE == "/tmp/thrash-protect-frozen-pid-list"
        monkeypatch.setenv("THRASH_PROTECT_STATE_FILE", "frozen")  # the daemon ignores it too
        assert self._extra(script).FROZEN_PID_FILE == "/tmp/thrash-protect-frozen-pid-list"
        monkeypatch.setenv("THRASH_PROTECT_STATE_FILE", "/run/tp/frozen")
        module = self._extra(script)
        assert module.FROZEN_PID_FILE == "/run/tp/frozen"
        if script.startswith("waybar"):
            assert (module.WATCH_DIR, module.WATCH_FILENAME) == ("/run/tp", "frozen")

    def test_waybar_waits_for_the_directory(self, monkeypatch, tmp_path):
        state = tmp_path / "later" / "frozen"
        monkeypatch.setenv("THRASH_PROTECT_STATE_FILE", str(state))
        module = self._extra("waybar-thrash-protect")
        monkeypatch.setattr(module, "OUTPUT_INTERVAL", 0.01)
        monkeypatch.setattr(module, "get_process_name", lambda pid: "hog")
        monkeypatch.setattr(module.signal, "signal", lambda *_: None)
        lines = []

        def output(text="", tooltip="", css_class=""):
            lines.append(css_class)
            if len(lines) == 2:
                state.parent.mkdir()
            elif len(lines) == 4:
                state.write_text("1234\n")
                state.unlink()  # so brief that only the watch sees it
            elif len(lines) == 6:
                raise KeyboardInterrupt

        monkeypatch.setattr(module, "output", output)
        with pytest.raises(KeyboardInterrupt):
            module.main()
        assert lines[:4] == [""] * 4
        assert lines[5] == "recent"


class TestFreezeBlacklist:
    """Tests for the FreezeBlacklist repeat-offender tracking."""

    def test_add_and_is_blacklisted(self):
        bl = thrash_protect.FreezeBlacklist()
        pids = (100, 101)
        assert not bl.is_blacklisted(pids)
        bl.add(pids)
        assert bl.is_blacklisted(pids)

    def test_add_escalates_skip_count(self):
        """Re-adding escalates rather than merely refreshing.

        See TestBlacklistEscalation for the reasoning; this test only guards
        that a re-offence never comes out *worse* off than the first offence.
        """
        bl = thrash_protect.FreezeBlacklist(max_skip_count=3)
        pids = (100,)
        bl.add(pids)
        # Consume some skips
        bl.should_skip_unfreeze(pids)
        bl.should_skip_unfreeze(pids)
        assert bl.entries[pids].skip_remaining == 1
        # Re-add escalates the allowance instead of resetting it to the base
        bl.add(pids)
        assert bl.entries[pids].skip_remaining == 6

    def test_should_skip_unfreeze_decrements(self):
        bl = thrash_protect.FreezeBlacklist(max_skip_count=3)
        pids = (200,)
        bl.add(pids)
        assert bl.should_skip_unfreeze(pids)
        assert bl.entries[pids].skip_remaining == 2
        assert bl.should_skip_unfreeze(pids)
        assert bl.entries[pids].skip_remaining == 1
        assert bl.should_skip_unfreeze(pids)
        assert bl.entries[pids].skip_remaining == 0

    def test_should_skip_unfreeze_returns_false_at_zero(self):
        bl = thrash_protect.FreezeBlacklist(max_skip_count=1)
        pids = (300,)
        bl.add(pids)
        assert bl.should_skip_unfreeze(pids)  # skip_remaining: 1 -> 0
        assert not bl.should_skip_unfreeze(pids)  # 0, no skip

    def test_expire_removes_old_entries(self):
        bl = thrash_protect.FreezeBlacklist(expiry_time=10.0)
        pids = (400,)
        bl.add(pids)
        # Backdate the entry
        bl.entries[pids].last_refreshed = time.time() - 20.0
        bl.expire()
        assert not bl.is_blacklisted(pids)

    def test_expire_keeps_recent_entries(self):
        bl = thrash_protect.FreezeBlacklist(expiry_time=60.0)
        pids = (500,)
        bl.add(pids)
        bl.expire()
        assert bl.is_blacklisted(pids)

    def test_not_blacklisted_returns_false(self):
        bl = thrash_protect.FreezeBlacklist()
        assert not bl.is_blacklisted((999,))
        assert not bl.should_skip_unfreeze((999,))

    def test_clear(self):
        bl = thrash_protect.FreezeBlacklist()
        bl.add((1,))
        bl.add((2,))
        bl.clear()
        assert not bl.is_blacklisted((1,))
        assert not bl.is_blacklisted((2,))
        assert len(bl.entries) == 0


class TestBlacklistProcessSelector:
    """Tests for BlacklistProcessSelector."""

    def test_scan_finds_blacklisted_unfrozen_process(self):
        """Returns blacklisted PID if alive and not frozen."""
        bl = thrash_protect.FreezeBlacklist()
        pids = (100,)
        bl.add(pids)
        selector = thrash_protect.BlacklistProcessSelector(bl)
        stat = thrash_protect.ProcessSelector.procstat(cmd="cat", state="S", majflt=0, ppid=1)
        with patch.object(selector, "readStat", return_value=stat):
            result = selector.scan()
        assert result == pids

    def test_scan_skips_frozen_process(self):
        """Doesn't return already-frozen PID."""
        bl = thrash_protect.FreezeBlacklist()
        pids = (100,)
        bl.add(pids)
        selector = thrash_protect.BlacklistProcessSelector(bl)
        stat = thrash_protect.ProcessSelector.procstat(cmd="cat", state="T", majflt=0, ppid=1)
        with patch.object(selector, "readStat", return_value=stat):
            result = selector.scan()
        assert result is None

    def test_scan_skips_exited_process(self):
        """Doesn't return dead PID."""
        bl = thrash_protect.FreezeBlacklist()
        bl.add((100,))
        selector = thrash_protect.BlacklistProcessSelector(bl)
        with patch.object(selector, "readStat", return_value=None):
            result = selector.scan()
        assert result is None

    def test_scan_returns_none_when_empty(self):
        """No blacklist entries -> None."""
        bl = thrash_protect.FreezeBlacklist()
        selector = thrash_protect.BlacklistProcessSelector(bl)
        result = selector.scan()
        assert result is None


class TestBlacklistUnfreeze:
    """Tests for blacklist-aware unfreeze logic."""

    @patch("thrash_protect.kill")
    @patch("thrash_protect.open", new=FileMockup().open)
    @patch("thrash_protect.unlink")
    def test_unfreeze_skips_blacklisted_item(self, unlink, kill):
        """Blacklisted item is put back, non-blacklisted item is unfrozen."""
        # Freeze two processes
        thrash_protect.freeze_something((100,))
        thrash_protect.freeze_something((200,))
        kill.reset_mock()

        # Blacklist process 200 (the last one, which would be popped first with LIFO)
        thrash_protect._tp.freeze_blacklist.add((200,))

        # Unfreeze should skip 200 and unfreeze 100 instead
        result = thrash_protect.unfreeze_something()
        assert result == [100]

        # 200 should still be in frozen_items
        frozen_pids = thrash_protect.get_all_frozen_pids()
        assert (200,) in frozen_pids

    @patch("thrash_protect.kill")
    @patch("thrash_protect.open", new=FileMockup().open)
    @patch("thrash_protect.unlink")
    def test_unfreeze_eventually_unfreezes_blacklisted(self, unlink, kill):
        """After skip budget spent, blacklisted item is unfrozen."""
        thrash_protect.freeze_something((100,))
        kill.reset_mock()

        # Blacklist with skip_count=1
        thrash_protect._tp.freeze_blacklist = thrash_protect.FreezeBlacklist(max_skip_count=1)
        thrash_protect._tp.freeze_blacklist.add((100,))

        # First skip consumed by should_skip_unfreeze -> but since it's the
        # only item, the deadlock guard unfreezes it anyway
        result = thrash_protect.unfreeze_something()
        assert result == [100]

    @patch("thrash_protect.kill")
    @patch("thrash_protect.open", new=FileMockup().open)
    @patch("thrash_protect.unlink")
    def test_unfreeze_all_blacklisted_still_works(self, unlink, kill):
        """If all items blacklisted, still unfreezes one (no deadlock)."""
        thrash_protect.freeze_something((100,))
        thrash_protect.freeze_something((200,))
        kill.reset_mock()

        thrash_protect._tp.freeze_blacklist.add((100,))
        thrash_protect._tp.freeze_blacklist.add((200,))

        result = thrash_protect.unfreeze_something()
        assert result is not None
        assert len(result) > 0


class TestBlacklistTrigger:
    """Test that LastFrozenProcessSelector triggers blacklist addition."""

    def test_last_frozen_selector_triggers_blacklist(self):
        """When LastFrozenProcessSelector fires in GlobalProcessSelector.scan(),
        PID is added to blacklist."""
        bl = thrash_protect._tp.freeze_blacklist
        gps = thrash_protect._tp.process_selector

        pids = (42,)
        # Simulate: a process was just unfrozen.
        # Use proper SystemState-like objects with the attributes that
        # the various selectors' update() methods access.
        prev = MagicMock()
        prev.pagefaults = 0
        prev.psi = None
        cur = MagicMock()
        cur.unfrozen_pid = pids
        cur.pagefaults = 0
        cur.cooldown_counter = 0
        cur.psi = None
        gps.update(prev, cur)

        # scan_method_count was reset to 0 by update (since unfrozen_pid is set),
        # so first scan will try LastFrozenProcessSelector
        # Make LastFrozenProcessSelector return the pids
        # The LastFrozenProcessSelector checks get_all_frozen_pids and readStat
        with patch("thrash_protect.get_all_frozen_pids", return_value=[]):
            # readStat must return something so the PID is considered alive
            stat = thrash_protect.ProcessSelector.procstat(cmd="claude", state="S", majflt=0, ppid=1)
            with patch.object(thrash_protect.ProcessSelector, "readStat", return_value=stat):
                result = gps.scan()

        assert result == pids
        assert bl.is_blacklisted(pids)


class TestLastFrozenPreferenceDecays:
    """The "refreeze what was just resumed" preference must not outlive a calm period.

    Without a decay the selector returned to the same pid for ever, and since
    every hit also refreshed its blacklist entry, the entry never expired either
    (docs/incident-2026-09-03-swap-exhaustion.md, fix 5).
    """

    pids = (42,)
    stat = thrash_protect.ProcessSelector.procstat(cmd="java", state="S", majflt=0, ppid=1)

    def _resumed_at(self, selector, t):
        cur = MagicMock()
        cur.unfrozen_pid = self.pids
        with patch("thrash_protect.time.time", return_value=t):
            selector.update(MagicMock(), cur)

    def _scan_at(self, selector, t):
        with patch("thrash_protect.time.time", return_value=t):
            with patch("thrash_protect.get_all_frozen_pids", return_value=[]):
                with patch.object(thrash_protect.ProcessSelector, "readStat", return_value=self.stat):
                    return selector.scan()

    def test_reselected_soon_after_resume(self):
        selector = thrash_protect.LastFrozenProcessSelector(calm_period=60.0)
        self._resumed_at(selector, 1000.0)
        assert self._scan_at(selector, 1059.0) == self.pids

    def test_forgotten_after_calm_period(self):
        selector = thrash_protect.LastFrozenProcessSelector(calm_period=60.0)
        self._resumed_at(selector, 1000.0)
        assert self._scan_at(selector, 1061.0) is None
        ## cleared, not just skipped
        assert selector.last_unfrozen_pid is None

    def test_a_new_resume_restarts_the_window(self):
        selector = thrash_protect.LastFrozenProcessSelector(calm_period=60.0)
        self._resumed_at(selector, 1000.0)
        self._resumed_at(selector, 1100.0)
        assert self._scan_at(selector, 1150.0) == self.pids

    def test_resumed_group_is_reselected_without_crashing(self):
        """unfreeze_something() hands a resumed group back as a
        ProcessGroupPids, a tuple: the selector must not format it with `%`,
        which would take the tuple as its argument list."""
        group = thrash_protect.ProcessGroupPids((42, 43))
        selector = thrash_protect.LastFrozenProcessSelector(calm_period=60.0)
        with patch("thrash_protect.time.time", return_value=1000.0):
            selector.update(MagicMock(), MagicMock(unfrozen_pid=group))
        with patch("thrash_protect.time.time", return_value=1010.0):
            with patch("thrash_protect.get_all_frozen_pids", return_value=[]):
                with patch.object(thrash_protect.ProcessSelector, "readStat", return_value=self.stat):
                    assert selector.scan() == group

    def test_skipped_when_already_frozen_again(self):
        """unfreeze_something() returns a list, the frozen items hold tuples.

        The "already frozen" check compared the two directly, so it never
        matched an ordinary entry and the selector offered a frozen process.
        """
        selector = thrash_protect.LastFrozenProcessSelector(calm_period=60.0)
        cur = MagicMock(unfrozen_pid=[42])
        with patch("thrash_protect.time.time", return_value=1000.0):
            selector.update(MagicMock(), cur)
        with patch("thrash_protect.time.time", return_value=1010.0):
            with patch("thrash_protect.get_all_frozen_pids", return_value=[(42,)]):
                with patch.object(thrash_protect.ProcessSelector, "readStat", return_value=self.stat):
                    assert selector.scan() is None

    @staticmethod
    def _ended_group():
        """A group whose members have all exited; only the interactive
        shell above it (pid 100) is still alive."""
        group = thrash_protect.ProcessGroupPids((100, 400, 401))
        group.paced = 1
        group.pgid = 400
        return group

    def _only_the_shell_lives(self, pid):
        return self.stat if pid == 100 else None

    def test_ended_group_is_not_reselected_through_its_shell(self):
        group = self._ended_group()
        selector = thrash_protect.LastFrozenProcessSelector(calm_period=60.0)
        with patch("thrash_protect.time.time", return_value=1000.0):
            selector.update(MagicMock(), MagicMock(unfrozen_pid=group))
        with patch("thrash_protect.time.time", return_value=1010.0):
            with patch("thrash_protect.get_all_frozen_pids", return_value=[]):
                with patch.object(thrash_protect.ProcessSelector, "readStat", side_effect=self._only_the_shell_lives):
                    assert selector.scan() is None
        assert selector.last_unfrozen_pid is None

    def test_blacklist_skips_an_ended_group(self):
        bl = thrash_protect.FreezeBlacklist(expiry_time=60.0)
        bl.add(self._ended_group())
        selector = thrash_protect.BlacklistProcessSelector(bl)
        with patch.object(thrash_protect.ProcessSelector, "readStat", side_effect=self._only_the_shell_lives):
            with patch.object(thrash_protect.ProcessSelector, "_is_frozen", return_value=False):
                assert selector.scan() is None

    def test_global_selector_uses_blacklist_expiry(self):
        bl = thrash_protect.FreezeBlacklist(expiry_time=17.0)
        gps = thrash_protect.GlobalProcessSelector(blacklist=bl)
        last = next(s for s in gps.collection if isinstance(s, thrash_protect.LastFrozenProcessSelector))
        assert last.calm_period == 17.0

    def _last_frozen_only(self, bl):
        gps = thrash_protect.GlobalProcessSelector(blacklist=bl)
        gps.collection = [s for s in gps.collection if isinstance(s, thrash_protect.LastFrozenProcessSelector)]
        prev = MagicMock(pagefaults=0, psi=None)
        cur = MagicMock(unfrozen_pid=self.pids, pagefaults=0, cooldown_counter=0, psi=None)
        with patch("thrash_protect.time.time", return_value=1000.0):
            gps.update(prev, cur)
        return gps

    def test_stale_preference_does_not_blacklist(self):
        """A stale preference must not reach FreezeBlacklist.add()."""
        bl = thrash_protect.FreezeBlacklist(expiry_time=60.0)
        gps = self._last_frozen_only(bl)
        assert self._scan_at(gps, 2000.0) is None
        assert not bl.is_blacklisted(self.pids)

    def test_blacklist_entry_expires_once_preference_lapses(self):
        """The loop this fixes: every re-pick renewed the entry, so it never expired."""
        bl = thrash_protect.FreezeBlacklist(expiry_time=60.0)
        gps = self._last_frozen_only(bl)
        with patch("thrash_protect.time.time", return_value=1010.0):
            assert self._scan_at(gps, 1010.0) == self.pids
        assert bl.is_blacklisted(self.pids)
        assert self._scan_at(gps, 1100.0) is None
        assert bl.entries[self.pids].last_refreshed == 1010.0
        with patch("thrash_protect.time.time", return_value=1100.0):
            bl.expire()
        assert not bl.is_blacklisted(self.pids)


class TestBlacklistConfig:
    """Test blacklist configuration options."""

    def test_blacklist_config_defaults(self):
        """Default values are set correctly."""
        defaults = thrash_protect.get_defaults()
        assert defaults["blacklist_expiry_time"] == 60.0
        assert defaults["blacklist_max_skip_count"] == 3

    def test_blacklist_config_cli(self):
        """CLI argument parsing works."""
        parser = thrash_protect.create_argument_parser()
        args = parser.parse_args(["--blacklist-expiry-time", "120.0", "--blacklist-max-skip-count", "5"])
        assert args.blacklist_expiry_time == 120.0
        assert args.blacklist_max_skip_count == 5

    def test_blacklist_config_applied_to_singleton(self):
        """init_config applies blacklist settings to the singleton."""
        parser = thrash_protect.create_argument_parser()
        args = parser.parse_args(["--blacklist-expiry-time", "30.0", "--blacklist-max-skip-count", "2"])
        with patch("thrash_protect.detect_swap_storage_type", return_value=None):
            thrash_protect.init_config(args)
        assert thrash_protect._tp.freeze_blacklist.expiry_time == 30.0
        assert thrash_protect._tp.freeze_blacklist.max_skip_count == 2


class TestOOMFreezeHold:
    """A freeze driven by OOM prediction must not be released by a swap-only all-clear.

    The unfreeze criterion in the main loop is `cooldown_counter`, written by
    check_swap_threshold from swap traffic and bumped by check_delay() on a timer
    alert.  Neither measures memory headroom.  When swap is full there is no swap
    traffic, so before this hold existed an OOM-driven freeze was released on the
    very next tick "because the box is not thrashing", which is exactly the
    condition it was frozen for.  See docs/incident-2026-09-03-swap-exhaustion.md.
    """

    def test_oom_hold_config_default(self):
        thrash_protect.init_config(argparse.Namespace(config=None))
        assert thrash_protect.config.oom_hold_ticks == 4

    def test_oom_hold_config_cli(self):
        args = argparse.Namespace(config=None, oom_hold_ticks=9)
        thrash_protect.init_config(args)
        assert thrash_protect.config.oom_hold_ticks == 9

    def test_note_oom_freeze_arms_the_hold(self):
        """Assert the literal, not config - comparing against the source it was
        copied from cannot fail for any value, a negative one included."""
        thrash_protect.init_config(argparse.Namespace(config=None))
        tp = thrash_protect.ThrashProtectState()
        assert tp.oom_hold_counter == 0
        tp.note_oom_freeze()
        assert tp.oom_hold_counter == 4

    def test_negative_hold_ticks_is_clamped(self):
        """A negative value would make may_unfreeze() false for ever and send
        the counter runaway-negative: nothing would ever be resumed again."""
        args = argparse.Namespace(config=None, oom_hold_ticks=-1)
        thrash_protect.init_config(args)
        tp = thrash_protect.ThrashProtectState()
        tp.note_oom_freeze()
        assert tp.oom_hold_counter == 0
        assert tp.may_unfreeze(0)

    def test_zero_hold_ticks_disables_the_hold(self):
        args = argparse.Namespace(config=None, oom_hold_ticks=0)
        thrash_protect.init_config(args)
        tp = thrash_protect.ThrashProtectState()
        tp.note_oom_freeze()
        assert tp.may_unfreeze(0)

    def test_tick_from_negative_counter_does_not_run_away(self):
        thrash_protect.init_config(argparse.Namespace(config=None))
        tp = thrash_protect.ThrashProtectState()
        tp.oom_hold_counter = -3
        for _ in range(5):
            tp.tick_oom_hold()
        assert tp.oom_hold_counter == -3, "a negative counter must not be decremented further"

    def test_state_cleanup_clears_the_hold(self):
        thrash_protect.init_config(argparse.Namespace(config=None))
        tp = thrash_protect.ThrashProtectState()
        tp.note_oom_freeze()
        with patch("thrash_protect.unlink"):
            tp.cleanup()
        assert tp.oom_hold_counter == 0

    def test_may_unfreeze_blocked_while_hold_armed(self):
        """The whole point: quiet swap (cooldown 0) must not release an OOM freeze."""
        thrash_protect.init_config(argparse.Namespace(config=None))
        tp = thrash_protect.ThrashProtectState()
        assert tp.may_unfreeze(0)
        tp.note_oom_freeze()
        assert not tp.may_unfreeze(0)

    def test_hold_expires_after_configured_ticks(self):
        thrash_protect.init_config(argparse.Namespace(config=None))
        tp = thrash_protect.ThrashProtectState()
        tp.note_oom_freeze()
        for _ in range(thrash_protect.config.oom_hold_ticks):
            assert not tp.may_unfreeze(0)
            tp.tick_oom_hold()
        assert tp.may_unfreeze(0)

    def test_hold_does_not_go_negative(self):
        thrash_protect.init_config(argparse.Namespace(config=None))
        tp = thrash_protect.ThrashProtectState()
        for _ in range(5):
            tp.tick_oom_hold()
        assert tp.oom_hold_counter == 0

    def test_thrash_cooldown_still_blocks_unfreeze(self):
        """The pre-existing swap-based criterion must keep working unchanged."""
        thrash_protect.init_config(argparse.Namespace(config=None))
        tp = thrash_protect.ThrashProtectState()
        assert not tp.may_unfreeze(1)

    def test_state_reset_clears_the_hold(self):
        thrash_protect.init_config(argparse.Namespace(config=None))
        tp = thrash_protect.ThrashProtectState()
        tp.note_oom_freeze()
        tp.reset()
        assert tp.oom_hold_counter == 0


class TestBlacklistEscalation:
    """A repeat offender must stay suspended longer than it did last time.

    Design rule from the author: "If the computer looks clogged again after
    resuming a process, stop the same process and leave it suspended for a little
    bit longer than last time."  The original blacklist reset the allowance to
    max_skip_count on every re-offence, so the hold never grew.
    """

    def test_escalation_config_default(self):
        thrash_protect.init_config(argparse.Namespace(config=None))
        assert thrash_protect.config.blacklist_escalation_cap == 8

    def test_escalation_config_cli(self):
        args = argparse.Namespace(config=None, blacklist_escalation_cap=2)
        thrash_protect.init_config(args)
        assert thrash_protect.config.blacklist_escalation_cap == 2

    def test_first_offence_gets_base_allowance(self):
        bl = thrash_protect.FreezeBlacklist(max_skip_count=3)
        pids = (100,)
        bl.add(pids)
        assert bl.entries[pids].skip_remaining == 3

    def test_reoffence_escalates_allowance(self):
        bl = thrash_protect.FreezeBlacklist(max_skip_count=3)
        pids = (100,)
        bl.add(pids)
        bl.add(pids)
        assert bl.entries[pids].skip_remaining == 6
        bl.add(pids)
        assert bl.entries[pids].skip_remaining == 9

    def test_escalation_restores_full_allowance_after_partial_consumption(self):
        """Re-offending mid-hold must not lose the escalation already earned."""
        bl = thrash_protect.FreezeBlacklist(max_skip_count=3)
        pids = (100,)
        bl.add(pids)
        bl.add(pids)  # allowance now 6
        bl.should_skip_unfreeze(pids)
        bl.should_skip_unfreeze(pids)
        assert bl.entries[pids].skip_remaining == 4
        bl.add(pids)
        assert bl.entries[pids].skip_remaining == 9

    def test_escalation_is_capped(self):
        bl = thrash_protect.FreezeBlacklist(max_skip_count=3, escalation_cap=2)
        pids = (100,)
        for _ in range(10):
            bl.add(pids)
        assert bl.entries[pids].skip_remaining == 6

    @pytest.mark.parametrize("cap", [0, -1, -5])
    def test_cap_below_one_never_shortens_the_hold(self, cap):
        """A cap under 1 sits below the base allowance, so a re-offender would
        come out with a *shorter* hold than a first offender - and at -1 the
        allowance goes negative, which leaves the entry blacklisted (so still
        preferred as a freeze target) while never being skipped on unfreeze."""
        bl = thrash_protect.FreezeBlacklist(max_skip_count=3, escalation_cap=cap)
        pids = (100,)
        bl.add(pids)
        first = bl.entries[pids].skip_remaining
        bl.add(pids)
        assert bl.entries[pids].skip_remaining >= first
        assert bl.entries[pids].skip_remaining > 0

    def test_cap_of_one_is_not_a_silent_noop(self):
        bl = thrash_protect.FreezeBlacklist(max_skip_count=3, escalation_cap=1)
        pids = (100,)
        bl.add(pids)
        bl.add(pids)
        assert bl.entries[pids].skip_remaining == 3

    def test_expiry_resets_escalation(self):
        """A process that behaved for a whole expiry window starts over."""
        bl = thrash_protect.FreezeBlacklist(expiry_time=10.0, max_skip_count=3)
        pids = (100,)
        bl.add(pids)
        bl.add(pids)
        assert bl.entries[pids].skip_remaining == 6
        bl.entries[pids].last_refreshed = time.time() - 20.0
        bl.expire()
        bl.add(pids)
        assert bl.entries[pids].skip_remaining == 3

    def test_escalated_entry_is_skipped_that_many_times(self):
        bl = thrash_protect.FreezeBlacklist(max_skip_count=2)
        pids = (100,)
        bl.add(pids)
        bl.add(pids)  # allowance 4
        skips = 0
        while bl.should_skip_unfreeze(pids):
            skips += 1
            assert skips <= 10, "runaway"
        assert skips == 4


class TestBlacklistExpiryIsNotStarved:
    """Entries must expire during a storm, when no unfreeze cycle ever runs.

    expire() used to be called only from _pick_unfreeze_item(), which the OOM
    hold and the busy gate can keep the loop out of for the whole event - so an
    escalated allowance would persist however long blacklist_expiry_time was.
    """

    def test_expire_is_not_behind_the_unfreeze_gate(self):
        src = inspect.getsource(thrash_protect.ThrashProtectState._pick_unfreeze_item)
        assert "expire()" not in src, "expire() is back inside the unfreeze path"
        assert "expire()" in inspect.getsource(thrash_protect.ThrashProtectState.run)


class TestOOMHoldMainLoop:
    """The main loop wiring itself - arming, aging, and the release gate.

    TestOOMFreezeHold covers the three methods in isolation; this drives run()
    so the placement of the calls is covered too.
    """

    class _FakeState:
        def __init__(self, busy, cooldown=0):
            self._busy = busy
            self.cooldown_counter = cooldown
            self.unfrozen_pid = None

        def check_thrashing(self, prev):
            return self._busy

        def check_delay(self, *args):
            return False

        def get_sleep_interval(self):
            return 0.0

    class _Done(Exception):
        pass

    def _drive(self, script, oom_script, froze=(123,), allow_floor_log=None):
        """Run run() over a scripted sequence of (busy, cooldown) ticks.

        Returns (freeze_calls, unfreeze_calls, hold_after_each_tick).  If
        `allow_floor_log` is a list, the `allow_floor` argument of every
        should_freeze() call is appended to it.
        """
        tp = thrash_protect.ThrashProtectState()
        thrash_protect.init_config(argparse.Namespace(config=None))
        states = [self._FakeState(b, c) for b, c in script]
        oom = list(oom_script)
        holds = []

        def next_state():
            if not states:
                raise self._Done
            return states.pop(0)

        predictor = MagicMock()
        predictor.last_trigger = None
        predictor.floor_active = False

        def should_freeze(allow_floor=True):
            if allow_floor_log is not None:
                allow_floor_log.append(allow_floor)
            return oom.pop(0) if oom else False

        predictor.should_freeze.side_effect = should_freeze
        tp.memory_predictor = predictor
        tp.process_selector = MagicMock()
        tp.freeze_something = MagicMock(return_value=froze)
        tp.unfreeze_something = MagicMock(return_value=None)

        real_expire = tp.freeze_blacklist.expire

        def spy_expire():
            holds.append(tp.oom_hold_counter)
            return real_expire()

        tp.freeze_blacklist.expire = spy_expire

        with patch("thrash_protect.SystemState", side_effect=next_state):
            try:
                tp.run()
            except self._Done:
                pass
        return tp.freeze_something, tp.unfreeze_something, holds

    def test_swap_reprobe_runs_on_quiet_ticks_only(self):
        with patch("thrash_protect.reprobe_swap_storage") as reprobe:
            with patch("thrash_protect.SWAP_REPROBE_INTERVAL", 0.0):
                self._drive(script=[(True, 0), (True, 0), (False, 0)], oom_script=[])
        assert reprobe.call_count == 1

    def test_oom_freeze_is_not_released_on_the_next_quiet_tick(self):
        """The 2026-09-07 failure: predict, freeze, then a quiet tick released it."""
        freeze, unfreeze, _ = self._drive(
            script=[(False, 0)] * 4,
            oom_script=[True, False, False],
        )
        assert freeze.call_count == 1
        assert unfreeze.call_count == 0, "released while the OOM hold was armed"

    def test_release_resumes_once_the_hold_has_aged_out(self):
        freeze, unfreeze, _ = self._drive(
            script=[(False, 0)] * 9,
            oom_script=[True] + [False] * 8,
        )
        assert freeze.call_count == 1
        assert unfreeze.call_count > 0, "hold never aged out"

    def test_busy_ticks_do_not_consume_the_hold(self):
        """Aging on a thrashing tick would spend a hold on ticks where nothing
        could have been released anyway."""
        # First state is consumed before the loop, so the prediction lands on
        # iteration 1; should_freeze() is only reached on a non-busy tick.
        _, _, holds = self._drive(
            script=[(False, 0), (False, 0), (True, 0), (True, 0), (True, 0)],
            oom_script=[True],
        )
        assert holds, "expire() never ran"
        assert holds == [4, 4, 4, 4], f"hold aged on busy ticks: {holds}"

    def test_prediction_that_froze_nothing_does_not_arm_the_hold(self):
        freeze, unfreeze, _ = self._drive(
            script=[(False, 0)] * 4,
            oom_script=[True, False, False],
            froze=(),
        )
        assert freeze.call_count == 1
        assert unfreeze.call_count > 0, "a freeze that found nothing still blocked releases"

    def test_floor_is_not_consulted_while_the_hold_is_armed(self):
        """A box parked below the floor would otherwise have one more process
        suspended on every tick; the hold paces the floor to one suspension
        per hold period."""
        allowed = []
        self._drive(
            script=[(False, 0)] * 8,
            oom_script=[True] + [False] * 7,
            allow_floor_log=allowed,
        )
        # Tick 1 freezes and arms a 4-tick hold; ticks 2-5 run under it.
        assert allowed == [True, False, False, False, False, True, True], allowed


class TestOOMFloorMainLoop:
    """The floor in run(): biggest consumers first, bounded, and quiet."""

    _FakeState = TestOOMHoldMainLoop._FakeState
    _Done = TestOOMHoldMainLoop._Done

    def _drive(self, floor_script, can_freeze=True, trigger="floor"):
        """Run run() for len(floor_script) quiet ticks.  floor_script[i] says
        whether resources are below the floor on tick i (a prediction fires
        instead when `trigger` is "prediction").

        Returns (tp, freeze_calls, unfreeze_calls, allow_floor_log).
        """
        tp = thrash_protect.ThrashProtectState()
        thrash_protect.init_config(argparse.Namespace(config=None))
        states = [self._FakeState(False, 0) for _ in range(len(floor_script) + 1)]
        floor = list(floor_script)
        allowed = []
        predictor = MagicMock()
        predictor.last_trigger = None
        predictor.floor_active = False

        def should_freeze(allow_floor=True):
            allowed.append(allow_floor)
            breached = floor.pop(0) if floor else False
            predictor.floor_active = breached and trigger == "floor"
            fire = breached and (allow_floor or trigger == "prediction")
            predictor.last_trigger = trigger if fire else None
            return fire

        predictor.should_freeze.side_effect = should_freeze
        tp.memory_predictor = predictor
        tp.process_selector = MagicMock()
        tp.floor_selector = MagicMock()
        tp.floor_selector.scan.return_value = (4194400,)
        next_pid = iter(range(4194400, 4194999))

        def freeze_something(pids=None):
            if not can_freeze:
                return ()
            pids = (next(next_pid),)
            tp.frozen_items.append(("sigstop", pids))
            return pids

        def unfreeze_something():
            if tp.frozen_items:
                tp.frozen_items.pop()
                return [1]
            return None

        tp.freeze_something = MagicMock(side_effect=freeze_something)
        tp.unfreeze_something = MagicMock(side_effect=unfreeze_something)

        def next_state():
            if not states:
                raise self._Done
            return states.pop(0)

        with patch("thrash_protect.SystemState", side_effect=next_state):
            try:
                tp.run()
            except self._Done:
                pass
        return tp, tp.freeze_something, tp.unfreeze_something, allowed

    def test_floor_suspends_the_biggest_consumer(self):
        tp, freeze, _, _ = self._drive([True])
        assert tp.floor_selector.scan.called
        freeze.assert_called_once_with((4194400,))

    def test_floor_freezes_are_capped_and_held(self):
        """Suspending frees no memory: a box parked under the floor must not
        lose one more process every hold period for ever."""
        tp, freeze, unfreeze, _ = self._drive([True] * 40)
        assert freeze.call_count == thrash_protect.config.oom_floor_max_frozen
        assert unfreeze.call_count == 0, "released while still under the floor"

    def test_cap_reached_is_logged_once(self, caplog):
        with caplog.at_level(logging.INFO):
            self._drive([True] * 40)
        capped = [r for r in caplog.records if "max" in r.getMessage() and "floor" in r.getMessage()]
        assert len(capped) == 1, [r.getMessage() for r in capped]

    def test_release_resumes_once_the_floor_clears(self):
        tp, freeze, unfreeze, _ = self._drive([True] * 20 + [False] * 15)
        assert freeze.call_count == thrash_protect.config.oom_floor_max_frozen
        assert not tp.frozen_items, "floor-suspended processes never released"

    def test_floor_with_nothing_to_suspend_backs_off(self, caplog):
        with caplog.at_level(logging.INFO):
            tp, freeze, _, allowed = self._drive([True] * 20, can_freeze=False)
        assert tp.memory_predictor.reset.call_count == 0, "reset() on a freeze that suspended nothing"
        assert freeze.call_count <= 20 // (thrash_protect.config.oom_hold_ticks + 1) + 1
        nothing = [r for r in caplog.records if r.levelno >= logging.INFO and "nothing" in r.getMessage()]
        assert len(nothing) == 1, [r.getMessage() for r in nothing]

    def test_prediction_with_nothing_to_suspend_does_not_reset(self):
        tp, freeze, _, _ = self._drive([True] * 5, can_freeze=False, trigger="prediction")
        assert freeze.call_count == 5
        assert tp.memory_predictor.reset.call_count == 0

    def test_prediction_freezes_are_not_capped(self):
        tp, freeze, _, _ = self._drive([True] * 6, trigger="prediction")
        assert freeze.call_count == 6
        assert tp.memory_predictor.reset.call_count == 6


class TestRefaultSplitDiagnostics:
    """anon_fraction must be visible in the diagnostic line.

    It is the gate that decides whether memory PSI may amplify at all, and with
    --diagnostic on but --debug off it was reported only via logging.debug - i.e.
    invisible in exactly the configuration recommended for capturing an incident.
    """

    def test_diagnostic_line_reports_anon_fraction(self):
        captured = []
        thrash_protect.init_config(argparse.Namespace(config=None))
        with patch.object(thrash_protect, "diagnostic_log", captured.append):
            prev = thrash_protect.SystemState.__new__(thrash_protect.SystemState)
            prev.swapcount = (0, 0, 0, 0)
            prev.refaults = (0, 0)
            prev.cooldown_counter = 0
            prev.timer_alert = False
            prev.timestamp = 1000.0

            cur = thrash_protect.SystemState.__new__(thrash_protect.SystemState)
            cur.swapcount = (10, 10, 0, 0)
            cur.refaults = (30, 70)
            cur.psi = {"some": {"avg10": 50.0}}
            cur.io_psi = {"full": {"avg10": 0.0}}
            cur.timestamp = 1001.0

            cur.check_swap_threshold(prev)

        line = "\n".join(captured)
        assert "anon_fraction=0.300" in line, line

    def test_diagnostic_line_says_n_a_when_never_computed(self):
        """Below the swap floor the split is never computed.  Printing the 1.0
        default there reads as "refaults were 100% anonymous", the exact inverse
        of the truth in the swap-full case this field exists to diagnose."""
        captured = []
        thrash_protect.init_config(argparse.Namespace(config=None))
        with patch.object(thrash_protect, "diagnostic_log", captured.append):
            prev = thrash_protect.SystemState.__new__(thrash_protect.SystemState)
            prev.swapcount = (0, 0, 0, 0)
            prev.refaults = (0, 0)
            prev.cooldown_counter = 0
            prev.timer_alert = False
            prev.timestamp = 1000.0

            cur = thrash_protect.SystemState.__new__(thrash_protect.SystemState)
            cur.swapcount = (1, 0, 0, 0)  # below psi_swap_floor=2 in both directions
            cur.refaults = (0, 100000)
            cur.psi = {"some": {"avg10": 86.0}}
            cur.io_psi = {"full": {"avg10": 0.0}}
            cur.timestamp = 1001.0

            cur.check_swap_threshold(prev)

        line = "\n".join(captured)
        assert "anon_fraction=n/a" in line, line
        assert "anon_fraction=1.000" not in line, line


class TestLogMessages:
    """Wording and levels of log output, checked against a live debug log."""

    def test_predictor_says_beyond_horizon_when_not_triggering(self):
        """eta=1144s with horizon=600s was logged as 'within horizon, no trigger'."""
        messages = []
        predictor = thrash_protect.MemoryExhaustionPredictor(swap_weight=2.0, observation_window=60, horizon=600)
        with patch("thrash_protect.diagnostic_log", messages.append):
            with patch("thrash_protect.read_meminfo", return_value=(4000000, 6000000, 16000000, 8000000)):
                with patch("time.time", return_value=1000.0):
                    predictor.update_and_predict()
            # available 16M -> 15M in 60s: eta = 900s, beyond the 600s horizon
            with patch("thrash_protect.read_meminfo", return_value=(3000000, 6000000, 16000000, 8000000)):
                with patch("time.time", return_value=1060.0):
                    assert predictor.update_and_predict() is None
        eta_lines = [m for m in messages if "eta=" in m]
        assert eta_lines
        assert all("beyond horizon" in m and "within horizon" not in m for m in eta_lines)

    def test_time_delta_message_is_debug(self, caplog):
        """The message itself says it is expected; it was logged 280 times at INFO in 11 hours."""
        thrash_protect.init_config(argparse.Namespace(config=None))
        state = thrash_protect.SystemState.__new__(thrash_protect.SystemState)
        state.timestamp = time.time() - 10
        state.cooldown_counter = 0
        messages = []
        with caplog.at_level(logging.INFO):
            with patch("thrash_protect.diagnostic_log", messages.append):
                state.check_delay()
        assert not [r for r in caplog.records if "time delta" in r.getMessage()]
        # ...but it is the only trace of the daemon itself stalling, so --diagnostic keeps it
        assert [m for m in messages if "time delta" in m]

    def test_vanished_process_is_not_an_error(self, caplog):
        with caplog.at_level(logging.INFO):
            with patch("thrash_protect.check_output", side_effect=CalledProcessError(1, "ps")):
                assert thrash_protect.get_process_info(12345) == "problem fetching process information"
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]

    def test_swap_diagnostic_uses_kernel_counter_names(self):
        """'disk_in' is wrong on zram, where the same counter is compressed RAM."""
        thrash_protect.init_config(argparse.Namespace(config=None))
        messages = []
        prev = thrash_protect.SystemState.__new__(thrash_protect.SystemState)
        prev.cooldown_counter = 0
        prev.swapcount = (0, 0, 0, 0)
        prev.timer_alert = False
        prev.timestamp = time.time() - 1.0
        current = thrash_protect.SystemState.__new__(thrash_protect.SystemState)
        current.psi = None
        current.timestamp = time.time()
        current.swapcount = (3, 4, 0, 0)
        with patch("thrash_protect.diagnostic_log", messages.append):
            current.check_thrashing(prev)
        line = next(m for m in messages if m.startswith("check_swap_threshold"))
        assert "pswp_in=3 pswp_out=4" in line
        assert "disk_in" not in line

    @pytest.mark.parametrize("debug, level", [(False, logging.INFO), (True, logging.DEBUG)])
    def test_info_is_logged_without_diagnostic(self, debug, level):
        """The root logger sat at WARNING unless --diagnostic was given, so
        'memory exhaustion predicted' never reached the journal."""
        old_level = logging.root.level
        try:
            logging.root.setLevel(logging.WARNING)
            thrash_protect.setup_logging(debug=debug)
            assert logging.root.level == level
        finally:
            logging.root.setLevel(old_level)

    @pytest.mark.parametrize("argv, level", [([], logging.INFO), (["--debug"], logging.DEBUG)])
    def test_main_sets_level_before_and_after_init_config(self, argv, level):
        """INFO before init_config(), so its 'auto-enabled' message survives."""
        levels = []
        old_level = logging.root.level
        try:
            logging.root.setLevel(logging.WARNING)
            with (
                patch("sys.argv", ["thrash-protect", *argv]),
                patch("thrash_protect.init_config", side_effect=lambda args: levels.append(logging.root.level)),
                patch.object(thrash_protect.config, "debug_logging", "--debug" in argv),
                patch("thrash_protect.unfreeze_from_tmpfile"),
                patch("thrash_protect.thrash_protect"),
                patch("thrash_protect.cleanup"),
            ):
                thrash_protect.main()
            assert levels == [logging.INFO]
            assert logging.root.level == level
        finally:
            logging.root.setLevel(old_level)

    @patch("thrash_protect.kill")
    @patch("thrash_protect.unlink")
    def test_freeze_and_unfreeze_are_info(self, unlink, kill, caplog):
        with patch("thrash_protect.open", new=FileMockup().open):
            with caplog.at_level(logging.INFO):
                thrash_protect.freeze_something((10, 20))
                thrash_protect.unfreeze_something()
        info = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
        assert any("froze pid 10" in m for m in info)
        assert any("unfreez" in m and "10" in m for m in info)

    def test_nothing_to_freeze_is_debug(self, caplog):
        """Repeated every tick of a long thrash with nothing left to stop."""
        selector = MagicMock()
        selector.scan.return_value = None
        with patch.object(thrash_protect._tp, "process_selector", selector):
            with caplog.at_level(logging.INFO):
                assert thrash_protect.freeze_something() == ()
        assert not [r for r in caplog.records if "nothing to freeze" in r.getMessage()]


class TestDiagnosticVolume:
    """--diagnostic wrote 184k lines in 11 hours, 99.9% of them 'no trigger'.

    Quiet ticks are now summarised by a heartbeat once a minute; anything
    near a threshold is still logged every tick.
    """

    @staticmethod
    def _swap_tick(prev_swapcount, swapcount, now):
        prev = thrash_protect.SystemState.__new__(thrash_protect.SystemState)
        prev.cooldown_counter = 0
        prev.swapcount = prev_swapcount
        prev.timer_alert = False
        prev.timestamp = now - 0.5
        current = thrash_protect.SystemState.__new__(thrash_protect.SystemState)
        current.psi = None
        current.timestamp = now
        current.swapcount = swapcount
        with patch("time.time", return_value=now):
            current.check_thrashing(prev)

    def test_quiet_swap_ticks_log_once_a_minute(self):
        thrash_protect.init_config(argparse.Namespace(config=None))
        messages = []
        with patch("thrash_protect.diagnostic_log", messages.append):
            for i in range(240):  # two minutes of 0.5s ticks with no swap traffic
                self._swap_tick((0, 0, 0, 0), (0, 0, 0, 0), 1000.0 + i * 0.5)
        assert len([m for m in messages if m.startswith("check_swap_threshold")]) == 2

    def test_swap_ticks_near_threshold_always_logged(self):
        thrash_protect.init_config(argparse.Namespace(config=None))
        messages = []
        with patch("thrash_protect.diagnostic_log", messages.append):
            for i in range(10):
                # 1 page each way: final = (8.1/32)^2 ≈ 0.064, well short of a trigger
                self._swap_tick((0, 0, 0, 0), (1, 1, 0, 0), 1000.0 + i * 0.5)
        assert len([m for m in messages if m.startswith("check_swap_threshold")]) == 10

    @staticmethod
    def _predict(predictor, meminfo, now):
        with patch("thrash_protect.read_meminfo", return_value=meminfo):
            with patch("time.time", return_value=now):
                return predictor.update_and_predict()

    def test_predictor_writes_one_line_per_tick(self):
        messages = []
        predictor = thrash_protect.MemoryExhaustionPredictor(swap_weight=2.0, observation_window=60, horizon=600)
        with patch("thrash_protect.diagnostic_log", messages.append):
            self._predict(predictor, (4000000, 6000000, 16000000, 8000000), 1000.0)
            messages.clear()
            # 5s later, steep decline: the short scale triggers
            self._predict(predictor, (3000000, 5000000, 16000000, 8000000), 1005.0)
        assert len(messages) == 1
        assert "FREEZE predicted" in messages[0]

    def test_predictor_quiet_ticks_log_once_a_minute(self):
        messages = []
        predictor = thrash_protect.MemoryExhaustionPredictor(swap_weight=2.0, observation_window=60, horizon=600)
        with patch("thrash_protect.diagnostic_log", messages.append):
            for i in range(240):  # two minutes of stable memory
                self._predict(predictor, (4000000, 6000000, 16000000, 8000000), 1000.0 + i * 0.5)
        assert len([m for m in messages if m.endswith("no trigger")]) == 2  # heartbeats at 1000.5 and 1060.5

    def test_quiet_ticks_logged_while_something_is_frozen(self):
        """The ticks walking cooldown_counter down to an unfreeze answer 'why was X frozen so long'."""
        thrash_protect.init_config(argparse.Namespace(config=None))
        thrash_protect._tp.frozen_items = [("1234",)]
        messages = []
        predictor = thrash_protect.MemoryExhaustionPredictor(swap_weight=2.0, observation_window=60, horizon=600)
        with patch("thrash_protect.diagnostic_log", messages.append):
            for i in range(10):
                self._swap_tick((0, 0, 0, 0), (0, 0, 0, 0), 1000.0 + i * 0.5)
                self._predict(predictor, (4000000, 6000000, 16000000, 8000000), 1000.0 + i * 0.5)
        assert len([m for m in messages if m.startswith("check_swap_threshold")]) == 10
        assert len([m for m in messages if m.endswith("no trigger")]) == 9  # the first tick has one observation

    def test_heartbeat_survives_clock_stepping_back(self):
        assert thrash_protect._tp.diagnostic_heartbeat_due("k", 1000.0)
        assert not thrash_protect._tp.diagnostic_heartbeat_due("k", 1030.0)
        assert thrash_protect._tp.diagnostic_heartbeat_due("k", 500.0)

    def test_low_pct_skip_is_throttled(self):
        messages = []
        predictor = thrash_protect.MemoryExhaustionPredictor(
            swap_weight=2.0, observation_window=60, horizon=600, low_pct=10.0
        )
        with patch("thrash_protect.diagnostic_log", messages.append):
            for i in range(240):
                self._predict(predictor, (4000000, 6000000, 16000000, 8000000), 1000.0 + i * 0.5)
        assert len([m for m in messages if "low_pct" in m]) == 2

    def test_predictor_logs_eta_approaching_horizon(self):
        """An ETA under twice the horizon is worth seeing even without a trigger."""
        messages = []
        predictor = thrash_protect.MemoryExhaustionPredictor(swap_weight=2.0, observation_window=60, horizon=600)
        with patch("thrash_protect.diagnostic_log", messages.append):
            self._predict(predictor, (4000000, 6000000, 16000000, 8000000), 1000.0)
            self._predict(predictor, (4000000, 6000000, 16000000, 8000000), 1000.5)  # heartbeat used up
            messages.clear()
            # 16M -> 15M over 60s: eta = 900s, beyond 600s but within 1200s
            assert self._predict(predictor, (3000000, 6000000, 16000000, 8000000), 1060.0) is None
        assert len(messages) == 1
        assert "eta=900s" in messages[0]


class TestZramAwarePredictor:
    """zram's free space is not headroom on top of MemAvailable: filling it
    costs RAM.  A page moved into zram frees only (1 - 1/ratio) of itself."""

    SWAP_TOTAL = 8388604

    def _fake_files(self, files):
        def fake_open(path, *args, **kwargs):
            if path in files:
                return StringIO(files[path])
            raise FileNotFoundError(path)

        return patch("builtins.open", side_effect=fake_open)

    def test_read_zram_swap(self):
        files = {
            "/proc/swaps": (
                "Filename\t\t\t\tType\t\tSize\t\tUsed\t\tPriority\n"
                "/dev/zram0                              partition\t8388604\t\t7719768\t\t100\n"
                "/dev/dm-3                               partition\t13631484\t1000\t\t-1\n"
            ),
            # orig_data_size compr_data_size mem_used_total ... (bytes) - live values
            "/sys/block/zram0/mm_stat": "6711574528 2167408167 2223718400        0 2227003392    23298     4750   191334   203739\n",
        }
        with self._fake_files(files):
            size, used, ratio = _real_read_zram_swap()
        assert (size, used) == (8388604, 7719768)
        assert abs(ratio - 6711574528 / 2223718400) < 1e-9

    def test_read_zram_swap_none_without_zram(self):
        files = {
            "/proc/swaps": "Filename\t\t\t\tType\t\tSize\t\tUsed\t\tPriority\n/dev/sda2\tpartition\t8388604\t0\t-2\n"
        }
        with self._fake_files(files):
            assert _real_read_zram_swap() is None

    def test_read_zram_swap_empty_device_assumes_conservative_ratio(self):
        files = {
            "/proc/swaps": "Filename\t\t\t\tType\t\tSize\t\tUsed\t\tPriority\n/dev/zram0\tpartition\t8388604\t0\t100\n",
            "/sys/block/zram0/mm_stat": "0 0 0 0 0 0 0 0 0\n",
        }
        with self._fake_files(files):
            assert _real_read_zram_swap() == (8388604, 0, 2.0)

    SWAPS_ZRAM = "Filename\t\t\t\tType\t\tSize\t\tUsed\t\tPriority\n/dev/zram0\tpartition\t8388604\t%d\t100\n"

    def test_read_zram_swap_ignores_ratio_of_a_few_pages(self):
        """1 MiB stored in 2 MiB of pool (allocator overhead) is no ratio to value 8 GiB by."""
        files = {
            "/proc/swaps": self.SWAPS_ZRAM % 1024,
            "/sys/block/zram0/mm_stat": "1048576 900000 2097152 0 2097152 0 0 0 0\n",
        }
        with self._fake_files(files):
            assert _real_read_zram_swap() == (8388604, 1024, 2.0)

    def test_read_zram_swap_clamps_ratio_below_one(self):
        """Incompressible data: storing it in zram saves nothing, but costs no more than itself."""
        mib = 1024 * 1024
        files = {
            "/proc/swaps": self.SWAPS_ZRAM % (512 * 1024),
            "/sys/block/zram0/mm_stat": f"{512 * mib} {520 * mib} {530 * mib} 0 {530 * mib} 0 0 0 0\n",
        }
        with self._fake_files(files):
            assert _real_read_zram_swap() == (8388604, 512 * 1024, 1.0)

    def test_read_zram_swap_ignores_zram_with_writeback(self):
        """A zram device that has written pages back to disk is disk swap, weighted as such."""
        files = {
            "/proc/swaps": self.SWAPS_ZRAM % 0,
            "/sys/block/zram0/mm_stat": "0 0 0 0 0 0 0 0 0\n",
            "/sys/block/zram0/backing_dev": "/dev/sdb1\n",
            "/sys/block/zram0/bd_stat": "128 3 128\n",
        }
        with self._fake_files(files):
            assert _real_read_zram_swap() is None

    def test_read_zram_swap_counts_zram_with_idle_backing_dev(self):
        """A backing_dev nothing has been written back to: the pages are all in RAM."""
        files = {
            "/proc/swaps": self.SWAPS_ZRAM % 0,
            "/sys/block/zram0/mm_stat": "0 0 0 0 0 0 0 0 0\n",
            "/sys/block/zram0/backing_dev": "/dev/sdb1\n",
            "/sys/block/zram0/bd_stat": "0 0 0\n",
        }
        with self._fake_files(files):
            assert _real_read_zram_swap() == (8388604, 0, 2.0)

    def test_read_zram_swap_ignores_swapfile_named_zram(self):
        files = {"/proc/swaps": "Filename\t\t\t\tType\t\tSize\t\tUsed\t\tPriority\n/var/zram0\tfile\t2097148\t0\t-2\n"}
        with self._fake_files(files):
            assert _real_read_zram_swap() is None

    def test_first_store_into_empty_zram_does_not_freeze(self):
        """Empty -> first megabyte: the measured ratio is overhead-dominated (0.5 here).
        Valuing 8 GiB of free zram by it dropped 'available' by 4 GB in one tick."""
        predictor = thrash_protect.MemoryExhaustionPredictor(
            swap_weight=2.0, observation_window=60, horizon=600, zram=True
        )
        ticks = [
            (1000.0, 0, "0 0 0 0 0 0 0 0 0\n"),
            (1001.0, 1024, "1048576 900000 2097152 0 2097152 0 0 0 0\n"),
        ]
        eta = None
        for now, used_kb, mm_stat in ticks:
            files = {"/proc/swaps": self.SWAPS_ZRAM % used_kb, "/sys/block/zram0/mm_stat": mm_stat}
            with patch("thrash_protect.read_zram_swap", _real_read_zram_swap):
                with self._fake_files(files):
                    with patch(
                        "thrash_protect.read_meminfo", return_value=(4194304, 8388604 - used_kb, 32178176, 8388604)
                    ):
                        with patch("time.time", return_value=now):
                            eta = predictor.update_and_predict()
        assert eta is None

    def _run(self, zram, samples):
        """samples: (time, mem_avail, swap_free, zram_ratio)"""
        predictor = thrash_protect.MemoryExhaustionPredictor(
            swap_weight=2.0, observation_window=60, horizon=600, zram=zram
        )
        eta = None
        for now, mem_avail, swap_free, ratio in samples:
            with patch("thrash_protect.read_meminfo", return_value=(mem_avail, swap_free, 32178176, self.SWAP_TOTAL)):
                with patch(
                    "thrash_protect.read_zram_swap", return_value=(self.SWAP_TOTAL, self.SWAP_TOTAL - swap_free, ratio)
                ):
                    with patch("time.time", return_value=now):
                        eta = predictor.update_and_predict()
        return eta

    # Live samples from a zram-only laptop, 2026-10-03 21:01:30 and 21:02:31:
    # MemAvailable rose 0.5 GB while 0.9 GB went into zram at ~3.1:1.
    LIVE = [(1000.0, 8502916, 2408440, 3.1), (1061.0, 9030440, 1525792, 3.1)]

    def test_live_zram_reclaim_froze_with_plain_formula(self):
        assert self._run(False, self.LIVE) is not None

    def test_live_zram_reclaim_does_not_trigger_zram_aware(self):
        assert self._run(True, self.LIVE) is None

    def test_zram_decline_equals_allocation_rate(self):
        """Allocating P with zram full of headroom: MemAvailable drops P/r and
        swap_free drops P.  The predictor should see a decline of P, not P/r + 2P."""
        messages = []
        p, r = 600000, 3.0  # 600 MB over 60 s
        samples = [(1000.0, 8000000, 8000000, r), (1060.0, 8000000 - p / r, 8000000 - p, r)]
        with patch("thrash_protect.diagnostic_log", messages.append):
            self._run(True, samples)
        assert any("60s: decline=10000.0kB/s" in m for m in messages), messages

    def test_init_config_enables_zram_predictor(self):
        with patch("thrash_protect.read_zram_swap", return_value=(8388604, 0, 2.0)):
            thrash_protect.init_config(argparse.Namespace(config=None))
        assert thrash_protect._tp.memory_predictor.zram is True
        with patch("thrash_protect.read_zram_swap", return_value=None):
            thrash_protect.init_config(argparse.Namespace(config=None))
        assert thrash_protect._tp.memory_predictor.zram is False


class TestForkBombSelector:
    """A runaway recursive shell script on 2026-10-16 built a chain of
    some 75 000 nested bash processes.  The kernel OOM killer never picked
    one of them (each was small, with oom_score_adj 0) and killed 54
    unrelated processes instead, while the per-process selectors froze
    an innocent process each tick.  See
    docs/incident-2026-10-16-fork-chain.md."""

    @staticmethod
    def _stat(pid, cmd, ppid, state="S"):
        return b"%d (%s) %s %d %d %d 0 -1 0 0 0 0 0 0 0 0 0 20 0 1 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0" % (
            pid,
            cmd.encode(),
            state.encode(),
            ppid,
            pid,
            pid,
        )

    def _scan(self, selector, procs):
        files = {"/proc/%d/stat" % pid: self._stat(pid, *p) for pid, p in procs.items()}
        mockup = FileMockup(files)
        with patch("thrash_protect.open", new=mockup.open):
            with patch("thrash_protect.glob.glob", return_value=list(files)):
                result = _real_fork_bomb_scan(selector)
        adjusted = {int(fn.split("/")[2]) for fn in mockup.file_mocks if fn.endswith("/oom_score_adj")}
        return result, adjusted

    def _run(self, procs, threshold=100, before=None):
        """procs: {pid: (cmd, ppid[, state])}.  Scans twice, first `before`
        (default: procs without the 100 highest pids, so families have
        grown), then procs.  Returns (result, set of pids whose
        oom_score_adj was written by the second scan)."""
        thrash_protect.init_config(argparse.Namespace(config=None, fork_bomb_threshold=threshold))
        if before is None:
            before = {pid: p for pid, p in procs.items() if pid <= max(procs) - 100}
        selector = thrash_protect.ForkBombProcessSelector()
        assert self._scan(selector, before) == (None, set())
        return self._scan(selector, procs)

    @staticmethod
    def _desktop():
        """tmux with twenty interactive shells, one of them running the chain root."""
        procs = {10: ("tmux: server", 1)}
        procs.update(dict.fromkeys(range(20, 40), ("bash", 10)))
        return procs

    def test_deep_chain_freezes_its_leaf(self):
        procs = self._desktop()
        procs[1000] = ("bash", 20)
        procs.update({pid: ("bash", pid - 1) for pid in range(1001, 1500)})
        result, adjusted = self._run(procs)
        assert result == (1499,)
        assert adjusted == set(range(20, 21)) | set(range(1000, 1500))

    def test_below_threshold_is_ignored(self):
        procs = self._desktop()
        procs.update({pid: ("bash", pid - 1) for pid in range(1001, 1050)})
        procs[1000] = ("bash", 20)
        assert self._run(procs) == (None, set())

    def test_interactive_shells_alone_are_no_fork_bomb(self):
        procs = self._desktop()
        procs.update(dict.fromkeys(range(100, 300), ("bash", 10)))
        assert self._run(procs, threshold=300) == (None, set())

    def test_wide_orphan_bomb_is_bounded(self):
        """`:(){ :|:& };:` orphans its processes to the subreaper."""
        procs = self._desktop()
        procs.update(dict.fromkeys(range(1000, 1400), (":", 1)))
        result, adjusted = self._run(procs)
        assert len(result) == thrash_protect.MAX_FORK_BOMB_FREEZE
        assert set(result) <= set(range(1000, 1400))
        assert adjusted == set(range(1000, 1400))

    def test_contained_chain_is_left_to_other_selectors(self):
        """Once the leaf is stopped the chain cannot grow; reporting it again
        would starve the other selectors."""
        procs = self._desktop()
        procs[1000] = ("bash", 20)
        procs.update({pid: ("bash", pid - 1) for pid in range(1001, 1499)})
        procs[1499] = ("bash", 1498, "T")
        assert self._run(procs)[0] is None

    def test_threshold_zero_disables(self):
        procs = self._desktop()
        procs[1000] = ("bash", 20)
        procs.update({pid: ("bash", pid - 1) for pid in range(1001, 1500)})
        assert self._run(procs, threshold=0) == (None, set())

    def test_config_default(self):
        thrash_protect.init_config(argparse.Namespace(config=None))
        assert thrash_protect.config.fork_bomb_threshold == 300

    @patch("thrash_protect.ForkBombProcessSelector.scan", return_value=(1499,))
    def test_global_selector_checks_fork_bombs_first(self, _scan):
        selector = thrash_protect.GlobalProcessSelector()
        selector.scan_method_count = 3
        for c in selector.collection:
            c.scan = MagicMock(return_value=(7,))
        assert selector.scan() == (1499,)
        assert selector.scan_method_count == 3
        for c in selector.collection:
            c.scan.assert_not_called()

    def _chain(self):
        procs = self._desktop()
        procs[1000] = ("bash", 20)
        procs.update({pid: ("bash", pid - 1) for pid in range(1001, 1500)})
        return procs

    def test_steady_family_is_no_fork_bomb(self):
        """A prefork server's pool is big but does not grow between scans."""
        procs = self._desktop()
        procs[500] = ("postgres", 1)
        procs.update(dict.fromkeys(range(501, 900), ("postgres", 500)))
        assert self._run(procs, before=procs) == (None, set())

    def test_first_sighting_waits_for_growth(self):
        assert self._run(self._chain(), before={}) == (None, set())

    def test_zombies_are_no_family(self):
        procs = self._desktop()
        procs[500] = ("worker", 10)
        procs.update(dict.fromkeys(range(501, 1000), ("worker", 500, "Z")))
        assert self._run(procs) == (None, set())

    def test_zombie_leaf_is_skipped(self):
        procs = self._chain()
        procs[1499] = ("bash", 1498, "Z")
        assert self._run(procs)[0] == (1498,)

    def test_cgroup_frozen_leaf_is_contained(self):
        frozen = "/sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/tmux-spawn-x.invalid.scope"
        thrash_protect._tp.frozen_cgroup_paths.add(frozen)
        with patch("thrash_protect.get_cgroup_path", side_effect=lambda pid: frozen if pid == 1499 else None):
            assert self._run(self._chain())[0] is None

    def test_nothing_left_after_filtering(self):
        procs = {1: ("systemd", 0), 5: ("systemd", 1), 6: ("kworker/0:1", 2)}
        assert self._run(procs, threshold=2, before={}) == (None, set())

    def test_gate_baseline_follows_a_shrinking_box(self):
        thrash_protect.init_config(argparse.Namespace(config=None, fork_bomb_threshold=100))
        selector = thrash_protect.ForkBombProcessSelector()
        selector.quiet_count = 10000
        procs = self._desktop()
        procs.update(dict.fromkeys(range(100, 500), ("cat", 10)))
        assert self._scan(selector, procs) == (None, set())
        assert selector.quiet_count == len(procs)

    @patch("thrash_protect.log_frozen")
    @patch("thrash_protect.time.sleep")
    @patch("thrash_protect.kill")
    def test_freeze_chases_descendants(self, kill, sleep, _log):
        """The leaf forks on between the scan and the SIGSTOP; once it is
        stopped, its descendants are stopped one by one."""
        children = {1499: "1500 ", 1500: "1501 1502 ", 1501: "", 1502: ""}
        files = {"/proc/%d/task/%d/children" % (p, p): c.encode() for p, c in children.items()}
        with patch("thrash_protect.open", new=FileMockup(files).open):
            with patch(
                "thrash_protect.glob.glob",
                side_effect=lambda pat: [f for f in files if f.startswith(pat.split("*")[0])],
            ):
                with patch("thrash_protect.should_use_cgroup_freeze", return_value=None):
                    frozen = thrash_protect.freeze_something(thrash_protect.ForkBombPids((1499,)))
        assert set(frozen) == {1499, 1500, 1501, 1502}
        assert {c.args[0] for c in kill.call_args_list} == {1499, 1500, 1501, 1502}
        sleep.assert_not_called()
        assert thrash_protect._tp.frozen_items == [("sigstop", frozen)]

    @patch("thrash_protect.log_unfrozen")
    @patch("thrash_protect.time.sleep")
    @patch("thrash_protect.kill")
    def test_unfreezing_many_pids_does_not_sleep(self, kill, sleep, _log):
        thrash_protect._tp.frozen_items = [("sigstop", tuple(range(1000, 1064)))]
        thrash_protect.unfreeze_something()
        assert kill.call_count == 64
        sleep.assert_not_called()

    def test_orphans_in_other_cgroups_are_separate(self):
        """A bash service started by systemd is an orphan of pid 1 like the
        chain's root; it must not join the chain's family (found on a test VM,
        where the test driver was frozen along with the chain)."""
        procs = self._desktop()
        procs[50] = ("bash", 1)
        procs[1000] = ("bash", 1)
        procs.update({pid: ("bash", pid - 1) for pid in range(1001, 1500)})
        cgroups = {50: "/sys/fs/cgroup/system.slice/other.service"}
        with patch(
            "thrash_protect.get_cgroup_path",
            side_effect=lambda pid: cgroups.get(pid, "/sys/fs/cgroup/system.slice/fb.service"),
        ):
            result, adjusted = self._run(procs)
        assert result == (1499,)
        assert 50 not in adjusted

    def test_hold_config_default(self):
        thrash_protect.init_config(argparse.Namespace(config=None))
        assert thrash_protect.config.fork_bomb_hold == 60

    @patch("thrash_protect.log_unfrozen")
    @patch("thrash_protect.log_frozen")
    @patch("thrash_protect.kill")
    @patch("thrash_protect.should_use_cgroup_freeze", return_value=None)
    @patch("thrash_protect.glob.glob", return_value=[])
    def test_fork_bomb_freeze_is_held(self, _glob, _cg, kill, _logf, _logu):
        """Resuming a fork bomb restarts it.  On a test VM every freeze was
        released after the OOM hold, and the chain grew on to an OOM."""
        thrash_protect.init_config(argparse.Namespace(config=None))
        with patch("thrash_protect.time.monotonic", return_value=1000.0):
            thrash_protect.freeze_something(thrash_protect.ForkBombPids((1499,)))
            thrash_protect.freeze_something((77,))
        with patch("thrash_protect.time.monotonic", return_value=1059.0):
            assert thrash_protect.unfreeze_something() == [77]
            assert thrash_protect.unfreeze_something() is None
            assert thrash_protect._tp.frozen_items == [("sigstop", (1499,))]
        with patch("thrash_protect.time.monotonic", return_value=1061.0):
            assert thrash_protect.unfreeze_something() == [1499]
        assert thrash_protect._tp.frozen_items == []

    def test_orphans_sharing_a_cgroup_form_one_family(self):
        procs = self._desktop()
        procs.update(dict.fromkeys(range(1000, 1400), (":", 1)))
        with patch("thrash_protect.get_cgroup_path", return_value="/sys/fs/cgroup/user.slice/bomb.scope"):
            result, adjusted = self._run(procs)
        assert len(result) == thrash_protect.MAX_FORK_BOMB_FREEZE
        assert adjusted == set(range(1000, 1400))

    def test_orphans_gone_before_cgroup_read_are_dropped(self):
        procs = self._desktop()
        procs.update(dict.fromkeys(range(1000, 1400), (":", 1)))
        cg = lambda pid: None if pid % 2 else "/sys/fs/cgroup/user.slice/bomb.scope"  # noqa: E731
        real_read = thrash_protect.ProcessSelector.readStat
        alive = lambda self, sfn: None if sfn in range(1001, 1400, 2) else real_read(self, sfn)  # noqa: E731
        with patch("thrash_protect.get_cgroup_path", side_effect=cg):
            with patch("thrash_protect.ProcessSelector.readStat", new=alive):
                result, adjusted = self._run(procs)
        assert adjusted == set(range(1000, 1400, 2))

    def test_cgroups_read_only_for_big_orphan_groups(self):
        """Every service is an orphan of init; reading all their cgroups on
        every scan would double the cost of a scan."""
        procs = self._desktop()
        procs.update({pid: ("svc%d" % pid, 1) for pid in range(100, 300)})
        procs[1000] = ("bash", 20)
        procs.update({pid: ("bash", pid - 1) for pid in range(1001, 1500)})
        with patch("thrash_protect.get_cgroup_path", return_value=None) as cg:
            self._run(procs)
        assert cg.call_count == 0

    @patch("thrash_protect.log_frozen")
    @patch("thrash_protect.kill")
    @patch("thrash_protect.freeze_cgroup", return_value=True)
    @patch(
        "thrash_protect.should_use_cgroup_freeze",
        return_value="/sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/tmux-spawn-x.invalid.scope",
    )
    @patch("thrash_protect.glob.glob", return_value=[])
    def test_fork_bomb_in_tmux_is_not_cgroup_frozen(self, _glob, _cg, freeze_cgroup, kill, _log):
        """The tmux scope holds every pane of the server, including the one
        the operator would kill the fork bomb from."""
        thrash_protect.init_config(argparse.Namespace(config=None))
        thrash_protect.freeze_something(thrash_protect.ForkBombPids((1499,)))
        freeze_cgroup.assert_not_called()
        kill.assert_called_once_with(1499, signal.SIGSTOP)

    def _freeze_two(self, kill_patch_ok=True):
        thrash_protect.init_config(argparse.Namespace(config=None))
        with patch("thrash_protect.time.monotonic", return_value=1000.0):
            thrash_protect.freeze_something(thrash_protect.ForkBombPids((1499,)))
            thrash_protect.freeze_something((77,))

    @patch("thrash_protect.log_unfrozen")
    @patch("thrash_protect.log_frozen")
    @patch("thrash_protect.kill")
    @patch("thrash_protect.should_use_cgroup_freeze", return_value=None)
    @patch("thrash_protect.glob.glob", return_value=[])
    def test_held_and_blacklisted(self, _glob, _cg, kill, _logf, _logu):
        """The deadlock guard may force out a blacklisted item, never a held one."""
        self._freeze_two()
        thrash_protect._tp.freeze_blacklist.should_skip_unfreeze = lambda pids: pids == (77,)
        with patch("thrash_protect.time.monotonic", return_value=1010.0):
            assert thrash_protect.unfreeze_something() == [77]
            assert thrash_protect.unfreeze_something() is None

    @patch("thrash_protect.log_frozen")
    @patch("thrash_protect.kill")
    @patch("thrash_protect.should_use_cgroup_freeze", return_value=None)
    @patch("thrash_protect.glob.glob", return_value=[])
    def test_refreeze_keeps_the_deadline(self, _glob, _cg, kill, _log):
        self._freeze_two()
        with patch("thrash_protect.time.monotonic", return_value=1050.0):
            thrash_protect.freeze_something(thrash_protect.ForkBombPids((1499,)))
        assert thrash_protect._tp.held_until == {("sigstop", (1499,)): 1060.0}

    @patch("thrash_protect.unlink")
    @patch("thrash_protect.log_frozen")
    @patch("thrash_protect.kill")
    @patch("thrash_protect.should_use_cgroup_freeze", return_value=None)
    @patch("thrash_protect.glob.glob", return_value=[])
    def test_cleanup_and_reset_drop_holds(self, _glob, _cg, kill, _log, _unlink):
        self._freeze_two()
        thrash_protect._tp.cleanup()
        assert thrash_protect._tp.held_until == {}
        self._freeze_two()
        thrash_protect._tp.reset()
        assert thrash_protect._tp.held_until == {}


class TestProcessGroupSelector:
    """On 2026-08-09 a `find | xargs -n100 grep` scan respawned its grep
    every 100 files.  The top faulting pid was a moving target that exited
    before it could be signalled, so the per-pid selectors fell through to
    long-lived services.  Rolling the fault counts up to the process group,
    reaped children included, finds the job.  See
    docs/incident-2026-08-09-io-starvation.md, fix 4."""

    @staticmethod
    def _init(**kwargs):
        ## these processes have no terminal, so the shell above the job goes by name
        kwargs.setdefault("cmd_jobctrllist", ["bash", "sudo"])
        ## the fault floor follows the swap type, so not the host's
        kwargs.setdefault("storage_type", "hdd")
        thrash_protect.init_config(argparse.Namespace(config=None, **kwargs))

    @pytest.fixture(autouse=True)
    def _default_config(self):
        ## config is module state; another test may have left pgroup_share at 0
        self._init()

    @staticmethod
    def _stat(pid, cmd, ppid, pgrp, majflt=0, cmajflt=0, state="S"):
        return b"%d (%s) %s %d %d %d 0 -1 0 0 0 %d %d 0 0 0 0 20 0 1 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0" % (
            pid,
            cmd.encode(),
            state.encode(),
            ppid,
            pgrp,
            pgrp,
            majflt,
            cmajflt,
        )

    def _files(self, procs):
        """procs: {pid: (cmd, ppid, pgrp, majflt[, cmajflt[, state]])}"""
        return {"/proc/%d/stat" % pid: self._stat(pid, *p) for pid, p in procs.items()}

    def _scan(self, selector, procs, scan=None):
        files = self._files(procs)
        with patch("thrash_protect.open", new=FileMockup(files).open):
            with patch("thrash_protect.glob.glob", return_value=list(files)):
                return (scan or selector.scan)()

    @staticmethod
    def _before():
        """A batch job in group 400 next to postgres and an idle desktop
        shell.  The job's pipeline is find | xargs grep, run by a script."""
        return {
            100: ("bash", 1, 100, 10),
            300: ("postgres", 1, 300, 1000),
            301: ("postgres", 300, 300, 1000),
            400: ("scan.sh", 100, 400, 5),
            401: ("find", 400, 400, 50),
            402: ("xargs", 400, 400, 0, 0),
            410: ("grep", 402, 400, 80),
        }

    @classmethod
    def _after(cls):
        """One scan later: grep 410 has been reaped by xargs (its faults now
        count in xargs' cmajflt) and replaced by grep 420.  postgres 301 is
        the single biggest faulter among the processes that are alive."""
        procs = cls._before()
        del procs[410]
        procs[301] = ("postgres", 300, 300, 1300)
        procs[401] = ("find", 400, 400, 90)
        procs[402] = ("xargs", 400, 400, 0, 5000)
        procs[420] = ("grep", 402, 400, 200)
        return procs

    def _run(self, before=None, after=None):
        selector = thrash_protect.ProcessGroupProcessSelector()
        assert self._scan(selector, before or self._before()) is None
        return self._scan(selector, after or self._after())

    def test_per_pid_selector_falls_through_to_postgres(self):
        """Control: the existing per-pid view picks the innocent bystander."""
        selector = thrash_protect.PageFaultingProcessSelector()
        self._scan(selector, self._before())
        assert self._scan(selector, self._after()) == (301,)

    def test_respawning_job_group_is_selected(self):
        """The parent group is selected, parents first, not a transient child."""
        result = self._run()
        assert tuple(result) == (100, 400, 401, 402, 420)

    def test_jobctrl_shell_is_paced_group_is_not(self):
        result = self._run()
        assert isinstance(result, thrash_protect.ProcessGroupPids)
        assert result.paced == 1

    def test_first_scan_only_primes(self):
        selector = thrash_protect.ProcessGroupProcessSelector()
        assert self._scan(selector, self._after()) is None

    def test_stale_sample_only_primes(self):
        selector = thrash_protect.ProcessGroupProcessSelector()
        self._scan(selector, self._before())
        selector.sampled_at -= thrash_protect.PGROUP_SAMPLE_MAX_AGE + 1
        assert self._scan(selector, self._after()) is None

    def test_distributed_demand_is_left_to_other_selectors(self):
        """No group above the share: demand is spread, nobody is a culprit."""
        before = self._before()
        after = self._after()
        after[301] = ("postgres", 300, 300, 1000 + 3000)
        before[500] = ("java", 1, 500, 0)
        after[500] = ("java", 1, 500, 3000)
        assert self._run(before, after) is None

    @staticmethod
    def _idle_session(faults):
        """An idle session that faulted `faults` times while the real
        culprit was frozen, the only group to fault at all."""
        before = {100: ("bash", 1, 100, 10), 200: ("claude", 1, 200, 50)}
        after = {100: ("bash", 1, 100, 10), 200: ("claude", 1, 200, 50 + faults)}
        return before, after

    def test_a_handful_of_faults_selects_nothing(self):
        """Seen on a laptop with SSD swap: while the real culprit was frozen,
        an idle session's group caused 100% of 6 major faults and was
        frozen.  A group must fault at the rate that counts as thrashing."""
        self._init(storage_type="ssd")
        assert thrash_protect.config.swap_page_threshold == 64
        assert self._run(*self._idle_session(6)) is None
        assert tuple(self._run(*self._idle_session(65))) == (200,)

    def test_the_floor_grows_with_the_sample_age(self):
        """Outside a cooldown the sample can be up to a minute old.  An idle
        session faulting once a second must not pass over 30 s."""
        selector = thrash_protect.ProcessGroupProcessSelector()
        before, after = self._idle_session(30)
        self._scan(selector, before)
        selector.sampled_at -= 30
        assert self._scan(selector, after) is None
        ## 30 s is 60 intervals of 0.5 s, at 4 pages each on HDD
        selector = thrash_protect.ProcessGroupProcessSelector()
        before, after = self._idle_session(250)
        self._scan(selector, before)
        selector.sampled_at -= 30
        assert tuple(self._scan(selector, after)) == (200,)

    def test_zram_floor_is_the_thrash_trigger(self):
        """zram thrashes at 512 pages a tick: a group causing 1000 faults
        in one is a culprit, not noise."""
        self._init(storage_type="zram")
        assert tuple(self._run(*self._idle_session(1000))) == (200,)

    def test_share_zero_disables(self):
        self._init(pgroup_share=0)
        assert self._run() is None

    def test_config_default(self):
        thrash_protect.init_config(argparse.Namespace(config=None))
        assert thrash_protect.config.pgroup_share == 50.0

    def test_group_with_never_freeze_member_is_skipped(self):
        before = self._before()
        after = self._after()
        before[403] = after[403] = ("systemd", 400, 400, 0)
        assert self._run(before, after) is None

    def test_own_group_is_skipped(self):
        own = thrash_protect.getpid()
        before = self._before()
        after = self._after()
        before[own] = after[own] = ("thrash-protect", 400, 400, 0)
        assert self._run(before, after) is None

    def test_frozen_members_are_left_out(self):
        after = self._after()
        after[401] = ("find", 400, 400, 90, 0, "T")
        assert tuple(self._run(after=after)) == (100, 400, 402, 420)

    def test_fully_frozen_group_is_skipped(self):
        after = {
            pid: (*p[:3], p[3], p[4] if len(p) > 4 else 0, "T") if p[2] == 400 else p
            for pid, p in self._after().items()
        }
        assert self._run(after=after) is None

    def test_member_count_is_capped(self):
        before = self._before()
        after = self._after()
        for pid in range(1000, 1200):
            before[pid] = ("grep", 402, 400, 0)
            after[pid] = ("grep", 402, 400, 10)
        result = self._run(before, after)
        assert len(result) == thrash_protect.MAX_FORK_BOMB_FREEZE + result.paced
        assert tuple(result[:4]) == (100, 400, 401, 402)

    def test_whitelisted_member_weights_the_whole_group(self):
        """A job holding the window manager is not frozen for causing most
        of the faults: the whole group's score is divided by
        whitelist_score_divider."""
        before = self._before()
        after = self._after()
        before[403] = after[403] = ("openbox", 400, 400, 0)
        assert self._run(before, after) is None

    def test_whitelisted_group_is_frozen_when_overwhelming(self):
        """Whitelisting does not make a group ineligible: one causing more
        than whitelist_score_divider times all the other faults is frozen,
        the whitelisted member included."""
        before = self._before()
        after = self._after()
        before[403] = after[403] = ("openbox", 400, 400, 0)
        ## 5240 faults in the job against 50 for postgres
        after[301] = ("postgres", 300, 300, 1050)
        result = self._run(before, after)
        assert result is not None and 403 in result

    def test_job_control_shell_does_not_weight_the_group_down(self):
        """A job run as `bash scan.sh` holds a shell in its group.  Shells are
        whitelisted, but a shell in the group says nothing about the group
        being the desktop: it is still frozen like any other job."""
        self._init(cmd_whitelist=["bash", "openbox"])
        before = self._before()
        after = self._after()
        before[400] = after[400] = ("bash", 100, 400, 5)
        result = self._run(before, after)
        assert result is not None and 400 in result

    def test_login_shell_in_the_group_does_not_weight_it_down_either(self):
        self._init(cmd_whitelist=["bash", "openbox"])
        before = self._before()
        after = self._after()
        before[400] = after[400] = ("-bash", 100, 400, 5)
        result = self._run(before, after)
        assert result is not None and 400 in result

    def test_shell_does_not_need_to_be_listed_not_to_weight_it_down(self):
        """/etc/shells says what a shell is, not cmd_jobctrllist, which holds only sudo by default.
        It is read once: a read during a thrash may wait for the disk."""
        self._init(cmd_whitelist=["mysh", "openbox"], cmd_jobctrllist=["sudo"])
        before = self._before()
        after = self._after()
        before[400] = after[400] = ("mysh", 100, 400, 5)
        with patch("thrash_protect.get_shells_from_etc", return_value=["mysh"]) as get_shells:
            selector = thrash_protect.ProcessGroupProcessSelector()
            assert get_shells.call_count == 1
            self._scan(selector, before)
            result = self._scan(selector, after)
            assert get_shells.call_count == 1
        assert result is not None and 400 in result

    def test_whitelisted_member_is_not_divided_twice(self):
        before = self._before()
        after = self._after()
        before[403] = ("openbox", 400, 400, 0)
        after[403] = ("openbox", 400, 400, 6000)
        after[402] = ("xargs", 400, 400, 0, 0)
        after[301] = ("postgres", 300, 300, 1050)
        result = self._run(before, after)
        assert result is not None and 403 in result

    @staticmethod
    def _spread():
        """Demand spread over three groups: postgres and make with 4000
        faults each, java with 300 (3.6 %)."""
        before = {
            300: ("postgres", 1, 300, 0),
            500: ("java", 1, 500, 0),
            600: ("make", 1, 600, 0),
        }
        after = {
            300: ("postgres", 1, 300, 4000),
            500: ("java", 1, 500, 300),
            600: ("make", 1, 600, 4000),
        }
        return before, after

    def test_blacklist_does_not_pass_the_gate(self):
        """The share is of raw faults; the blacklist multiplier would let a
        group with 3.6 % of them pass 50 %."""
        self._init(cmd_blacklist=["java"])
        assert self._run(*self._spread()) is None

    def test_blacklist_ranks_groups_above_the_share(self):
        """Among groups above the share, the blacklisted one is chosen."""
        self._init(cmd_blacklist=["java"], pgroup_share=30)
        before, after = self._spread()
        after[500] = ("java", 1, 500, 3000)
        after[600] = ("make", 1, 600, 1000)
        assert tuple(self._run(before, after)) == (500,)

    def test_reaped_child_is_not_counted_twice(self):
        """A long-lived child reaped by its parent shows up in the parent's
        cmajflt with all the faults of its life, which earlier scans have
        already counted for the child's own group."""
        before = {
            300: ("postgres", 1, 300, 0),
            500: ("code", 1, 500, 100),
            600: ("rg", 500, 600, 50000),
            700: ("java", 1, 700, 0),
        }
        after = {
            300: ("postgres", 1, 300, 300),
            500: ("code", 1, 500, 100, 50010),
            700: ("java", 1, 700, 300),
        }
        assert self._run(before, after) is None

    def test_update_samples_during_cooldown(self):
        """The round-robin seldom reaches the selector twice within
        PGROUP_SAMPLE_MAX_AGE, so update() samples while the box is
        cooling down, and the scan after a re-clog has a delta to act on."""
        gps = thrash_protect.GlobalProcessSelector()
        prev = MagicMock(pagefaults=0, cooldown_counter=3)
        cur = MagicMock(pagefaults=0, cooldown_counter=3, unfrozen_pid=[999])
        with (
            patch.object(gps.fork_bomb_selector, "scan", return_value=None),
            patch.object(thrash_protect.CgroupPressureProcessSelector, "scan", return_value=None),
            patch.object(thrash_protect.OOMScoreProcessSelector, "scan", return_value=(301,)),
            patch("thrash_protect.get_all_frozen_pids", return_value=[]),
        ):
            self._scan(None, self._before(), scan=lambda: gps.update(prev, cur))
            result = self._scan(None, self._after(), scan=gps.scan)
        assert tuple(result) == (100, 400, 401, 402, 420)

    def test_update_does_not_sample_twice_in_a_tick(self):
        selector = thrash_protect.ProcessGroupProcessSelector()
        self._scan(selector, self._before())
        cur = MagicMock(pagefaults=0, cooldown_counter=3)
        with patch("thrash_protect.glob.glob") as glob:
            selector.update(MagicMock(pagefaults=0), cur)
        glob.assert_not_called()

    def test_selector_in_global_collection(self):
        selector_types = [type(s).__name__ for s in thrash_protect.GlobalProcessSelector().collection]
        assert (
            selector_types.index("ProcessGroupProcessSelector")
            == selector_types.index("CgroupPressureProcessSelector") + 1
        )

    @patch("thrash_protect.log_frozen")
    @patch("thrash_protect.log_unfrozen")
    @patch("thrash_protect.time.sleep")
    @patch("thrash_protect.kill")
    def test_only_the_shell_chain_is_paced(self, kill, sleep, _unfrozen, _frozen):
        """Pacing every member would stall the loop for a tick per member,
        which check_delay() reads as thrashing."""
        pids = thrash_protect.ProcessGroupPids((100, 400, 401, 402, 420))
        pids.paced = 1
        tp = thrash_protect._tp
        with patch("thrash_protect.should_use_cgroup_freeze", return_value=None):
            assert tp.freeze_something(pids) == pids
        assert [c.args for c in kill.call_args_list] == [(pid, signal.SIGSTOP) for pid in pids]
        assert sleep.call_count == 1
        kill.reset_mock()
        sleep.reset_mock()
        resumed = tp.unfreeze_something()
        assert [c.args for c in kill.call_args_list] == [(pid, signal.SIGCONT) for pid in reversed(pids)]
        ## after the group, before the shell
        assert sleep.call_count == 2
        ## kept for LastFrozenProcessSelector, which refreezes it as such
        assert isinstance(resumed, thrash_protect.ProcessGroupPids) and resumed.paced == 1

    @staticmethod
    def _members(stats):
        procstat = thrash_protect.ProcessSelector.procstat
        table = {pid: procstat("x", "S", 0, 1, pgrp) for pid, pgrp in stats.items()}
        return patch.object(thrash_protect.ProcessSelector, "readStat", side_effect=lambda pid: table.get(pid))

    @patch("thrash_protect.log_frozen")
    @patch("thrash_protect.log_unfrozen")
    @patch("thrash_protect.time.sleep")
    @patch("thrash_protect.kill")
    def test_refreeze_skips_reused_pids(self, kill, _sleep, _unfrozen, _frozen):
        """A stored group is refrozen later: a member that has exited may by
        then be an unrelated process with the same pid."""
        pids = thrash_protect.ProcessGroupPids((100, 400, 401, 402, 420))
        pids.paced = 1
        pids.pgid = 400
        tp = thrash_protect._tp
        ## 401 is an unrelated process now, 420 is gone
        with self._members({100: 100, 400: 400, 401: 777, 402: 400}):
            with patch("thrash_protect.should_use_cgroup_freeze", return_value=None):
                tp.freeze_something(pids)
            assert [c.args for c in kill.call_args_list] == [(pid, signal.SIGSTOP) for pid in (100, 400, 402)]
            kill.reset_mock()
            tp.unfreeze_something()
            assert [c.args for c in kill.call_args_list] == [(pid, signal.SIGCONT) for pid in (402, 400, 100)]

    @patch("thrash_protect.log_frozen")
    @patch("thrash_protect.time.sleep")
    @patch("thrash_protect.kill")
    def test_refreeze_of_a_vanished_group_stops_nothing(self, kill, _sleep, _frozen):
        """Without members left, the job-control shell is not stopped alone."""
        pids = thrash_protect.ProcessGroupPids((100, 400, 401))
        pids.paced = 1
        pids.pgid = 400
        tp = thrash_protect._tp
        with self._members({100: 100, 401: 777}):
            with patch("thrash_protect.should_use_cgroup_freeze", return_value=None):
                assert tp.freeze_something(pids) == ()
        kill.assert_not_called()
        assert tp.frozen_items == []

    def test_blacklist_keeps_the_pacing(self):
        """BlacklistProcessSelector hands back the key it was given."""
        pids = thrash_protect.ProcessGroupPids((100, 400, 401))
        pids.paced = 1
        blacklist = thrash_protect.FreezeBlacklist()
        blacklist.add(pids)
        with patch.object(
            thrash_protect.ProcessSelector,
            "readStat",
            return_value=thrash_protect.ProcessSelector.procstat("x", "S", 0, 1),
        ):
            selected = thrash_protect.BlacklistProcessSelector(blacklist).scan()
        assert isinstance(selected, thrash_protect.ProcessGroupPids) and selected.paced == 1

    @patch("thrash_protect.log_frozen")
    @patch("thrash_protect.log_unfrozen")
    @patch("thrash_protect.unlink")
    @patch("thrash_protect.time.sleep")
    @patch("thrash_protect.kill")
    @pytest.mark.parametrize("resume", ["unfreeze_something", "cleanup"])
    def test_the_shell_is_resumed_when_the_group_is_gone(self, kill, _sleep, _unlink, _unfrozen, _frozen, resume):
        """The OOM killer may take the suspended group, but not the shell above it."""
        pids = thrash_protect.ProcessGroupPids((100, 400, 401))
        pids.paced = 1
        pids.pgid = 400
        tp = thrash_protect._tp
        with self._members({100: 100, 400: 400, 401: 400}):
            with patch("thrash_protect.should_use_cgroup_freeze", return_value=None):
                tp.freeze_something(pids)
        kill.reset_mock()
        with self._members({100: 100}):
            getattr(tp, resume)()
        assert [c.args for c in kill.call_args_list] == [(100, signal.SIGCONT)]


## Runs the real main() with everything that detects and selects replaced:
## the only processes it can suspend are the ones named on the command line,
## and the "cgroup" is an ordinary directory.
STOP_DRIVER = """
import os, signal, sys
import thrash_protect as tp

signal_at, cgroup, in_cgroup, *group = sys.argv[1:7]
del sys.argv[1:7]
in_cgroup = int(in_cgroup)
group = tp.ProcessGroupPids(map(int, group))
group.pgid = group[0]
todo = [group, (in_cgroup,)]
allowed = {*group, in_cgroup}

def stop_me(point):
    if point == signal_at:
        os.kill(os.getpid(), signal.SIGTERM)

def kill(pid, sig):
    assert pid in allowed
    os.kill(pid, sig)
    stop_me(signal.Signals(sig).name)

class Selector:
    def scan(self):
        return todo.pop(0)
    def update(self, prev, cur):
        pass

write_log_entry = tp._write_log_entry
def log(*args):
    write_log_entry(*args)
    stop_me("log")

tp.kill = kill
tp._write_log_entry = log
tp.should_use_cgroup_freeze = lambda pid: cgroup if pid == in_cgroup else None
tp.SystemState.check_thrashing = lambda self, prev: bool(todo)
tp._tp.may_unfreeze = lambda cooldown: signal_at == "SIGCONT"
init_config = tp.init_config
def init(args):
    init_config(args)
    ## init_config() makes a real selector
    tp._tp.process_selector = Selector()

tp.init_config = init
tp.main()
"""


class TestStop:
    """A stopped daemon leaves nothing suspended, whenever the signal comes."""

    @pytest.fixture
    def victims(self):
        """A process group of three, and one process outside it."""
        procs = [subprocess.Popen(["sleep", "300"], preexec_fn=lambda: os.setpgid(0, 0))]
        try:
            leader = procs[0].pid
            for _ in range(2):
                procs.append(subprocess.Popen(["sleep", "300"], preexec_fn=lambda: os.setpgid(0, leader)))
            procs.append(subprocess.Popen(["sleep", "300"], start_new_session=True))
            yield [p.pid for p in procs]
        finally:
            for p in procs:
                p.kill()
                p.wait()

    @pytest.fixture
    def start(self, victims, tmp_path):
        (tmp_path / "cgroup").mkdir()
        (tmp_path / "config.json").write_text("{}")
        procs = []

        def start(signal_at="", **kwargs):
            *group, in_cgroup = victims
            args = [signal_at, tmp_path / "cgroup", in_cgroup, *group]
            args += ["--config", tmp_path / "config.json", "--no-oom-protection"]
            ## far longer than _finish() waits
            args += ["--interval", "600"]
            args += ["--log-file", tmp_path / "log", "--state-file", tmp_path / "state"]
            ## pytest itself may have been started with some of them ignored
            kwargs.setdefault(
                "preexec_fn",
                lambda: [signal.signal(s, signal.SIG_DFL) for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)],
            )
            procs.append(
                subprocess.Popen(
                    [sys.executable, "-c", STOP_DRIVER, *map(str, args)],
                    cwd=Path(__file__).parent.parent,
                    stderr=subprocess.PIPE,
                    text=True,
                    **kwargs,
                )
            )
            return procs[0]

        yield start
        for p in procs:
            p.kill()
            p.communicate()

    @staticmethod
    def _wait_for(condition):
        deadline = time.monotonic() + 15
        while not condition():
            assert time.monotonic() < deadline
            time.sleep(0.02)

    @staticmethod
    def _suspended(pids):
        return [pid for pid in pids if thrash_protect.ProcessSelector().readStat(pid).state == "T"]

    def _wait_for_freeze(self, victims, tmp_path):
        self._wait_for((tmp_path / "state.cgroups").exists)
        self._wait_for(lambda: self._suspended(victims) == victims[:3])
        assert (tmp_path / "cgroup" / "cgroup.freeze").read_text() == "1"

    def _finish(self, daemon, victims, tmp_path, status=0):
        _, err = daemon.communicate(timeout=15)
        assert daemon.returncode == status, err
        self._wait_for(lambda: not self._suspended(victims))
        cgroup_freeze = tmp_path / "cgroup" / "cgroup.freeze"
        assert not cgroup_freeze.exists() or cgroup_freeze.read_text() == "0"
        assert not (tmp_path / "state").exists()
        assert not (tmp_path / "state.cgroups").exists()

    @pytest.mark.parametrize("signum, status", [(signal.SIGTERM, 0), (signal.SIGINT, 130), (signal.SIGHUP, 129)])
    def test_stop_during_a_freeze(self, start, victims, tmp_path, signum, status):
        daemon = start()
        self._wait_for_freeze(victims, tmp_path)
        daemon.send_signal(signum)
        self._finish(daemon, victims, tmp_path, status)

    @pytest.mark.parametrize("signal_at", ["SIGSTOP", "log", "SIGCONT"])
    def test_stop_at_any_point(self, start, victims, tmp_path, signal_at):
        """The signal comes after the first SIGSTOP, before its bookkeeping; between
        the log entry and the state file; or after every SIGCONT, those of the
        cleanup included."""
        self._finish(start(signal_at), victims, tmp_path)

    @pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGHUP])
    def test_an_ignored_signal_stays_ignored(self, start, victims, tmp_path, signum):
        """A shell script starts its background jobs without SIGINT, nohup without SIGHUP."""
        daemon = start(preexec_fn=lambda: signal.signal(signum, signal.SIG_IGN))
        self._wait_for_freeze(victims, tmp_path)
        daemon.send_signal(signum)
        time.sleep(0.3)
        assert daemon.poll() is None
        daemon.terminate()
        self._finish(daemon, victims, tmp_path)

    @pytest.mark.parametrize("kind", ["chain", "group", "fork bomb"])
    def test_a_stop_ends_the_freeze(self, kind):
        """Without the pause between them, the shell would see its job stop."""
        tp = thrash_protect._tp
        pids = (100, 400, 401)
        if kind == "group":
            pids = thrash_protect.ProcessGroupPids(pids)
            pids.paced = 1
        elif kind == "fork bomb":
            pids = thrash_protect.ForkBombPids(pids)

        def stop(pid, sig):
            tp.stop_signal = signal.SIGTERM

        with (
            patch("thrash_protect.kill", side_effect=stop) as kill,
            patch("thrash_protect.should_use_cgroup_freeze", return_value=None),
            patch("thrash_protect.stop_descendants", return_value=[]) as stop_descendants,
            patch("thrash_protect.log_frozen"),
            patch("thrash_protect._update_frozen_pid_file"),
            patch("thrash_protect.unlink"),
        ):
            tp.freeze_something(pids)
            assert [c.args for c in kill.call_args_list] == [(100, signal.SIGSTOP)]
            stop_descendants.assert_not_called()
            kill.reset_mock()
            tp.cleanup()
            assert (100, signal.SIGCONT) in [c.args for c in kill.call_args_list]

    def test_nothing_is_frozen_once_a_stop_is_requested(self):
        """The signal may come while the processes are scanned."""
        thrash_protect._tp.stop_signal = signal.SIGTERM
        with (
            patch("thrash_protect.kill") as kill,
            patch("thrash_protect.freeze_cgroup") as freeze_cgroup,
            patch("thrash_protect.log_frozen"),
        ):
            assert thrash_protect.freeze_something((100, 400)) == ()
        kill.assert_not_called()
        freeze_cgroup.assert_not_called()

    def test_a_hanging_ps_is_given_up(self, tmp_path, monkeypatch):
        """It would hold up the stop, and everything else."""
        ps = tmp_path / "ps"
        ps.write_text("#!/bin/sh\nexec sleep 10\n")
        ps.chmod(0o755)
        monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
        start = time.monotonic()
        assert thrash_protect.get_process_info(100) == "problem fetching process information"
        assert time.monotonic() - start < 5

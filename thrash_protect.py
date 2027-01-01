#!/usr/bin/python3
from __future__ import annotations

### Simple-Stupid user-space program protecting a linux host from thrashing.
### See the README for details.
### Project home: https://github.com/tobixen/thrash-protect

### This was a rapid prototype implementation.  I was considering to implement in C.
### While I have been considering this, Moore's Law has made it pretty moot.

__version__ = "DEVELOPMENT"  # Replaced by Makefile during standalone install
## The stamp goes first: a dist-info left behind by a removed package
## would otherwise report that package's version.
if __version__ == "DEVELOPMENT":
    try:
        from importlib.metadata import version as _metadata_version

        __version__ = _metadata_version("thrash-protect")
    except Exception:
        pass

__author__ = "Tobias Brox"
__copyright__ = "Copyright 2013-2026, Tobias Brox"
__license__ = "GPL"
__maintainer__ = "Tobias Brox"
__email__ = "tobias@redpill-linpro.com"
__product__ = "thrash-protect"

import argparse
import configparser
import glob
import json
import logging
import os
import random  ## for the test_mode
import re
import signal
import sys
import time
from collections import deque, namedtuple
from datetime import datetime
from os import getenv, getpid, getppid, kill, unlink
from subprocess import TimeoutExpired, check_output
from typing import Any, Callable

# Optional imports with graceful fallback
try:
    import yaml

    HAS_YAML = True
except ImportError:
    HAS_YAML = False

try:
    import tomllib  # Python 3.11+

    HAS_TOML = True
except ImportError:
    try:
        import tomli as tomllib  # Fallback for older Python

        HAS_TOML = True
    except ImportError:
        HAS_TOML = False


#########################
## Configuration section
#########################

# Default config file search paths (in order of preference)
CONFIG_SEARCH_PATHS = [
    "/etc/thrash-protect.yaml",
    "/etc/thrash-protect.yml",
    "/etc/thrash-protect.toml",
    "/etc/thrash-protect.json",
    "/etc/thrash-protect.conf",
]

# Static whitelist - processes that should always be protected.  Matched exactly
# against the kernel's process name, which is cut at 15 characters and may be
# set by the program itself.
STATIC_WHITELIST = [
    # SSH/terminals
    "sshd",
    "sshd-session",  # OpenSSH 9.8+: one per connection
    "sshd-auth",  # OpenSSH 10+: while logging in
    "ssh",
    "xterm",
    "rxvt",
    "urxvt",
    "alacritty",
    "kitty",
    "foot",
    # Multiplexers
    "screen",
    "SCREEN",
    "tmux",
    "tmux: server",
    "tmux: client",
    # X11
    "xinit",
    "X",
    "Xorg",
    "Xorg.bin",
    "Xwayland",
    # Wayland compositors
    "sway",
    "wayfire",
    "hyprland",
    "Hyprland",
    # Window managers
    "spectrwm",
    "i3",
    "dwm",
    "openbox",
    "awesome",
    "bspwm",
    # Desktop environments
    "gnome-shell",
    "kwin_x11",
    "kwin_wayland",
    "plasmashell",
    "xfce4-session",
    "waybar",
    "wireplumber",
    "pipewire",
    "swaync",
    "swayidle",
    "dbus-broker",
    # System
    "systemd-journal",
    "systemd-logind",
    "polkitd",
    "dbus-daemon",
    "kthreadd",
    "login",
    "supervisord",
]


# Defaults of log_file and state_file; for the cgroup list, see cgroup_state_file()
LOG_FILE = "/var/log/thrash-protect.log"
FROZEN_PID_FILE = "/tmp/thrash-protect-frozen-pid-list"
FROZEN_CGROUP_FILE = "/tmp/thrash-protect-frozen-cgroup-list"


def get_shells_from_etc() -> list[str]:
    """Read shell basenames from /etc/shells."""
    try:
        shells = set()
        with open("/etc/shells") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                basename = line.rsplit("/", 1)[-1]
                if basename:
                    shells.add(basename)
        return list(shells) if shells else ["bash", "sh", "zsh", "fish"]
    except (FileNotFoundError, PermissionError, OSError):
        return ["bash", "sh", "zsh", "fish"]


def get_default_whitelist() -> list[str]:
    """Static whitelist + all shells from /etc/shells."""
    shells = get_shells_from_etc()
    return list(set(STATIC_WHITELIST + shells))


def get_default_jobctrllist() -> list[str]:
    """sudo.  Shells doing job control are recognised without being listed,
    see ProcessSelector._does_job_control()."""
    return ["sudo"]


def _parse_bool(value: bool | int | str) -> bool:
    """Parse boolean from string."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return bool(value)
    return str(value).lower() in ("true", "yes", "1", "on")


def _parse_list(value: list[str] | str | None) -> list[str]:
    """Parse space-separated list."""
    if isinstance(value, list):
        return value
    if not value or not str(value).strip():
        return []
    return str(value).split()


def _parse_path(value: str | None) -> str:
    """Parse a file name.  Refuses an empty or relative one: from a file or the environment, the default is kept."""
    if not value or not os.path.isabs(str(value)):
        raise ValueError("not an absolute path")
    return str(value)


def _path_argument(value: str) -> str:
    """`_parse_path` for argparse, which shows the message of its own exception only."""
    try:
        return _parse_path(value)
    except ValueError as e:
        raise argparse.ArgumentTypeError(f"{e}: {value!r}") from None


# Unified configuration schema
# Each entry: config_key -> (type_converter, env_var_name, file_key_aliases)
CONFIG_SCHEMA = {
    "debug_logging": (_parse_bool, "THRASH_PROTECT_DEBUG_LOGGING", ["debug-logging"]),
    "debug_checkstate": (_parse_bool, "THRASH_PROTECT_DEBUG_CHECKSTATE", ["debug-checkstate"]),
    "interval": (float, "THRASH_PROTECT_INTERVAL", []),
    "swap_page_threshold": (int, "THRASH_PROTECT_SWAP_PAGE_THRESHOLD", ["swap-page-threshold"]),
    "pgmajfault_scan_threshold": (int, "THRASH_PROTECT_PGMAJFAULT_SCAN_THRESHOLD", ["pgmajfault-scan-threshold"]),
    "use_psi": (_parse_bool, "THRASH_PROTECT_USE_PSI", ["use-psi"]),
    "psi_threshold": (float, "THRASH_PROTECT_PSI_THRESHOLD", ["psi-threshold"]),
    "psi_swap_floor": (int, "THRASH_PROTECT_PSI_SWAP_FLOOR", ["psi-swap-floor"]),
    "io_pressure_veto": (_parse_bool, "THRASH_PROTECT_IO_PRESSURE_VETO", ["io-pressure-veto"]),
    "io_pressure_threshold": (float, "THRASH_PROTECT_IO_PRESSURE_THRESHOLD", ["io-pressure-threshold"]),
    "cmd_whitelist": (_parse_list, "THRASH_PROTECT_CMD_WHITELIST", ["cmd-whitelist"]),
    "cmd_blacklist": (_parse_list, "THRASH_PROTECT_CMD_BLACKLIST", ["cmd-blacklist"]),
    "cmd_jobctrllist": (_parse_list, "THRASH_PROTECT_CMD_JOBCTRLLIST", ["cmd-jobctrllist"]),
    "blacklist_score_multiplier": (int, "THRASH_PROTECT_BLACKLIST_SCORE_MULTIPLIER", ["blacklist-score-multiplier"]),
    "whitelist_score_divider": (
        int,
        "THRASH_PROTECT_WHITELIST_SCORE_MULTIPLIER",
        ["whitelist-score-divider", "whitelist-score-multiplier"],
    ),
    "unfreeze_pop_ratio": (int, "THRASH_PROTECT_UNFREEZE_POP_RATIO", ["unfreeze-pop-ratio"]),
    "test_mode": (int, "THRASH_PROTECT_TEST_MODE", ["test-mode"]),
    "log_user_data_on_freeze": (_parse_bool, "THRASH_PROTECT_LOG_USER_DATA_ON_FREEZE", ["log-user-data-on-freeze"]),
    "log_user_data_on_unfreeze": (
        _parse_bool,
        "THRASH_PROTECT_LOG_USER_DATA_ON_UNFREEZE",
        ["log-user-data-on-unfreeze"],
    ),
    "date_human_readable": (_parse_bool, "THRASH_PROTECT_DATE_HUMAN_READABLE", ["date-human-readable"]),
    "diagnostic_logging": (_parse_bool, "THRASH_PROTECT_DIAGNOSTIC_LOGGING", ["diagnostic-logging"]),
    "storage_type": (str, "THRASH_PROTECT_STORAGE_TYPE", ["storage-type"]),
    "oom_protection": (_parse_bool, "THRASH_PROTECT_OOM_PROTECTION", ["oom-protection"]),
    "oom_observation_window": (int, "THRASH_PROTECT_OOM_OBSERVATION_WINDOW", ["oom-observation-window"]),
    "oom_horizon": (int, "THRASH_PROTECT_OOM_HORIZON", ["oom-horizon"]),
    "oom_swap_weight": (float, "THRASH_PROTECT_OOM_SWAP_WEIGHT", ["oom-swap-weight"]),
    "oom_low_pct": (float, "THRASH_PROTECT_OOM_LOW_PCT", ["oom-low-pct"]),
    "oom_floor_pct": (float, "THRASH_PROTECT_OOM_FLOOR_PCT", ["oom-floor-pct"]),
    "oom_floor_mem_pct": (float, "THRASH_PROTECT_OOM_FLOOR_MEM_PCT", ["oom-floor-mem-pct"]),
    "oom_floor_max_frozen": (int, "THRASH_PROTECT_OOM_FLOOR_MAX_FROZEN", ["oom-floor-max-frozen"]),
    "pswp_weight": (float, "THRASH_PROTECT_PSWP_WEIGHT", ["pswp-weight"]),
    "blacklist_expiry_time": (float, "THRASH_PROTECT_BLACKLIST_EXPIRY_TIME", ["blacklist-expiry-time"]),
    "blacklist_max_skip_count": (int, "THRASH_PROTECT_BLACKLIST_MAX_SKIP_COUNT", ["blacklist-max-skip-count"]),
    "blacklist_escalation_cap": (int, "THRASH_PROTECT_BLACKLIST_ESCALATION_CAP", ["blacklist-escalation-cap"]),
    "oom_hold_ticks": (int, "THRASH_PROTECT_OOM_HOLD_TICKS", ["oom-hold-ticks"]),
    "fork_bomb_threshold": (int, "THRASH_PROTECT_FORK_BOMB_THRESHOLD", ["fork-bomb-threshold"]),
    "fork_bomb_hold": (float, "THRASH_PROTECT_FORK_BOMB_HOLD", ["fork-bomb-hold"]),
    "pgroup_share": (float, "THRASH_PROTECT_PGROUP_SHARE", ["pgroup-share"]),
    "log_file": (_parse_path, "THRASH_PROTECT_LOG_FILE", ["log-file"]),
    "state_file": (_parse_path, "THRASH_PROTECT_STATE_FILE", ["state-file"]),
}


def load_from_file(path: str | None = None) -> dict[str, Any]:
    """Load configuration from file (auto-detect format by extension)."""
    if path:
        paths = [path]
    else:
        paths = CONFIG_SEARCH_PATHS

    for filepath in paths:
        if not os.path.exists(filepath):
            continue
        ext = os.path.splitext(filepath)[1].lower()
        try:
            if ext in (".yaml", ".yml"):
                return _load_yaml(filepath)
            elif ext == ".toml":
                return _load_toml(filepath)
            elif ext == ".json":
                return _load_json(filepath)
            else:  # .conf, .ini, or unknown
                return _load_ini(filepath)
        except ImportError as e:
            logging.warning(f"Config format not supported for {filepath}: {e}")
            continue
        except Exception as e:
            logging.warning(f"Failed to load config from {filepath}: {e}")
            continue
    return {}


def _load_yaml(path: str) -> dict[str, Any]:
    """Load YAML config file."""
    if not HAS_YAML:
        raise ImportError("PyYAML not installed - install with: pip install PyYAML")
    with open(path) as f:
        data = yaml.safe_load(f) or {}
    return data.get("thrash-protect", data)


def _load_toml(path: str) -> dict[str, Any]:
    """Load TOML config file."""
    if not HAS_TOML:
        raise ImportError("TOML support not available - install tomli (Python <3.11) or use Python 3.11+")
    with open(path, "rb") as f:
        data = tomllib.load(f)
    return data.get("thrash-protect", data)


def _load_json(path: str) -> dict[str, Any]:
    """Load JSON config file."""
    with open(path) as f:
        data = json.load(f)
    return data.get("thrash-protect", data)


def _load_ini(path: str) -> dict[str, Any]:
    """Load INI config file."""
    parser = configparser.ConfigParser()
    parser.read(path)
    if "thrash-protect" not in parser:
        return {}
    return dict(parser["thrash-protect"])


def load_from_env() -> dict[str, Any]:
    """Load configuration from environment variables."""
    env_config = {}

    for config_key, (converter, env_var, _) in CONFIG_SCHEMA.items():
        value = getenv(env_var)
        if value is not None:
            try:
                env_config[config_key] = converter(value)
            except (ValueError, TypeError) as e:
                logging.warning(f"Invalid value for {env_var}: {value} - {e}")

    return env_config


def get_defaults() -> dict[str, Any]:
    """Get default configuration values."""
    return {
        "debug_logging": False,
        "debug_checkstate": False,
        "interval": 0.5,
        "swap_page_threshold": 4,
        "pgmajfault_scan_threshold": None,  # Computed from swap_page_threshold if not set
        "use_psi": True,  # Use PSI for thrash detection if available
        "psi_threshold": 5.0,  # Trigger when some avg10 exceeds this percentage
        # Minimum swap pages in EACH direction before PSI is allowed to amplify.
        # Without it, memory PSI can multiply a one-page trickle past the trigger.
        "psi_swap_floor": 2,
        # Treat a saturated disk with no swap traffic as an IO problem, not thrashing
        "io_pressure_veto": True,
        "io_pressure_threshold": 50.0,  # io "full" avg10 above this counts as IO starvation
        "cmd_whitelist": get_default_whitelist(),
        "cmd_jobctrllist": get_default_jobctrllist(),
        "cmd_blacklist": [],
        "blacklist_score_multiplier": 16,
        "whitelist_score_divider": 64,  # 16 * 4
        "unfreeze_pop_ratio": 5,
        "test_mode": 0,
        "log_user_data_on_freeze": False,
        "log_user_data_on_unfreeze": True,
        "date_human_readable": True,
        "diagnostic_logging": False,
        "storage_type": "auto",
        "oom_protection": True,
        "oom_observation_window": 60,
        "oom_horizon": 600,
        "oom_swap_weight": None,  # Auto-set based on storage type
        "oom_low_pct": 100.0,  # 100% = always predict; lower (e.g. 10) to predict only when <10% free
        "oom_floor_pct": 5.0,  # Freeze below this % of weighted mem+swap, trend or not; 0 disables
        "oom_floor_mem_pct": 0.0,  # Freeze below this % of RAM once swap is exhausted; 0 disables
        "oom_floor_max_frozen": 3,  # Processes the floor keeps suspended at most; then it only holds
        "pswp_weight": None,  # Auto-set based on storage type (HDD=128, SSD=8)
        "blacklist_expiry_time": 60.0,  # Seconds before a blacklist entry expires
        "blacklist_max_skip_count": 3,  # Unfreeze cycles a blacklisted item gets skipped
        "blacklist_escalation_cap": 8,  # Max allowance is this many times max_skip_count
        "oom_hold_ticks": 4,  # Ticks an OOM-driven freeze is held despite quiet swap
        "fork_bomb_threshold": 300,  # Same-name process family size treated as a fork bomb; 0 disables
        "fork_bomb_hold": 60.0,  # Seconds a frozen fork bomb stays frozen
        "pgroup_share": 50.0,  # % of major faults that makes a process group the victim; 0 disables
        "log_file": LOG_FILE,
        "state_file": FROZEN_PID_FILE,
    }


def normalize_file_config(file_config: dict[str, Any]) -> dict[str, Any]:
    """Normalize config keys and values from file config.

    Handles underscore/hyphen differences and type conversions.
    """
    normalized = {}

    # Build reverse mapping from file key aliases to config keys
    file_key_to_config = {}
    for config_key, (_, _, aliases) in CONFIG_SCHEMA.items():
        for alias in aliases:
            file_key_to_config[alias] = config_key

    for key, value in file_config.items():
        # Normalize key (check alias mapping, then replace hyphens with underscores)
        norm_key = file_key_to_config.get(key, key.replace("-", "_"))

        # Apply type converter if available
        if norm_key in CONFIG_SCHEMA:
            converter = CONFIG_SCHEMA[norm_key][0]
            try:
                normalized[norm_key] = converter(value)
            except (ValueError, TypeError) as e:
                logging.warning(f"Invalid value for config key {key}: {value} - {e}")
        else:
            normalized[norm_key] = value

    return normalized


def load_config(args: argparse.Namespace) -> tuple[dict[str, Any], set[str]]:
    """Merge config from defaults <- file <- env <- CLI.

    Priority order (highest to lowest):
    1. CLI arguments
    2. Environment variables
    3. Config file
    4. Defaults

    Returns (config_dict, explicitly_set_keys) where explicitly_set_keys
    tracks which keys were set by file, env, or CLI (not just defaults).
    """
    # 1. Defaults
    final = get_defaults()
    explicitly_set = set()

    # 2. Config file
    config_path = getattr(args, "config", None)
    file_config = load_from_file(config_path)
    if file_config:
        normalized = normalize_file_config(file_config)
        explicitly_set.update(normalized.keys())
        final.update(normalized)

    # 3. Environment variables
    env_config = load_from_env()
    explicitly_set.update(env_config.keys())
    final.update(env_config)

    # 4. CLI arguments (non-None values only)
    for config_key in CONFIG_SCHEMA:
        value = getattr(args, config_key, None)
        if value is not None:
            explicitly_set.add(config_key)
            final[config_key] = value

    # Compute derived values
    if final.get("pgmajfault_scan_threshold") is None:
        final["pgmajfault_scan_threshold"] = final["swap_page_threshold"] * 4

    final["max_acceptable_time_delta"] = final["interval"] / 8.0

    return final, explicitly_set


def create_argument_parser() -> argparse.ArgumentParser:
    """Create argument parser with all configuration options."""
    p = argparse.ArgumentParser(
        description="Protect a Linux host from thrashing by temporarily suspending processes",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Configuration priority (highest to lowest):
  1. Command-line arguments
  2. Environment variables (THRASH_PROTECT_*)
  3. Config file (--config or auto-detected)
  4. Built-in defaults

Config file search order (first found is used):
  /etc/thrash-protect.yaml
  /etc/thrash-protect.yml
  /etc/thrash-protect.toml
  /etc/thrash-protect.json
  /etc/thrash-protect.conf

Example usage:
  thrash-protect
  thrash-protect --interval=1.0 --debug
  thrash-protect --config=/path/to/config.yaml
""",
    )

    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    # Config file
    p.add_argument(
        "--config",
        "-c",
        metavar="PATH",
        help="Configuration file path (auto-detects format by extension)",
    )

    # Debug options
    p.add_argument(
        "--debug",
        "--debug-logging",
        dest="debug_logging",
        action="store_true",
        default=None,
        help="Enable debug logging to stderr",
    )
    p.add_argument(
        "--debug-checkstate",
        dest="debug_checkstate",
        action="store_true",
        default=None,
        help="Log warnings when processes are in unexpected states",
    )

    # Timing options
    p.add_argument(
        "--interval",
        type=float,
        metavar="SECONDS",
        help="Sleep interval between checks (default: 0.5)",
    )
    p.add_argument(
        "--swap-page-threshold",
        dest="swap_page_threshold",
        type=int,
        metavar="N",
        help="Number of swap pages to trigger action (default: 4)",
    )
    p.add_argument(
        "--pgmajfault-scan-threshold",
        dest="pgmajfault_scan_threshold",
        type=int,
        metavar="N",
        help="Major page faults before process scan (default: swap_page_threshold * 4)",
    )

    # PSI (Pressure Stall Information) options
    p.add_argument(
        "--use-psi",
        dest="use_psi",
        action="store_true",
        default=None,
        help="Use PSI for thrash detection (default: true if available)",
    )
    p.add_argument(
        "--no-psi",
        dest="use_psi",
        action="store_false",
        help="Disable PSI, use swap page counting instead",
    )
    p.add_argument(
        "--psi-threshold",
        dest="psi_threshold",
        type=float,
        metavar="PCT",
        help="PSI some avg10 percentage to trigger action (default: 5.0)",
    )
    p.add_argument(
        "--psi-swap-floor",
        dest="psi_swap_floor",
        type=int,
        metavar="PAGES",
        help="Minimum swap pages in each direction before PSI may amplify (default: 2)",
    )
    p.add_argument(
        "--io-pressure-veto",
        dest="io_pressure_veto",
        action="store_true",
        default=None,
        help="Suppress triggering when a saturated disk explains the pressure (default: true)",
    )
    p.add_argument(
        "--no-io-pressure-veto",
        dest="io_pressure_veto",
        action="store_false",
        help="Do not suppress triggering when a saturated disk explains the pressure",
    )
    p.add_argument(
        "--io-pressure-threshold",
        dest="io_pressure_threshold",
        type=float,
        metavar="PCT",
        help="io full avg10 percentage counting as IO starvation (default: 50.0)",
    )

    # Process lists
    p.add_argument(
        "--cmd-whitelist",
        dest="cmd_whitelist",
        nargs="+",
        metavar="CMD",
        help="Processes to protect from suspension (space-separated)",
    )
    p.add_argument(
        "--cmd-blacklist",
        dest="cmd_blacklist",
        nargs="+",
        metavar="CMD",
        help="Processes to prioritize for suspension (space-separated)",
    )
    p.add_argument(
        "--cmd-jobctrllist",
        dest="cmd_jobctrllist",
        nargs="+",
        metavar="CMD",
        help="Processes to suspend along with their children, besides job control shells (default: sudo)",
    )

    # Scoring options
    p.add_argument(
        "--blacklist-score-multiplier",
        dest="blacklist_score_multiplier",
        type=int,
        metavar="N",
        help="Score multiplier for blacklisted processes (default: 16)",
    )
    p.add_argument(
        "--whitelist-score-divider",
        dest="whitelist_score_divider",
        type=int,
        metavar="N",
        help="Score divider for whitelisted processes (default: 64)",
    )
    p.add_argument(
        "--unfreeze-pop-ratio",
        dest="unfreeze_pop_ratio",
        type=int,
        metavar="N",
        help="Ratio of stack pops vs queue pops when unfreezing (default: 5)",
    )

    # Testing
    p.add_argument(
        "--test-mode",
        dest="test_mode",
        type=int,
        metavar="N",
        help="Pretend thrashing every 2^N iterations (for testing)",
    )

    # Logging options
    p.add_argument(
        "--log-user-data-on-freeze",
        dest="log_user_data_on_freeze",
        action="store_true",
        default=None,
        help="Log detailed process info when freezing",
    )
    p.add_argument(
        "--log-user-data-on-unfreeze",
        dest="log_user_data_on_unfreeze",
        action="store_true",
        default=None,
        help="Log detailed process info when unfreezing (default: true)",
    )
    p.add_argument(
        "--no-log-user-data-on-unfreeze",
        dest="log_user_data_on_unfreeze",
        action="store_false",
        help="Disable logging detailed process info when unfreezing",
    )
    p.add_argument(
        "--date-human-readable",
        dest="date_human_readable",
        action="store_true",
        default=None,
        help="Use human-readable date format in logs (default: true)",
    )
    p.add_argument(
        "--date-unix",
        dest="date_human_readable",
        action="store_false",
        help="Use Unix timestamp in logs",
    )

    # Diagnostic options
    p.add_argument(
        "--diagnostic",
        dest="diagnostic_logging",
        action="store_true",
        default=None,
        help="Enable diagnostic logging (logs selector decisions, scores, and PSI weights)",
    )

    # Storage type
    p.add_argument(
        "--storage-type",
        dest="storage_type",
        choices=["auto", "ssd", "hdd", "zram"],
        default=None,
        help="Swap storage type for threshold tuning (default: auto-detect)",
    )

    # OOM protection
    p.add_argument(
        "--oom-protection",
        dest="oom_protection",
        action="store_true",
        default=None,
        help="Enable proactive OOM protection via memory exhaustion prediction (default: true)",
    )
    p.add_argument(
        "--no-oom-protection",
        dest="oom_protection",
        action="store_false",
        help="Disable proactive OOM protection",
    )
    p.add_argument(
        "--oom-observation-window",
        dest="oom_observation_window",
        type=int,
        metavar="SECONDS",
        help="Main observation window for OOM prediction in seconds (default: 60)",
    )
    p.add_argument(
        "--oom-horizon",
        dest="oom_horizon",
        type=int,
        metavar="SECONDS",
        help="Prediction horizon for the main observation window in seconds (default: 600)",
    )
    p.add_argument(
        "--oom-swap-weight",
        dest="oom_swap_weight",
        type=float,
        metavar="WEIGHT",
        help="Weight for swap in OOM prediction (default: auto based on storage type, SSD=2.0 HDD=4.0)",
    )
    p.add_argument(
        "--oom-low-pct",
        dest="oom_low_pct",
        type=float,
        metavar="PERCENT",
        help="Only predict OOM when available resources are below this percentage of total (default: 100.0)",
    )
    p.add_argument(
        "--oom-floor-pct",
        dest="oom_floor_pct",
        type=float,
        metavar="PERCENT",
        help="Suspend the biggest memory consumer whenever weighted available memory+swap is below this "
        "percentage of the weighted total and available memory below twice this percentage of RAM, "
        "whatever the trend; 0 disables it, e.g. on a box deliberately run with full swap (default: 5.0)",
    )
    p.add_argument(
        "--oom-floor-mem-pct",
        dest="oom_floor_mem_pct",
        type=float,
        metavar="PERCENT",
        help="Suspend the biggest memory consumer whenever swap is exhausted and available memory is below "
        "this percentage of RAM, whatever the trend (default: 0 = disabled)",
    )
    p.add_argument(
        "--oom-floor-max-frozen",
        dest="oom_floor_max_frozen",
        type=int,
        metavar="N",
        help="Processes the floor keeps suspended at most; beyond that it only holds back releases until "
        "the floor clears (default: 3)",
    )
    p.add_argument(
        "--pswp-weight",
        dest="pswp_weight",
        type=float,
        metavar="WEIGHT",
        help="Weight of disk swap pages relative to zswap pages (default: auto based on storage type, SSD=8 HDD=128)",
    )

    # Repeat-offender blacklist
    p.add_argument(
        "--blacklist-expiry-time",
        dest="blacklist_expiry_time",
        type=float,
        metavar="SECONDS",
        help="Seconds before a repeat-offender blacklist entry expires; also how long after a resume the resumed process stays the first suspect (default: 60.0)",
    )
    p.add_argument(
        "--blacklist-max-skip-count",
        dest="blacklist_max_skip_count",
        type=int,
        metavar="N",
        help="Number of unfreeze cycles a blacklisted process gets skipped (default: 3)",
    )
    p.add_argument(
        "--blacklist-escalation-cap",
        dest="blacklist_escalation_cap",
        type=int,
        metavar="N",
        help="Cap the escalated hold at this many times --blacklist-max-skip-count (default: 8)",
    )
    p.add_argument(
        "--oom-hold-ticks",
        dest="oom_hold_ticks",
        type=int,
        metavar="N",
        help="Ticks an OOM-driven freeze is held even when swap is quiet (default: 4)",
    )
    p.add_argument(
        "--fork-bomb-threshold",
        dest="fork_bomb_threshold",
        type=int,
        metavar="N",
        help="Treat a growing family of N or more processes of the same name as a fork bomb, "
        "suspend its newest members and set oom_score_adj 1000 on all of them; 0 disables (default: 300)",
    )
    p.add_argument(
        "--fork-bomb-hold",
        dest="fork_bomb_hold",
        type=float,
        metavar="SECONDS",
        help="Keep a frozen fork bomb frozen this long, whatever the memory situation (default: 60)",
    )
    p.add_argument(
        "--pgroup-share",
        dest="pgroup_share",
        type=float,
        metavar="PCT",
        help="Suspend a whole process group when it caused more than PCT %% of the major page faults "
        "since the previous sample, its exited children included.  A group holding a whitelisted "
        "process counts its faults divided by --whitelist-score-divider; the blacklist only ranks "
        "groups above PCT.  0 disables (default: 50)",
    )
    p.add_argument(
        "--log-file",
        dest="log_file",
        type=_path_argument,
        metavar="PATH",
        help=f"Log each suspended and resumed process here (default: {LOG_FILE})",
    )
    p.add_argument(
        "--state-file",
        dest="state_file",
        type=_path_argument,
        metavar="PATH",
        help="List the pids suspended right now here, for monitoring and for resuming them after a crash "
        f"(default: {FROZEN_PID_FILE}).  The list of frozen cgroups goes beside it, as PATH.cgroups",
    )

    return p


#########################
## Cgroup Freezing Support
#########################


def get_cgroup_path(pid: int) -> str | None:
    """Get the cgroup v2 path for a process, returns None if not available."""
    try:
        with open(f"/proc/{pid}/cgroup") as f:
            for line in f:
                # Format: hierarchy-ID:controller-list:cgroup-path
                # For cgroup v2: 0::/<path>
                parts = line.strip().split(":", 2)
                if len(parts) == 3 and parts[0] == "0":
                    cgroup_rel_path = parts[2]
                    if cgroup_rel_path.startswith("/"):
                        cgroup_rel_path = cgroup_rel_path[1:]
                    return f"/sys/fs/cgroup/{cgroup_rel_path}"
    except (FileNotFoundError, PermissionError, OSError):
        pass
    return None


def is_cgroup_freezable(cgroup_path: str | None) -> bool:
    """Check if cgroup supports freezing."""
    if not cgroup_path:
        return False
    freeze_file = os.path.join(cgroup_path, "cgroup.freeze")
    return os.path.exists(freeze_file)


def freeze_cgroup(cgroup_path: str) -> bool:
    """Freeze all processes in a cgroup. Returns True on success."""
    try:
        freeze_file = os.path.join(cgroup_path, "cgroup.freeze")
        with open(freeze_file, "w") as f:
            f.write("1")
        logging.debug(f"Froze cgroup {cgroup_path}")
        return True
    except (FileNotFoundError, PermissionError, OSError) as e:
        logging.warning(f"Failed to freeze cgroup {cgroup_path}: {e}")
        return False


def unfreeze_cgroup(cgroup_path: str) -> bool:
    """Unfreeze all processes in a cgroup. Returns True on success."""
    try:
        freeze_file = os.path.join(cgroup_path, "cgroup.freeze")
        with open(freeze_file, "w") as f:
            f.write("0")
        logging.debug(f"Unfroze cgroup {cgroup_path}")
        return True
    except (FileNotFoundError, PermissionError, OSError) as e:
        logging.warning(f"Failed to unfreeze cgroup {cgroup_path}: {e}")
        return False


def get_own_cgroup_path() -> str | None:
    """Get the cgroup path for thrash-protect's own process, lazily cached."""
    if _tp._own_cgroup_path == "_unset":
        _tp._own_cgroup_path = get_cgroup_path(getpid())
    return _tp._own_cgroup_path


def should_use_cgroup_freeze(pid: int) -> str | None:
    """Check if we should use cgroup freezing for this process.

    Returns cgroup_path if cgroup freezing should be used, None otherwise.
    Only uses cgroup freezing for .scope cgroups under user@NNN.service/
    (e.g., tmux-spawn, screen sessions). Rejects session-N.scope which lives
    directly under user-N.slice/ and contains the entire graphical session
    (sway, waybar, Xwayland, all chromium renderers, etc.).
    """
    cgroup_path = get_cgroup_path(pid)
    if not cgroup_path or not is_cgroup_freezable(cgroup_path):
        return None
    # Must be a .scope cgroup (not a .slice or .service)
    if not cgroup_path.endswith(".scope"):
        return None
    # Must be under user@NNN.service/ (tmux-spawn, screen, systemd-run scopes)
    # Reject session-N.scope which is under user-N.slice/ and contains
    # the entire login session (124+ processes)
    if "/user@" not in cgroup_path:
        return None
    # Reject init.scope, which holds the user's systemd manager
    if cgroup_path.endswith("/init.scope"):
        return None
    return cgroup_path


#########################
## Helper Functions
#########################


def normalize_pids(pids: tuple[int, ...] | list[int] | int | None) -> tuple[int, ...]:
    """Normalize pids to a tuple.

    Handles single pids, tuples, lists, and other iterables consistently.
    """
    if pids is None:
        return ()
    if not hasattr(pids, "__iter__") or isinstance(pids, str):
        return (pids,)
    if isinstance(pids, ProcessGroupPids):
        ## keeps the pacing information
        return pids
    return tuple(pids)


def apply_score_adjustments(score: float, cmd: str) -> float:
    """Apply whitelist/blacklist score adjustments.

    Divides score for whitelisted commands, multiplies for blacklisted.
    Returns the adjusted score.
    """
    if cmd in config.cmd_whitelist:
        score /= config.whitelist_score_divider
    if cmd in config.cmd_blacklist:
        score *= config.blacklist_score_multiplier
    return score


def _is_jobctrl_chain(pids: tuple[int, ...] | list[int]) -> bool:
    """Whether pids are paced one by one when frozen or resumed: a process
    with its shell parents, so job control sees them in order.  A fork bomb
    item is longer than any such chain, and pacing it would block the loop."""
    return 1 < len(pids) <= MAX_JOBCTRL_CHAIN + 1


def _paced_count(pids: tuple[int, ...] | list[int]) -> int:
    """How many of pids, from the front, are paced when frozen or resumed.

    A process group item paces only the shells above the group.  Its
    members can be frozen in one go, and pacing each of them would stall
    the main loop long enough for check_delay() to take it for thrashing.
    """
    if isinstance(pids, ProcessGroupPids):
        return pids.paced
    return len(pids) if _is_jobctrl_chain(pids) else 0


def stop_descendants(pids: tuple[int, ...]) -> list[int]:
    """SIGSTOP every descendant of the (already stopped) pids.

    A stopped process cannot fork, so walking the tree top-down after
    stopping each level catches everything forked since the pids were
    selected.  Bounded by MAX_FORK_BOMB_CHASE.
    """
    stopped: list[int] = []
    seen = set(pids)
    queue = list(pids)
    while queue and len(stopped) < MAX_FORK_BOMB_CHASE:
        pid = queue.pop()
        for children_file in glob.glob("/proc/%d/task/*/children" % pid):
            try:
                with open(children_file) as f:
                    children = [int(c) for c in f.read().split()]
            except (OSError, ValueError):
                continue
            for child in children:
                if child in seen or len(stopped) >= MAX_FORK_BOMB_CHASE:
                    continue
                seen.add(child)
                try:
                    kill(child, signal.SIGSTOP)
                except ProcessLookupError:
                    continue
                stopped.append(child)
                queue.append(child)
    return stopped


def unpack_frozen_item(item: tuple[str, ...]) -> tuple[str, str | None, tuple[int, ...]]:
    """Unpack a frozen_items entry into (item_type, cgroup_path, pids).

    For cgroup items: returns ('cgroup', cgroup_path, pids)
    For sigstop items: returns ('sigstop', None, pids)
    """
    if item[0] == "cgroup":
        return item[0], item[1], item[2]
    else:  # sigstop
        return item[0], None, item[1]


#########################
## PSI (Pressure Stall Information) Support
#########################

# Cache for PSI availability check
_psi_available = None


def is_psi_available() -> bool:
    """Check if PSI is available on this system (Linux 4.20+)."""
    global _psi_available
    if _psi_available is None:
        _psi_available = os.path.exists("/proc/pressure/memory")
    return _psi_available


def _read_psi(path: str) -> dict[str, dict[str, float | int]] | None:
    """Read a /proc/pressure/* file.

    Returns a dict with 'some' and 'full' pressure metrics, each containing
    avg10, avg60, avg300 (percentages) and total (microseconds).
    Returns None if PSI is not available or the file cannot be read.
    """
    if not is_psi_available():
        return None
    try:
        pressure = {}
        with open(path) as f:
            for line in f:
                parts = line.strip().split()
                if not parts:
                    continue
                ptype = parts[0]  # 'some' or 'full'
                metrics = {}
                for part in parts[1:]:
                    if "=" in part:
                        key, value = part.split("=", 1)
                        if key == "total":
                            metrics[key] = int(value)
                        else:
                            metrics[key] = float(value)
                pressure[ptype] = metrics
        return pressure
    except (FileNotFoundError, PermissionError, OSError, ValueError):
        return None


def get_memory_pressure() -> dict[str, dict[str, float | int]] | None:
    """Read memory pressure from /proc/pressure/memory.

    Example output:
        {'some': {'avg10': 0.0, 'avg60': 0.0, 'avg300': 0.0, 'total': 0},
         'full': {'avg10': 5.23, 'avg60': 2.10, 'avg300': 0.50, 'total': 123456}}
    """
    return _read_psi("/proc/pressure/memory")


def get_io_pressure() -> dict[str, dict[str, float | int]] | None:
    """Read IO pressure from /proc/pressure/io.

    Memory pressure and IO pressure overlap: a page-cache refault from a
    saturated disk raises both, even though nothing is short of memory.
    Reading them side by side is what lets us tell the two apart.
    """
    return _read_psi("/proc/pressure/io")


## The /proc/vmstat counters SystemState samples.  Collected in one pass so
## that each interval opens and parses the file once, not once per consumer.
VMSTAT_KEYS = frozenset(
    {
        "pgmajfault",
        "pswpin",
        "pswpout",
        "zswpin",
        "zswpout",
        "workingset_refault_anon",
        "workingset_refault_file",
    }
)


def read_vmstat() -> dict[str, int]:
    """Read the counters of VMSTAT_KEYS from /proc/vmstat in a single pass.

    Keys missing on the running kernel are simply absent from the result.
    Read and parse errors propagate; callers decide what a failure means.
    """
    counters: dict[str, int] = {}
    with open("/proc/vmstat") as vmstat:
        for line in vmstat:
            parts = line.split()
            if len(parts) >= 2 and parts[0] in VMSTAT_KEYS:
                counters[parts[0]] = int(parts[1])
    return counters


def get_workingset_refaults(vmstat: dict[str, int] | None = None) -> tuple[int, int] | None:
    """Read (anon, file) workingset refault counters from /proc/vmstat.

    A refault is a page we evicted and then had to read back.  The anon
    counter is the honest definition of memory thrashing; the file counter
    rises whenever anything walks more file data than fits in the page cache,
    which is a completely different problem with a completely different cure.

    Both counters exist from Linux 5.9.  Older kernels report (0, 0), which
    callers must treat as "no information" rather than "no refaults".

    A failed read returns None instead, which is a different thing again: the
    zeros of an old kernel are stable across samples, whereas a one-off
    failure would otherwise make the *next* interval subtract zero and so
    compute its ratio against the lifetime counters.

    Pass an already parsed ``vmstat`` (from read_vmstat) to avoid a re-read.
    """
    if vmstat is None:
        try:
            vmstat = read_vmstat()
        except (OSError, ValueError):
            return None
    return (vmstat.get("workingset_refault_anon", 0), vmstat.get("workingset_refault_file", 0))


#########################
## Swap Storage Detection
#########################


def detect_swap_storage_type() -> str | None:
    """Detect whether swap storage is SSD, HDD or zram.

    Reads /proc/swaps for active swap devices, resolves each to a block device,
    and checks /sys/block/<dev>/queue/rotational (0=SSD, 1=HDD).

    Returns "ssd", "hdd", "zram", or None if detection fails.
    If any swap is on HDD, returns "hdd" (conservative).  zram reports
    rotational=0 but is compressed RAM; it is only reported as "zram" when no
    disk swap sits beside it, since both are counted in pswpin/pswpout and
    cannot be told apart there.  A zram device that has written pages back to
    its backing_dev counts as disk swap on that backing device.
    """
    try:
        with open("/proc/swaps") as f:
            lines = f.readlines()
    except (FileNotFoundError, PermissionError, OSError):
        return None

    found_ssd = False
    found_zram = False
    found_unknown = False
    for line in lines[1:]:  # skip header
        parts = line.split()
        if not parts:
            continue
        device = parts[0]

        name = zram_device_name(*parts[:2])
        if name:
            backing_dev = zram_writeback_dev(name)
            if not backing_dev:
                found_zram = True
                continue
            ## Pages written back to the backing device are on disk: disk swap
            device = backing_dev

        rotational = _get_device_rotational(device)
        if rotational is None:
            ## e.g. a swap file: no rotational flag of its own, but disk all the same
            found_unknown = True
            continue
        if rotational == 1:
            return "hdd"
        if rotational == 0:
            found_ssd = True

    if found_ssd or (found_zram and found_unknown):
        return "ssd"
    return "zram" if found_zram else None


def zram_device_name(device: str, swap_type: str) -> str | None:
    """The zramN name of a /proc/swaps entry if it is a zram device, else None."""
    if swap_type != "partition":
        return None
    name = os.path.basename(os.path.realpath(device))
    return name if re.fullmatch(r"zram\d+", name) else None


def zram_writeback_dev(name: str) -> str | None:
    """The backing device zram device `name` has pages written back to, or None.

    A backing_dev alone puts nothing on disk: writeback is triggered from
    userspace.  bd_count, the first field of bd_stat, is the data currently on
    the backing device, in 4 KiB pages.  The answer is cached per device until
    reprobe_swap_storage() clears it, as it is wanted on every tick.
    """
    cache = _tp.zram_writeback
    if name not in cache:
        cache[name] = _read_zram_writeback_dev(name)
    return cache[name]


def _read_zram_writeback_dev(name: str) -> str | None:
    try:
        with open(f"/sys/block/{name}/backing_dev") as f:
            backing_dev = f.read().strip()
        if not backing_dev or backing_dev == "none":
            return None
        with open(f"/sys/block/{name}/bd_stat") as f:
            bd_count = int(f.read().split()[0])
    except (OSError, IndexError, ValueError):
        return None
    return backing_dev if bd_count > 0 else None


def _get_device_rotational(device: str) -> int | None:
    """Check if a device is rotational (1=HDD) or not (0=SSD).

    Resolves the device path to a block device and checks
    /sys/block/<dev>/queue/rotational.
    Returns 0, 1, or None if detection fails.
    """
    try:
        # Resolve symlinks (e.g. /dev/dm-0 -> real device)
        real_path = os.path.realpath(device)
        st = os.stat(real_path)
    except (OSError, ValueError):
        return None

    # Get major:minor from the device
    import stat as stat_mod

    if not stat_mod.S_ISBLK(st.st_mode):
        # Not a block device (e.g. swap file on tmpfs)
        return None

    major = os.major(st.st_rdev)
    minor = os.minor(st.st_rdev)

    # Try /sys/dev/block/major:minor -> resolve to find the parent disk
    sys_path = f"/sys/dev/block/{major}:{minor}"
    try:
        real_sys_path = os.path.realpath(sys_path)
    except OSError:
        return None

    # Walk up to find the disk (parent of partition)
    # e.g. /sys/devices/.../sda/sda1 -> we want /sys/devices/.../sda
    path = real_sys_path
    while path and path != "/":
        rotational_file = os.path.join(path, "queue", "rotational")
        try:
            with open(rotational_file) as f:
                return int(f.read().strip())
        except (FileNotFoundError, PermissionError, OSError, ValueError):
            pass
        path = os.path.dirname(path)

    return None


#########################
## OOM Protection
#########################


## Compression ratio assumed for a zram device holding no data yet.  lz4
## typically manages 2-3:1 and zstd 3-4:1, so 2 errs towards less headroom.
ZRAM_DEFAULT_RATIO = 2.0
## Below this much stored data the measured ratio is dominated by allocator
## overhead, and swings far enough between ticks to look like a collapse.
ZRAM_MIN_RATIO_SAMPLE = 64 * 1024 * 1024


def read_zram_swap() -> tuple[int, int, float] | None:
    """Size and usage (kB) of all zram swap devices, and their compression ratio.

    The ratio is stored data over RAM actually used, overhead included, from
    /sys/block/<dev>/mm_stat, at least 1.  Until enough data is stored to
    measure it, ZRAM_DEFAULT_RATIO is used.  Returns None if no zram device is
    swapping.  zram devices with pages written back to disk are left out.
    """
    try:
        with open("/proc/swaps") as f:
            lines = f.readlines()[1:]
    except OSError:
        return None

    size = used = orig_bytes = mem_used_bytes = 0
    found = False
    for line in lines:
        parts = line.split()
        if len(parts) < 4:
            continue
        name = zram_device_name(parts[0], parts[1])
        ## Pages written back are on disk: that is disk swap, not RAM.
        if not name or zram_writeback_dev(name):
            continue
        found = True
        size += int(parts[2])
        used += int(parts[3])
        try:
            with open(f"/sys/block/{name}/mm_stat") as f:
                stat = f.read().split()
            orig_bytes += int(stat[0])
            mem_used_bytes += int(stat[2])
        except (OSError, IndexError, ValueError):
            pass

    if not found:
        return None
    if orig_bytes < ZRAM_MIN_RATIO_SAMPLE or not mem_used_bytes:
        return size, used, ZRAM_DEFAULT_RATIO
    ## Incompressible data saves nothing, but zram never costs more than the data.
    return size, used, max(1.0, orig_bytes / mem_used_bytes)


def read_meminfo() -> tuple[int, int, int, int] | None:
    """Read memory stats from /proc/meminfo (in kB).

    Returns (mem_available, swap_free, mem_total, swap_total) or None if unavailable.
    """
    mem_available = None
    swap_free = None
    mem_total = None
    swap_total = None
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    mem_available = int(line.split()[1])
                elif line.startswith("SwapFree:"):
                    swap_free = int(line.split()[1])
                elif line.startswith("MemTotal:"):
                    mem_total = int(line.split()[1])
                elif line.startswith("SwapTotal:"):
                    swap_total = int(line.split()[1])
                if all(v is not None for v in (mem_available, swap_free, mem_total, swap_total)):
                    return (mem_available, swap_free, mem_total, swap_total)
    except (FileNotFoundError, PermissionError, OSError, ValueError):
        pass
    return None


class MemoryExhaustionPredictor:
    """Predicts memory exhaustion using multi-scale linear projection.

    Tracks a weighted "available resources" metric:
        available = mem_available + swap_free * swap_weight

    Where swap_weight reflects that swap depletion is more dangerous
    (SSD: 2.0, HDD: 4.0).  This means the predictor naturally becomes
    alarmed when swap starts being consumed, even if MemAvailable is stable.

    Maintains a sliding window of observations and checks projections at
    multiple time scales, each with a proportional horizon:

    - Main window (default 60s) with main horizon (default 600s)
    - Short window (1/12 of main, ~5s) with proportional horizon (~50s)

    The constant ratio (horizon / observation_window) ensures that longer
    observation windows tolerate slower declines while shorter windows
    only trigger on rapid consumption.  This prevents false positives from
    normal memory fluctuations while still catching runaway allocations.

    Projection alone never fires on a box parked at the edge with no trend,
    so `should_freeze()` also has an absolute floor (`floor_pct`,
    `floor_mem_pct`; 0 disables either).
    """

    # Below this fraction of swap_total left, swap counts as exhausted for
    # floor_mem_pct.  A box without swap counts as exhausted too.
    _SWAP_EXHAUSTED_FRACTION = 0.01
    # floor_pct also needs MemAvailable below this many times floor_pct of
    # RAM.  See floor_breached().
    _FLOOR_RAM_FACTOR = 2.0

    # Observation scales relative to the main window.
    # Each scale checks a different time range with proportional horizon.
    # The 1/60 scale (~1s window, ~10s horizon) gives fast feedback after
    # a reset — essential when freezing/unfreezing several processes per second.
    _SCALES = (1.0, 1 / 12, 1 / 60)
    ## I'm not sure if I like the idea with hard-coded "scales".
    ## I think I would favor a way to algorithmically find an
    ## appropriate "horizon".

    def __init__(
        self,
        swap_weight: float = 2.0,
        observation_window: int = 60,
        horizon: int = 600,
        low_pct: float = 100.0,
        zram: bool = False,
        floor_pct: float = 0.0,
        floor_mem_pct: float = 0.0,
    ) -> None:
        self.swap_weight = swap_weight
        self.floor_pct = floor_pct
        self.floor_mem_pct = floor_mem_pct
        self.zram = zram
        self.observation_window = observation_window
        self.horizon = horizon
        self.low_pct = low_pct
        self._horizon_ratio = horizon / observation_window if observation_window > 0 else 10.0
        self._observations: deque[tuple[float, float]] = deque()
        self._max_age = observation_window * 1.5
        ## (time, available) of the last observation when reset() was called.
        self._reset_point: tuple[float, float] | None = None
        ## (mem_available, swap_free, mem_total, swap_total, available, total)
        ## of the latest reading, for the floor check in should_freeze().
        self._last_reading: tuple[int, int, int, int, float, float] | None = None
        ## What the last should_freeze() fired on: "prediction", "floor" or None.
        self.last_trigger: str | None = None
        ## Whether the latest reading is below the floor, allowed to act or not.
        self.floor_active: bool = False

    def _find_observation_at(self, target_time: float, tolerance: float) -> tuple[float, float] | None:
        """Find the observation closest to target_time within tolerance.

        Returns None if no observation falls within [target_time - tolerance,
        target_time + tolerance].  This prevents using a 0.5s-old observation
        when we need one from 60s ago.

        In practice the caller passes target_time = now - window and
        tolerance = window / 2, so the accepted age range is an asymmetric
        window: [window/2, window*1.5] seconds ago.
        """
        best: tuple[float, float] | None = None
        best_diff = float("inf")
        for obs_time, obs_available in self._observations:
            diff = abs(obs_time - target_time)
            if diff <= tolerance and diff < best_diff:
                best_diff = diff
                best = (obs_time, obs_available)
        return best

    def update_and_predict(self) -> float | None:
        """Record observation, project time to exhaustion at multiple scales.

        Returns the minimum ETA (seconds) across all scales that triggered
        (i.e., ETA < that scale's horizon), or None if no scale triggered.
        """
        meminfo = read_meminfo()
        if meminfo is None:
            if diagnostic_log:
                diagnostic_log("OOM predictor: read_meminfo() returned None, skipping")
            return None

        mem_available, swap_free, mem_total, swap_total = meminfo
        available = mem_available + swap_free * self.swap_weight
        total = mem_total + swap_total * self.swap_weight
        zram_note = ""
        zram = read_zram_swap() if self.zram else None
        if zram:
            ## zram lives in the RAM that MemAvailable already counts.  Moving
            ## a page into it frees only (1 - 1/ratio) of the page, so that is
            ## all its free space is worth - and it is cheap, so unweighted.
            ## This also stops a page moved into zram from counting as a
            ## decline of 2 + 1/ratio pages when it is really a net gain.
            zram_size, zram_used, ratio = zram
            zram_free = zram_size - zram_used
            net = max(0.0, 1.0 - 1.0 / ratio)
            available -= zram_free * self.swap_weight - zram_free * net
            total -= zram_size * self.swap_weight - zram_size * net
            zram_note = f" zram_ratio={ratio:.2f}"
        self._last_reading = (mem_available, swap_free, mem_total, swap_total, available, total)
        now = time.time()

        self._observations.append((now, available))

        # Prune old observations
        cutoff = now - self._max_age
        while self._observations and self._observations[0][0] < cutoff:
            self._observations.popleft()

        if len(self._observations) < 2:
            if diagnostic_log:
                diagnostic_log(f"OOM predictor: only {len(self._observations)} observation(s), need ≥2")
            return None

        # Optional low_pct threshold (effectively disabled at 100%)
        avail_pct = available / total * 100 if total > 0 else 100.0
        summary = (
            f"OOM predictor: mem_avail={mem_available}kB swap_free={swap_free}kB "
            f"available={available:.0f} total={total:.0f} ({avail_pct:.1f}%) "
            f"observations={len(self._observations)}{zram_note}"
        )
        if total > 0 and avail_pct >= self.low_pct:
            if diagnostic_log and _tp.diagnostic_heartbeat_due("oom_predictor", now):
                diagnostic_log(f"{summary} | {avail_pct:.1f}% >= low_pct {self.low_pct:.1f}%, skipping")
            return None

        min_eta: float | None = None
        ## One fragment per scale, joined into a single diagnostic line.  The
        ## line is written only when some scale is within twice its horizon,
        ## or as a heartbeat once a minute - otherwise it is every tick.
        scale_notes: list[str] = []
        noteworthy = False
        for scale in self._SCALES:
            target_window = self.observation_window * scale
            target_horizon = target_window * self._horizon_ratio

            target_time = now - target_window
            # Tolerance: accept observations within half the target window.
            # This prevents using a 0.5s-old sample for a 60s window.
            tolerance = target_window * 0.5
            past = self._find_observation_at(target_time, tolerance)
            if past is None:
                scale_notes.append(f"{target_window:g}s: no sample")
                continue

            past_time, past_available = past
            # Don't compare an observation with itself
            if past_time == now:
                continue

            # Not declining at this scale
            if available >= past_available:
                scale_notes.append(f"{target_window:g}s: stable or rising")
                continue

            dt = now - past_time
            if dt <= 0:
                continue

            decline_rate = (past_available - available) / dt

            ## A baseline from before the last freeze carries the pre-freeze
            ## trend, which says nothing about whether the freeze helped.  It
            ## is still used - throwing it away blinds the long scales for as
            ## long as freezes keep coming - but only once the post-freeze
            ## span is as long as the shortest window, and only at the rate
            ## memory has fallen since the freeze, if that is slower.  A freeze
            ## that stopped the decline thus silences every scale, while one
            ## that did not leaves the long-term projection standing.
            if self._reset_point is not None and past_time < self._reset_point[0]:
                reset_time, reset_available = self._reset_point
                since_reset = now - reset_time
                if since_reset < self.observation_window * self._SCALES[-1]:
                    scale_notes.append(f"{target_window:g}s: settling after freeze")
                    continue
                if available >= reset_available:
                    scale_notes.append(f"{target_window:g}s: stable or rising since freeze")
                    continue
                decline_rate = min(decline_rate, (reset_available - available) / since_reset)

            if decline_rate <= 0:
                continue

            eta = available / decline_rate
            scale_notes.append(
                f"{target_window:g}s: decline={decline_rate:.1f}kB/s eta={eta:.0f}s horizon={target_horizon:g}s "
                f"{'TRIGGERED' if eta < target_horizon else 'beyond horizon'}"
            )
            if eta < 2 * target_horizon:
                noteworthy = True

            if eta < target_horizon and (min_eta is None or eta < min_eta):
                min_eta = eta

        if diagnostic_log and (noteworthy or _tp.diagnostic_heartbeat_due("oom_predictor", now)):
            result = f"FREEZE predicted, min_eta={min_eta:.0f}s" if min_eta is not None else "no trigger"
            diagnostic_log(" | ".join([summary, *scale_notes, result]))
        return min_eta

    def reset(self) -> None:
        """Mark the point of a freeze in the observation history.

        Must be called after a freeze triggered by OOM protection.  The
        observations before it reflect pre-freeze memory trends that are no
        longer representative on their own, so `update_and_predict()` judges
        any baseline older than this point by the decline since it as well.
        The history itself is kept: clearing it, as was done before, left the
        60 s scale without a sample for as long as freezes came more often
        than every 30 s - exactly when the long view mattered most.
        """
        self._reset_point = self._observations[-1] if self._observations else None

    def floor_breached(self) -> str | None:
        """Describe how the latest reading is below the absolute floor, if it is.

        Independent of any trend and of `low_pct`: a box parked at the edge
        with nothing moving is never caught by projection.
        """
        if self._last_reading is None:
            return None
        mem_available, swap_free, mem_total, swap_total, available, total = self._last_reading
        ## The weighted total grows with the swap device: with 8 GB RAM and
        ## 16 GB HDD swap at weight 4, 5% of it is 45% of RAM, so a box with
        ## swap full and half its RAM free would count as at the floor.  RAM
        ## must therefore be short too.  Twice floor_pct rather than floor_pct
        ## itself, because on a box with modest swap the weighted figure is the
        ## stricter one: on 2026-10-25 (32 GB RAM, 13 GB swap) swap was gone
        ## and 2 GB available - 3.4% weighted but 6.2% of RAM.
        if self.floor_pct > 0 and total > 0 and mem_total > 0:
            pct = available / total * 100
            mem_pct = mem_available / mem_total * 100
            if pct < self.floor_pct and mem_pct < self.floor_pct * self._FLOOR_RAM_FACTOR:
                return (
                    f"available memory+swap at {pct:.1f}% of total, below oom_floor_pct {self.floor_pct:g}% "
                    f"(memory at {mem_pct:.1f}% of RAM)"
                )
        if self.floor_mem_pct > 0 and mem_total > 0 and swap_free <= swap_total * self._SWAP_EXHAUSTED_FRACTION:
            pct = mem_available / mem_total * 100
            if pct < self.floor_mem_pct:
                return (
                    f"swap exhausted and available memory at {pct:.1f}% of RAM, "
                    f"below oom_floor_mem_pct {self.floor_mem_pct:g}%"
                )
        return None

    def should_freeze(self, allow_floor: bool = True) -> bool:
        """Check if proactive freezing should be triggered.

        Returns True if any observation scale predicts exhaustion within
        its proportional horizon, or - when `allow_floor` is true - if
        resources are below the absolute floor.  The main loop passes
        `allow_floor=False` while an OOM hold is armed, which paces the floor
        to one suspension per hold period instead of one per tick.

        `last_trigger` says which of the two fired.  `floor_active` follows
        the readings whether or not the floor was allowed to act, and the
        floor is logged at INFO only when it is first reached.
        """
        eta = self.update_and_predict()
        breach = self.floor_breached()
        if breach is not None and not self.floor_active:
            logging.info("OOM protection: floor reached (a level, not a prediction): %s", breach)
        elif breach is None and self.floor_active:
            logging.info("OOM protection: back above the floor")
        self.floor_active = breach is not None
        self.last_trigger = None
        if eta is not None:
            logging.info("OOM protection: memory exhaustion predicted in %.0f seconds", eta)
            self.last_trigger = "prediction"
        elif allow_floor and breach is not None:
            logging.debug("OOM protection: floor trigger: %s", breach)
            self.last_trigger = "floor"
        return self.last_trigger is not None


class config:
    """
    Configuration namespace - populated at startup by init_config().

    Access configuration values as config.interval, config.cmd_whitelist, etc.
    """

    pass


## Settings derived from the swap storage type, unless set explicitly.
_STORAGE_DEPENDENT_KEYS = ("swap_page_threshold", "pgmajfault_scan_threshold", "oom_swap_weight", "pswp_weight")
## How often (seconds) /proc/swaps is probed again for a changed storage type.
SWAP_REPROBE_INTERVAL = 60.0


def storage_dependent_settings(
    resolved_storage: str | None, base: dict[str, Any], explicitly_set: set[str]
) -> dict[str, Any]:
    """The settings of _STORAGE_DEPENDENT_KEYS for a storage type.

    `base` holds their values before any storage adjustment, as loaded.
    """
    cfg = dict(base)
    # SSD auto-detection: adjust swap_page_threshold if user didn't set it explicitly
    ## zram is compressed RAM, like zswap, so its pages get zswap's weight of 1
    ## and the same 512-page effective threshold.  An explicit threshold keeps
    ## the SSD weight below, as it was set with that weight in mind.
    storage_page_threshold = {"ssd": 64, "zram": 512}.get(resolved_storage)
    if storage_page_threshold and "swap_page_threshold" not in explicitly_set:
        cfg["swap_page_threshold"] = storage_page_threshold
        # Recompute derived pgmajfault threshold if also not explicit
        if "pgmajfault_scan_threshold" not in explicitly_set:
            cfg["pgmajfault_scan_threshold"] = cfg["swap_page_threshold"] * 4
        logging.debug(f"{resolved_storage} detected: swap_page_threshold adjusted to {storage_page_threshold}")
    cfg["_resolved_storage_type"] = resolved_storage

    # Resolve OOM swap weight based on storage type if not explicitly set
    if cfg["oom_swap_weight"] is None:
        if resolved_storage == "hdd":
            cfg["oom_swap_weight"] = 4.0
        else:
            cfg["oom_swap_weight"] = 2.0  # SSD or unknown

    # Resolve pswp_weight based on storage type if not explicitly set.
    # This weights disk swap pages relative to zswap pages in the thrash
    # detection formula. HDD disk I/O is ~1000x slower than zswap; SSD ~10-50x.
    # The chosen defaults (HDD=128, SSD=8) are deliberately conservative but
    # ensure that even a few disk swap pages are treated as a strong signal.
    # Note: the effective zswap trigger level (swap_page_threshold * pswp_weight)
    # is the same for both storage types (4*128 = 64*8 = 512 pages), so zswap
    # sensitivity does not depend on storage type.
    if cfg["pswp_weight"] is None:
        if resolved_storage == "hdd":
            cfg["pswp_weight"] = 128.0
        elif resolved_storage == "zram" and "swap_page_threshold" not in explicitly_set:
            cfg["pswp_weight"] = 1.0
        else:
            cfg["pswp_weight"] = 8.0  # SSD or unknown
    return cfg


def reprobe_swap_storage() -> None:
    """Probe /proc/swaps again and apply a changed storage type.

    Swap enabled or disabled after startup - a `swapon` of zram after the
    daemon started - would otherwise leave the weights and the predictor's
    zram-awareness as they were at startup.  The zram writeback state is read
    again too.  A failed probe (None) keeps the last known type: None would get
    the HDD threshold with the SSD weight.
    """
    _tp.zram_writeback.clear()
    predictor = _tp.memory_predictor
    if predictor:
        predictor.zram = read_zram_swap() is not None
    if config.storage_type != "auto":
        return
    resolved_storage = detect_swap_storage_type()
    if resolved_storage is None or resolved_storage == config._resolved_storage_type:
        return
    logging.info(f"swap storage type changed from {config._resolved_storage_type} to {resolved_storage}")
    settings = storage_dependent_settings(resolved_storage, config._storage_base, config._explicitly_set)
    for key, value in settings.items():
        setattr(config, key, value)
    if predictor:
        predictor.swap_weight = config.oom_swap_weight


def init_config(args: argparse.Namespace | None = None) -> None:
    """Initialize the config namespace from all configuration sources.

    This should be called once at startup, after argument parsing.
    """
    if args is None:
        # Create a minimal args namespace if none provided
        args = argparse.Namespace()

    cfg, explicitly_set = load_config(args)
    _tp.zram_writeback.clear()

    ## Kept for reprobe_swap_storage(), which redoes the storage-dependent part.
    cfg["_explicitly_set"] = explicitly_set
    cfg["_storage_base"] = {key: cfg[key] for key in _STORAGE_DEPENDENT_KEYS}
    resolved_storage = cfg["storage_type"]
    if resolved_storage == "auto":
        resolved_storage = detect_swap_storage_type()
    cfg.update(storage_dependent_settings(resolved_storage, cfg["_storage_base"], explicitly_set))

    # Set all config values as attributes on the config class
    for key, value in cfg.items():
        setattr(config, key, value)

    # Set up freeze blacklist on the singleton
    _tp.freeze_blacklist = FreezeBlacklist(
        expiry_time=config.blacklist_expiry_time,
        max_skip_count=config.blacklist_max_skip_count,
        escalation_cap=config.blacklist_escalation_cap,
    )
    _tp.process_selector = GlobalProcessSelector(blacklist=_tp.freeze_blacklist)

    # Set up memory exhaustion predictor on the singleton
    if config.oom_protection:
        _tp.memory_predictor = MemoryExhaustionPredictor(
            swap_weight=config.oom_swap_weight,
            observation_window=config.oom_observation_window,
            horizon=config.oom_horizon,
            low_pct=config.oom_low_pct,
            floor_pct=config.oom_floor_pct,
            floor_mem_pct=config.oom_floor_mem_pct,
            zram=read_zram_swap() is not None,
        )
    else:
        _tp.memory_predictor = None

    # Set up debug_check_state function based on config
    global debug_check_state
    if config.debug_checkstate:
        debug_check_state = _debug_check_state
    else:
        debug_check_state = lambda a, b: None

    # Auto-enable diagnostic logging for dev/pre-release versions unless explicitly disabled
    if (
        "diagnostic_logging" not in explicitly_set
        and not config.diagnostic_logging
        and any(tag in __version__.lower() for tag in ("dev", "alpha", "beta", "rc", ".dirty"))
    ):
        config.diagnostic_logging = True
        logging.info("diagnostic logging auto-enabled for dev version %s", __version__)

    # Set up diagnostic_log function based on config
    # When disabled, set to None so `if diagnostic_log:` guards skip string formatting
    global diagnostic_log
    if config.diagnostic_logging:
        diagnostic_log = _diagnostic_log
    else:
        diagnostic_log = None


# Initialize with defaults immediately so the module can be imported
# (will be re-initialized in main() with proper args)
def _init_default_config() -> None:
    """Initialize config with defaults for module import compatibility."""
    defaults = get_defaults()
    for key, value in defaults.items():
        setattr(config, key, value)
    # Compute derived values
    if config.pgmajfault_scan_threshold is None:
        config.pgmajfault_scan_threshold = config.swap_page_threshold * 4
    config.max_acceptable_time_delta = config.interval / 8.0


_init_default_config()


class SystemState:
    """A "system state" is a collection of observed and calculated
    variables at a specific point of time.  We'll probably never have
    more than two instantiated objects - "last" and "current".  (This
    class replaces a bunch of global variables from version 0.8 -
    let's hope that the overhead in instantiation and garbage
    collection will be insignificant)
    """

    ## Class-level fallbacks.  SystemState objects are also built through
    ## __new__ (notably in the test suite), and every consumer of these must
    ## cope with them being absent anyway - (0, 0) refaults and no io_psi both
    ## mean "no information", which is exactly the pre-5.9/pre-4.20 situation.
    refaults: tuple[int, int] = (0, 0)
    io_psi: dict[str, dict[str, float | int]] | None = None

    def __init__(self) -> None:
        self.timestamp: float = time.time()
        vmstat = read_vmstat()  # one read per interval, shared by the three below
        self.pagefaults: int | None = self.get_pagefaults(vmstat)
        self.swapcount: tuple[int, ...] = self.get_swapcount(vmstat)
        self.psi: dict[str, dict[str, float | int]] | None = get_memory_pressure()  # None if PSI not available
        self.io_psi = get_io_pressure()  # None if PSI not available
        self.refaults = get_workingset_refaults(vmstat)  # (0, 0) on kernels below 5.9
        self.cooldown_counter: int = 0
        self.unfrozen_pid: tuple[int, ...] | list[int] | None = None
        self.timer_alert: bool = False

    def get_pagefaults(self, vmstat: dict[str, int] | None = None) -> int | None:
        """Major page fault counter (pgmajfault) from /proc/vmstat."""
        if vmstat is None:
            vmstat = read_vmstat()
        return vmstat.get("pgmajfault")

    def get_swapcount(self, vmstat: dict[str, int] | None = None) -> tuple[int, ...]:
        """Read swap counters from /proc/vmstat.

        Returns a 4-tuple: (pswpin, pswpout, zswpin, zswpout)
          - pswpin/pswpout: pages swapped to/from real swap device (disk I/O)
          - zswpin/zswpout: pages decompressed from / compressed into zswap pool
        zswp* counters are present on Linux 6.3+ and default to 0 on older kernels.
        """
        if vmstat is None:
            vmstat = read_vmstat()
        return tuple(vmstat.get(key, 0) for key in ("pswpin", "pswpout", "zswpin", "zswpout"))

    def check_swap_threshold(self, prev: SystemState) -> bool:
        self.cooldown_counter = prev.cooldown_counter
        if config.test_mode and not random.getrandbits(config.test_mode):
            self.cooldown_counter = prev.cooldown_counter + 1
            return True

        ## will return True if we have bidirectional traffic to swap,
        ## or if we have a big one-directional flow of data.
        ##
        ## Disk swap pages (pswpin/pswpout) are weighted by pswp_weight relative
        ## to zswap pages (zswpin/zswpout), since disk I/O is much slower (HDD:
        ## ~1000x, SSD: ~10-50x) than zswap compression/decompression.
        ## The effective threshold is swap_page_threshold * pswp_weight, which
        ## keeps backward-compat for disk-only systems while making the zswap
        ## trigger level storage-type-independent.
        ##
        ## The 0.1 epsilon prevents zero-product collapse when one direction is
        ## idle: a large one-directional flow still contributes to the product.
        pswp_weight = config.pswp_weight
        effective_threshold = config.swap_page_threshold * pswp_weight

        delta_disk_in = self.swapcount[0] - prev.swapcount[0]
        delta_disk_out = self.swapcount[1] - prev.swapcount[1]
        delta_zswap_in = self.swapcount[2] - prev.swapcount[2]
        delta_zswap_out = self.swapcount[3] - prev.swapcount[3]

        # pswp_weight scales disk pages up (not zswap pages down) so that
        # effective_threshold = swap_page_threshold * pswp_weight cancels out,
        # making the trigger level storage-type-independent.
        combined_in = delta_disk_in * pswp_weight + delta_zswap_in + 0.1
        combined_out = delta_disk_out * pswp_weight + delta_zswap_out + 0.1

        swap_product = (combined_in / effective_threshold) * (combined_out / effective_threshold)

        ## Total swap traffic actually observed, unweighted.  Used to decide
        ## whether there is enough of a swap signal to be worth amplifying.
        raw_swap_in = delta_disk_in + delta_zswap_in
        raw_swap_out = delta_disk_out + delta_zswap_out

        ## IO-pressure veto: a saturated disk raises memory PSI through
        ## page-cache refault alone.  When the disk is stalling everything and
        ## swap is meanwhile idle, this is an IO problem and suspending
        ## processes cannot help - it only moves a fixed IO budget from the
        ## victims to whatever is hogging the device.
        io_vetoed = False
        if config.io_pressure_veto and self.io_psi and "full" in self.io_psi:
            io_full = self.io_psi["full"].get("avg10", 0)
            ## Gate on the unamplified swap signal, not on the PSI floor: the
            ## veto only bites when PSI amplification is the sole reason we
            ## would trigger.  Real thrashing clears swap_product > 1.0 on its
            ## own and is therefore never vetoed, however busy the disk is.
            if io_full > config.io_pressure_threshold and swap_product <= 1.0:
                logging.debug(
                    f"IO pressure veto: io full avg10={io_full}%, "
                    f"swap in/out={raw_swap_in}/{raw_swap_out} - "
                    f"IO starvation, not thrashing"
                )
                io_vetoed = True

        ## PSI weight: amplify swap signal when memory pressure is detected
        ## Uses "some" (at least one task stalled) rather than "full" (all CPUs stalled),
        ## because "full" can be near-zero even during heavy thrashing on multi-core systems.
        psi_weight = 1.0
        ## Hoisted out of the PSI block so the diagnostic line can report it.
        ## None means "never computed" - the sample was vetoed, PSI was off or
        ## the swap floor blocked amplification.  Reporting the 1.0 default
        ## instead would read as "refaults were 100% anonymous", which is the
        ## exact inverse of the truth in the swap-full case.
        anon_fraction: float | None = None
        if not io_vetoed and config.use_psi and self.psi and "some" in self.psi:
            psi_some = self.psi["some"].get("avg10", 0)

            ## Only amplify a swap signal that actually exists.  Memory PSI is
            ## a percentage and reaches 50%+ on page-cache churn, so without a
            ## floor it can multiply a one-page trickle straight past 1.0.
            if min(raw_swap_in, raw_swap_out) < config.psi_swap_floor:
                logging.debug(
                    f"PSI not applied: swap in/out={raw_swap_in}/{raw_swap_out} "
                    f"below psi_swap_floor={config.psi_swap_floor}"
                )
            else:
                ## Trust memory PSI only insofar as it is anon-driven.  A
                ## refault of an anonymous page is thrashing; a refault of a
                ## file page is usually just something reading more data than
                ## fits in cache.  On kernels without the split counters the
                ## delta is zero and the fraction stays 1.0 (no damping), and
                ## so it does when either sample could not be read at all.
                anon_fraction = 1.0
                if self.refaults is not None and prev.refaults is not None:
                    delta_anon = self.refaults[0] - prev.refaults[0]
                    delta_file = self.refaults[1] - prev.refaults[1]
                    total_refaults = delta_anon + delta_file
                    ## A negative delta means the counters went backwards - a
                    ## reset, a per-cpu fold - and that is missing information,
                    ## not evidence of file-backed refaults.  Damping on it
                    ## would turn the amplifier into a suppressor on garbage.
                    if delta_anon >= 0 and delta_file >= 0 and total_refaults > 0:
                        anon_fraction = delta_anon / total_refaults
                        logging.debug(
                            f"refault split: anon={delta_anon} file={delta_file} anon_fraction={anon_fraction:.3f}"
                        )

                psi_weight = 1.0 + (psi_some / config.psi_threshold) * anon_fraction
                if psi_weight > 1.0:
                    logging.debug(f"PSI weight applied: some avg10={psi_some}%, weight={psi_weight:.2f}")

        ## A vetoed sample is a quiet sample, not an early return: it still has
        ## to fall through to the counter bookkeeping below, or whatever was
        ## suspended when the disk got busy would never be resumed.  (The veto
        ## only fires when swap_product <= 1.0 and it leaves psi_weight at 1.0,
        ## so the comparison below is already False - this is belt and braces.)
        ret = not io_vetoed and swap_product * psi_weight > 1.0
        ## Quiet samples (far below the trigger, nothing vetoed, nothing frozen
        ## or cooling down) are logged only as a once-a-minute heartbeat; they
        ## made up 99% of --diagnostic output.
        if diagnostic_log and (
            ret
            or io_vetoed
            or swap_product * psi_weight >= 0.01
            or prev.cooldown_counter
            or _tp.diagnostic_heartbeat_due("check_swap_threshold", self.timestamp)
        ):
            diagnostic_log(
                f"check_swap_threshold: "
                f"pswp_in={delta_disk_in} pswp_out={delta_disk_out} "
                f"zswap_in={delta_zswap_in} zswap_out={delta_zswap_out} "
                f"pswp_weight={pswp_weight} eff_threshold={effective_threshold:.0f} "
                f"combined_in={combined_in:.1f} combined_out={combined_out:.1f} "
                f"swap_product={swap_product:.4f} psi_weight={psi_weight:.2f} "
                f"io_vetoed={io_vetoed} "
                f"anon_fraction={'n/a' if anon_fraction is None else format(anon_fraction, '.3f')} "
                f"final={swap_product * psi_weight:.4f} trigger={ret}"
            )
        ## Increase or decrease the busy-counter ... or keep it where it is
        if ret:
            ## thrashing alert, increase the counter
            self.cooldown_counter = prev.cooldown_counter + 1
            if not prev.timer_alert:
                logging.debug(
                    "potential thrashing detected, but we got no timing alarm. Perhaps max_acceptable_time_delta should be tweaked down"
                )
                config.max_acceptable_time_delta /= 1.1
        elif (
            prev.cooldown_counter
            and prev.swapcount == self.swapcount
            and self.timestamp - prev.timestamp >= self.get_sleep_interval()
        ):
            ## not busy at all, and we have slept since the previous check.  Decrease counter.
            self.cooldown_counter = prev.cooldown_counter - 1
            if prev.timer_alert:
                logging.debug(
                    "we got a timer alert, even if the system is not busy.  Increasing the timer alert threshold"
                )
                config.max_acceptable_time_delta *= 1.1
        else:
            logging.debug(
                "prev.swapcount==self.swapcount: %s,  self.timestamp-prev.timestamp>=self.get_sleep_interval(): %s, self.timestamp-prev.timestamp: %s, self.get_sleep_interval(): %s"
                % (
                    prev.swapcount == self.swapcount,
                    self.timestamp - prev.timestamp >= self.get_sleep_interval(),
                    self.timestamp - prev.timestamp,
                    self.get_sleep_interval(),
                )
            )
            ## some swapin or swapout has been observed, or we haven't slept since previous run.  Keep the cooldown counter steady.
            ## (Hm - we risk that process A gets frozen but never unfrozen due to process B generating swap activity?)
        return ret

    def check_thrashing(self, prev: SystemState) -> bool:
        """Check if the system is thrashing using swap page counting with PSI amplification.

        Returns True if thrashing is detected, False otherwise.
        Uses swap page counting as the primary trigger. When PSI is available
        and enabled, it amplifies the swap signal (heavy PSI + small swap = trigger,
        but zero swap + any PSI = no trigger).
        """
        return self.check_swap_threshold(prev)

    def get_sleep_interval(self) -> float:
        return config.interval / (self.cooldown_counter + 1.0)

    def check_delay(self, expected_delay: float = 0) -> bool:
        """
        If the code execution takes a too long time it may be that we're thrashing and this process has been swapped out.
        (TODO: detect possible problem: wrong tuning of max_acceptable_time_delta causes this to always trigger)
        """
        delta = time.time() - self.timestamp - expected_delay
        if delta > config.max_acceptable_time_delta:
            ## Routine at debug level, but it is the only trace of the daemon
            ## itself stalling, so --diagnostic keeps it.
            (diagnostic_log or logging.debug)(
                "relatively big time delta observed. interval: %s cooldown_counter: %s expected delay: %s max acceptable delta: %s delta: %s time: %s frozen pids: %s.  (this message is to be expected every now and then as the max acceptable delta parameter is autotuned)"
                % (
                    config.interval,
                    self.cooldown_counter,
                    expected_delay,
                    config.max_acceptable_time_delta,
                    delta,
                    time.time(),
                    get_all_frozen_pids(),
                )
            )
            self.cooldown_counter += 2
            self.timer_alert = True
            return False
        return True


## How many job-control parents (shells) checkParents() freezes along with
## the selected process.
MAX_JOBCTRL_CHAIN = 32

## How many processes of a fork bomb are frozen in one go.  Every frozen pid
## is logged and persisted individually.
MAX_FORK_BOMB_FREEZE = 64
## How many descendants of those are stopped after them
MAX_FORK_BOMB_CHASE = 256


class ProcessSelector:
    """Base class for process selector classes.

    Those classes have two methods, scan() which will search for a
    suitable process to suspend, and update() to update state in the
    object, if needed.  scan is required
    """

    def scan(self) -> tuple[int, ...] | None:
        raise NotImplementedError()

    def update(self, prev: SystemState, curr: SystemState) -> None:
        pass

    @staticmethod
    def _is_kernel_thread(pid: int, stats: ProcessSelector.procstat) -> bool:
        """Kernel threads have kthreadd (pid 2) as parent, or are kthreadd itself."""
        return pid == 2 or stats.ppid == 2

    @staticmethod
    def _never_freeze(pid: int, stats: ProcessSelector.procstat) -> bool:
        """Processes no selector may pick: kernel threads, init, and the
        per-user systemd managers.  A frozen user manager stalls every user
        service and the desktop session along with it."""
        return pid == 1 or stats.cmd == "systemd" or ProcessSelector._is_kernel_thread(pid, stats)

    @staticmethod
    def _is_frozen(pid: int, stats: ProcessSelector.procstat) -> bool:
        """Check if a process is already frozen (SIGSTOP or cgroup freeze).

        Cgroup-frozen processes don't show state "T" in /proc/pid/stat,
        so we also check if the process's cgroup is in frozen_cgroup_paths.
        """
        if "T" in stats.state:
            return True
        if _tp.frozen_cgroup_paths:
            cgroup_path = get_cgroup_path(pid)
            if cgroup_path in _tp.frozen_cgroup_paths:
                return True
        return False

    ## cmajflt (major faults of reaped children) is only used by
    ## ProcessGroupProcessSelector, session and tty_nr only by checkParents()
    procstat = namedtuple(
        "procstat",
        ("cmd", "state", "majflt", "ppid", "pgrp", "cmajflt", "session", "tty_nr"),
        defaults=(0, 0, 0, 0),
    )

    def readStat(self, sfn: int | str) -> ProcessSelector.procstat | None:
        try:
            return self.readStat_(sfn)
        except (FileNotFoundError, ProcessLookupError):
            return None

    def readStat_(self, sfn: int | str) -> ProcessSelector.procstat:
        """
        helper method - reads the stats file and returns a tuple (cmd, state,
        majflt, pids)
        """
        if isinstance(sfn, int):
            sfn = "/proc/%s/stat" % sfn
        with open(sfn, "rb") as stat_file:
            stats = []
            stats_tx = stat_file.read().decode("utf-8", "ignore")
            stats_tx = stats_tx.split("(", 1)
            stats.append(stats_tx[0])
            stats_tx = stats_tx[1].rsplit(")", 1)
            stats.append(stats_tx[0])
            stats.extend(stats_tx[1].split(" ")[1:])
        return self.procstat(
            stats[1],
            stats[2],
            int(stats[11]),
            int(stats[3]),
            int(stats[4]),
            int(stats[12]),
            int(stats[5]),
            int(stats[6]),
        )

    @staticmethod
    def _does_job_control(parent: ProcessSelector.procstat, child: ProcessSelector.procstat) -> bool:
        """Whether parent looks like a shell doing job control on child: it
        has a terminal, and has put the child in a process group of its own
        in the same session.  A shell running a script doesn't, and neither
        does it react when the child stops."""
        return parent.tty_nr != 0 and parent.session == child.session and parent.pgrp != child.pgrp

    def checkParents(self, pid: int, ppid: int | None = None) -> tuple[int, ...]:
        """
        helper method - find a list of pids that should be suspended, given
        a pid (and for optimalization reasons, ppid if it's already
        known).

        If a process running under an interactive bash session gets
        suspended, the bash job control kicks in and causes havoc.
        Hence, we should check if the parent does job control, or is
        listed in cmd_jobctrllist (sudo).

        The walk is iterative and stops after MAX_JOBCTRL_CHAIN parents:
        a runaway recursive script can nest thousands of shells, with job
        control as well if it uses `set -m`.  Freezing the innermost ones
        stops the chain from growing.  The shell right above the cut does
        see its child stop, but that deep in a chain it is not one that
        somebody is typing in.
        """
        stats = self.readStat(pid)
        if not stats:
            return ()
        if ppid is None:
            ppid = stats.ppid
        chain = [pid]
        while ppid > 1 and len(chain) <= MAX_JOBCTRL_CHAIN and ppid not in chain:
            pstats = self.readStat(ppid)
            # Strip leading '-' from login shells (e.g., '-bash' -> 'bash')
            if not pstats:
                break
            if pstats.cmd.lstrip("-") not in config.cmd_jobctrllist and not self._does_job_control(pstats, stats):
                break
            chain.append(ppid)
            stats = pstats
            ppid = pstats.ppid
        return tuple(reversed(chain))


class OOMScoreProcessSelector(ProcessSelector):
    """
    Class containing one method for selecting a process to freeze,
    based on oom_score.  No stored state required.
    """

    def scan(self) -> tuple[int, ...] | None:
        oom_scores = glob.glob("/proc/*/oom_score")
        max = 0
        worstpid = None
        for fn in oom_scores:
            try:
                pid = int(fn.split("/")[2])
            except ValueError:
                continue
            try:
                with open(fn) as oom_score_file:
                    oom_score = int(oom_score_file.readline())
                stats = self.readStat(pid)
                if not stats:
                    continue
                if self._never_freeze(pid, stats):
                    continue
                if self._is_frozen(pid, stats):
                    logging.debug(
                        "oom_score: %s, cmd: %s, pid: %s, state: %s - no touch"
                        % (oom_score, stats.cmd, pid, stats.state)
                    )
                    continue
            except FileNotFoundError:
                continue
            if oom_score > 0:
                logging.debug("oom_score: %s, cmd: %s, pid: %s" % (oom_score, stats.cmd, pid))
                oom_score = apply_score_adjustments(oom_score, stats.cmd)
                if oom_score > max:
                    ## ignore self
                    if pid in (getpid(), getppid()):
                        continue
                    max = oom_score
                    worstpid = (pid, stats.ppid)
        logging.debug("oom scan completed - selected pid: %s" % (worstpid and worstpid[0]))
        if worstpid is not None:
            if diagnostic_log:
                diagnostic_log(f"OOMScoreProcessSelector: pid={worstpid[0]}, oom_score={max}")
            return self.checkParents(*worstpid)
        else:
            return None


class LastFrozenProcessSelector(ProcessSelector):
    """Class containing one method for selecting a process to freeze,
    simply refreezing the last unfrozen process.  The rationale is
    that if a process was just resumed and the system start thrashing
    again, it would probably be smart to freeze that process again -
    and it's also a very cheap operation to do.

    The preference only holds for `calm_period` seconds after the
    resume.  Thrashing that starts later says nothing about the
    resumed process, and returning to it anyway made the tool pick the
    same harmless victim over and over while something else was
    eating the memory.  Every hit also refreshes the process's
    blacklist entry, so without the decay that entry would never
    expire either.
    """

    def __init__(self, calm_period: float = 60.0) -> None:
        self.last_unfrozen_pid: tuple[int, ...] | list[int] | None = None
        self.last_unfrozen_time: float = 0.0
        self.calm_period: float = calm_period

    def update(self, prev: SystemState, cur: SystemState) -> None:
        if cur.unfrozen_pid:
            self.last_unfrozen_pid = cur.unfrozen_pid
            self.last_unfrozen_time = time.time()

    def scan(self) -> tuple[int, ...] | list[int] | None:
        """
        If a process was just resumed and the system start thrashing again, it would probably be smart to freeze that process again.  This is also a very cheap operation
        """
        logging.debug("last unfrozen_pid is %s", self.last_unfrozen_pid)
        if self.last_unfrozen_pid and time.time() - self.last_unfrozen_time > self.calm_period:
            logging.debug("last unfrozen_pid was resumed more than %ss ago - choosing afresh" % self.calm_period)
            self.last_unfrozen_pid = None
            return None
        ## unfreeze_something() hands back a list, the frozen items hold tuples
        if normalize_pids(self.last_unfrozen_pid) in [normalize_pids(p) for p in get_all_frozen_pids()]:
            logging.debug("last unfrozen_pid is already frozen")
            return None
        logging.debug("last unfrozen process return - selected pid: %s", self.last_unfrozen_pid)

        ## it may have exited already, in that case we should purge the record
        if self.last_unfrozen_pid and not [True for x in self.last_unfrozen_pid if self.readStat(x)]:
            self.last_unfrozen_pid = None
        ## a group has ended when no member is left, whatever its shells do
        if isinstance(self.last_unfrozen_pid, ProcessGroupPids) and not signal_targets(self.last_unfrozen_pid):
            self.last_unfrozen_pid = None

        return self.last_unfrozen_pid


class BlacklistProcessSelector(ProcessSelector):
    """Selects a blacklisted process that is alive and not currently frozen.

    When a process has been identified as a repeat offender (unfrozen then
    immediately causes re-thrashing), this selector prefers it as a freeze
    target so it gets frozen quickly without waiting for expensive scoring.
    """

    def __init__(self, blacklist: FreezeBlacklist) -> None:
        self.blacklist: FreezeBlacklist = blacklist

    def scan(self) -> tuple[int, ...] | None:
        for pids in list(self.blacklist.entries.keys()):
            ## a group has ended when no member is left, whatever its shells do
            if isinstance(pids, ProcessGroupPids) and not signal_targets(pids):
                continue
            # Check if any PID in the tuple is alive
            alive = False
            for pid in pids:
                stats = self.readStat(pid)
                if stats is not None:
                    alive = True
                    # Skip if already frozen
                    if self._is_frozen(pid, stats):
                        alive = False
                        break
            if alive:
                logging.debug("blacklist selector found alive unfrozen pids %s" % (pids,))
                return pids
        return None

    def update(self, prev: SystemState, cur: SystemState) -> None:
        pass


class CgroupPressureProcessSelector(ProcessSelector):
    """
    Selects a process from the cgroup with highest memory pressure.

    Uses per-cgroup memory.pressure PSI metrics to find which cgroup
    is causing the most memory stalls, then selects a process from
    that cgroup to freeze.

    This is more targeted than OOM scores because it identifies the
    actual source of memory pressure rather than just memory usage.
    """

    def __init__(self) -> None:
        self.cgroup_pressure_cache: dict[str, tuple[float, float]] = {}  # cgroup_path -> (timestamp, pressure)
        self.cache_ttl: float = 1.0  # Cache PSI readings for 1 second

    def get_cgroup_pressure(self, cgroup_path: str) -> float | None:
        """Get memory pressure for a cgroup, with caching."""
        now = time.time()

        # Check cache
        if cgroup_path in self.cgroup_pressure_cache:
            cached_time, cached_pressure = self.cgroup_pressure_cache[cgroup_path]
            if now - cached_time < self.cache_ttl:
                return cached_pressure

        # Read pressure from cgroup
        pressure_file = os.path.join(cgroup_path, "memory.pressure")
        try:
            with open(pressure_file) as f:
                for line in f:
                    if line.startswith("some "):
                        # Parse: some avg10=X.XX avg60=X.XX avg300=X.XX total=XXX
                        parts = line.strip().split()
                        for part in parts[1:]:
                            if part.startswith("avg10="):
                                pressure = float(part[6:])
                                self.cgroup_pressure_cache[cgroup_path] = (now, pressure)
                                return pressure
        except (FileNotFoundError, PermissionError, OSError, ValueError):
            pass

        return None

    def scan(self) -> tuple[int, ...] | None:
        """Find process in cgroup with highest memory pressure, weighted by OOM score.

        Combines cgroup pressure with per-process oom_score to avoid bias toward
        large aggregate cgroups (e.g., session-1.scope with 124 processes) over
        smaller cgroups with individual high-memory processes.
        """
        if not is_psi_available():
            return None

        max_score = 0
        worst_pid = None
        worst_cgroup = None

        # Scan all processes
        for stat_file in glob.glob("/proc/*/stat"):
            try:
                pid = int(stat_file.split("/")[2])
            except ValueError:
                continue

            # Skip self
            if pid in (getpid(), getppid()):
                continue

            # Get process stats
            stats = self.readStat(pid)
            if not stats:
                continue

            # Skip kernel threads
            if self._never_freeze(pid, stats):
                continue

            # Skip already frozen
            if self._is_frozen(pid, stats):
                continue

            # Get cgroup path
            cgroup_path = get_cgroup_path(pid)
            if not cgroup_path:
                continue

            # Get cgroup pressure
            pressure = self.get_cgroup_pressure(cgroup_path)
            if pressure is None:
                continue

            # Read per-process OOM score to weight the cgroup pressure.
            # This prevents large session cgroups (many processes, high aggregate
            # pressure) from always winning over smaller cgroups with individual
            # high-memory processes.
            try:
                with open(f"/proc/{pid}/oom_score") as f:
                    oom_score = int(f.readline())
            except (FileNotFoundError, PermissionError, OSError, ValueError):
                continue

            # Combined score: pressure * oom_score
            score = pressure * max(oom_score, 1)

            # Apply whitelist/blacklist score adjustments
            score = apply_score_adjustments(score, stats.cmd)

            if score > max_score:
                max_score = score
                worst_pid = (pid, stats.ppid)
                worst_cgroup = cgroup_path

        if worst_pid and max_score > 0:
            logging.debug(
                f"cgroup pressure scan - selected pid: {worst_pid[0]}, "
                f"cgroup: {worst_cgroup}, combined score: {max_score}"
            )
            if diagnostic_log:
                diagnostic_log(
                    f"CgroupPressureProcessSelector: pid={worst_pid[0]}, "
                    f"cgroup={worst_cgroup}, combined_score={max_score}"
                )
            return self.checkParents(*worst_pid)

        return None


class PageFaultingProcessSelector(ProcessSelector):
    """
    Selects the process that have had most page faults since previous
    run.  This method have two problems; it is relatively expensive in
    terms of memory usage since it needs to keep counts of the page
    faults for every process, secondly, "page fault" is not equivalent
    with "swap".  (When a process is started, loading the program code
    into memory is usually postponed - when pages that aren't loaded
    yet are needed, it's also a "page fault")
    """

    def __init__(self) -> None:
        ## TODO: garbage collection
        self.pagefault_by_pid: dict[int, int] = {}
        self.cooldown_counter: int = 0

    def update(self, prev: SystemState, cur: SystemState) -> None:
        self.cooldown_counter = cur.cooldown_counter
        if cur.pagefaults - prev.pagefaults > config.pgmajfault_scan_threshold:
            ## If we've had a lot of major page faults, refresh our state
            ## on major page faults.
            self.scan()

    def scan(self) -> tuple[int, ...] | None:
        ## TODO: garbage collection
        stat_files = glob.glob("/proc/*/stat")
        max = 0
        worstpid = None
        for fn in stat_files:
            try:
                pid = int(fn.split("/")[2])
            except ValueError:
                continue
            stats = self.readStat(fn)
            if not stats:
                continue
            if self._never_freeze(pid, stats):
                continue
            if stats.majflt > 0 and not self._is_frozen(pid, stats):
                prev = self.pagefault_by_pid.get(pid, 0)
                self.pagefault_by_pid[pid] = stats.majflt
                diff = stats.majflt - prev
                if config.test_mode:
                    diff += random.getrandbits(3)
                if not diff:
                    continue
                diff = apply_score_adjustments(diff, stats.cmd)
                if diff > max:
                    ## ignore self
                    if pid == getpid():
                        continue
                    max = diff
                    worstpid = (pid, stats.ppid)
                logging.debug("pagefault score: %s, cmd: %s, pid: %s" % (diff, stats.cmd, pid))
        logging.debug("pagefault scan completed - selected pid: %s" % (worstpid and worstpid[0]))
        ## give a bit of protection against whitelisted and innocent processes being stopped
        ## (TODO: hardcoded constants)
        if max > 4.0 / (self.cooldown_counter + 1.0):
            return self.checkParents(*worstpid)


class ForkBombPids(tuple):
    """Pids selected by ForkBombProcessSelector.  freeze_something() also
    stops their descendants, which they may have forked since the scan."""


class ForkBombProcessSelector(ProcessSelector):
    """
    Detects fork bombs and runaway recursive scripts.

    The kernel OOM killer scores processes one by one, so a few thousand
    small processes are never picked, and the per-process selectors find
    nothing worth freezing in any single one of them either.  This selector
    groups processes into families: a process belongs to the family of its
    parent when both have the same name, and orphans of the same name share
    a family per subreaper and cgroup.  A family of fork_bomb_threshold members or more
    that has grown by a tenth of that since the previous scan is taken for a
    fork bomb.  A big but steady pool, such as a prefork server's workers,
    is left alone.  The family's leaves - members with no children in it -
    are frozen, at most MAX_FORK_BOMB_FREEZE at a time, and freeze_something()
    then stops whatever they forked meanwhile.  They stay frozen for
    fork_bomb_hold seconds.  Freezing the leaf of a chain
    of nested scripts stops the chain from growing.  The whole family also
    gets oom_score_adj 1000, which is never reverted, so the kernel OOM
    killer, if it comes to that, kills the fork bomb rather than everything
    else on the box.
    """

    def __init__(self) -> None:
        self.adjusted: set[int] = set()
        ## Number of processes at the last scan that found nothing
        self.quiet_count: int | None = None
        ## Sizes of the big families at the previous scan
        self.family_sizes: dict[tuple[str, int, int, str | None], int] = {}

    def scan(self) -> tuple[int, ...] | None:
        threshold = config.fork_bomb_threshold
        if threshold <= 0:
            return None
        stat_files = glob.glob("/proc/*/stat")
        count = len(stat_files)
        ## Cheap gate: a family that was not there at the last quiet scan
        ## needs that many more processes on the box
        if count < threshold or (self.quiet_count is not None and count < self.quiet_count + threshold // 2):
            if self.quiet_count is not None:
                self.quiet_count = min(self.quiet_count, count)
            return None

        own = (getpid(), getppid())
        procs: dict[int, ProcessSelector.procstat] = {}
        for fn in stat_files:
            try:
                pid = int(fn.split("/")[2])
            except ValueError:
                continue
            stats = self.readStat(fn)
            if stats and stats.state not in ("Z", "X") and pid not in own and not self._never_freeze(pid, stats):
                procs[pid] = stats

        ## family root: the outermost ancestor of the same name
        roots: dict[int, int] = {}
        for pid in procs:
            chain = []
            seen = set()
            p = pid
            while p not in roots:
                chain.append(p)
                seen.add(p)
                parent = procs[p].ppid
                if parent not in procs or procs[parent].cmd != procs[p].cmd or parent in seen:
                    roots[p] = p
                    break
                p = parent
            for q in chain:
                roots[q] = roots[p]

        ## orphans of the same name share one family per subreaper (init and
        ## systemd managers are not in procs)
        groups: dict[tuple[str, int, int], list[int]] = {}
        for pid, root in roots.items():
            ppid = procs[root].ppid
            key3 = (procs[pid].cmd, ppid, 0) if ppid not in procs else (procs[pid].cmd, 0, root)
            groups.setdefault(key3, []).append(pid)

        ## ... and per cgroup, which keeps a bash service started by systemd
        ## out of the family of a fork bomb whose root is also a child of
        ## init.  Only big orphan groups are split, as every service on the
        ## box is an orphan.  Members gone before their cgroup is read are
        ## left out; without cgroup v2 nothing is split.
        families: dict[tuple[str, int, int, str | None], list[int]] = {}
        root_cgroups: dict[int, Any] = {}
        gone = object()
        for key3, members in groups.items():
            if key3[1] == 0 or len(members) < threshold // 2:
                families[(*key3, None)] = members
                continue
            for pid in members:
                root = roots[pid]
                if root not in root_cgroups:
                    cgroup = get_cgroup_path(root)
                    root_cgroups[root] = cgroup if cgroup or self.readStat(root) else gone
                if root_cgroups[root] is not gone:
                    families.setdefault((*key3, root_cgroups[root]), []).append(pid)

        previous = self.family_sizes
        self.family_sizes = {k: len(v) for k, v in families.items() if len(v) >= threshold // 2}
        growing = [
            (k, v)
            for k, v in families.items()
            if len(v) >= threshold and len(v) - previous.get(k, len(v)) >= threshold // 10
        ]
        if not growing:
            ## a fork bomb seen for the first time will have grown the box
            ## past the gate by the next scan
            self.quiet_count = count
            return None
        key, members = max(growing, key=lambda kv: len(kv[1]))

        member_set = set(members)
        parents = {procs[pid].ppid for pid in members if procs[pid].ppid in member_set}
        leaves = []
        for pid in sorted((pid for pid in members if pid not in parents), reverse=True):
            if not self._is_frozen(pid, procs[pid]):
                leaves.append(pid)
                if len(leaves) >= MAX_FORK_BOMB_FREEZE:
                    break
        if not leaves:
            ## contained - every leaf is already frozen
            self.quiet_count = count
            return None
        self.quiet_count = None

        logging.warning(
            "fork bomb suspected: %d processes named %r in one family, freezing the %d newest"
            % (len(members), key[0], len(leaves))
        )
        for pid in member_set - self.adjusted:
            try:
                with open("/proc/%d/oom_score_adj" % pid, "w") as f:
                    f.write("1000")
            except OSError:
                continue
            self.adjusted.add(pid)
        self.adjusted &= set(procs)
        return ForkBombPids(leaves)


class ProcessGroupPids(tuple):
    """Pids selected by ProcessGroupProcessSelector: the job-control shells
    above process group `pgid`, then its members, parents first.  Only the
    first `paced` of them - the shells - are paced when frozen or resumed.
    A member whose pid no longer belongs to `pgid` is not signalled, see
    signal_targets()."""

    paced: int = 0
    pgid: int = 0


def signal_targets(pids: tuple[int, ...], resume: bool = False) -> tuple[int, ...]:
    """The pids of a frozen item that are to be signalled now.

    A process group item may be refrozen or resumed long after it was
    selected.  By then a member may have exited and its pid been reused by
    an unrelated process, so only members still in the group are kept.
    The shells above the group are kept as they are.  If no member is left,
    there is nothing to freeze, but the shells still have to be resumed.
    """
    if not isinstance(pids, ProcessGroupPids) or not pids.pgid:
        return pids
    reader = ProcessSelector()
    members = []
    for pid in pids[pids.paced :]:
        stats = reader.readStat(pid)
        if stats and stats.pgrp == pids.pgid:
            members.append(pid)
    keep = bool(members) or resume
    ret = ProcessGroupPids(pids[: pids.paced] + tuple(members) if keep else ())
    ret.paced = pids.paced if keep else 0
    ret.pgid = pids.pgid
    return ret


## A fault sample older than this says nothing about the current episode;
## ProcessGroupProcessSelector takes a fresh one instead of choosing on it.
PGROUP_SAMPLE_MAX_AGE = 60.0


class ProcessGroupProcessSelector(ProcessSelector):
    """
    Selects a whole process group that causes most of the major page faults.

    The per-pid selectors lose against a job that respawns its workers:
    `find / | xargs -n100 grep` starts a new grep every 100 files, so the
    worst faulter at any moment is a process that exits before it can be
    signalled, and the selectors fall through to whatever long-lived
    process they can catch.  This selector adds up, per process group, the
    major faults since its previous sample of every member, and those of
    children the members have reaped (`cmajflt` in /proc/<pid>/stat), so
    the faults of a grep that is gone still count for the job.  A child
    seen in the previous sample has had its faults up to then counted for
    its own group already, so those are taken off its parent's again.

    It only acts when demand is concentrated: one group must account for
    more than `pgroup_share` percent of all the faults on the box, and
    fault at the rate that counts as thrashing, more than
    swap_page_threshold major faults per `interval` since the previous
    sample.  With the real culprit frozen, an idle group faulting a
    handful of times holds most of what is left.  If no group passes,
    demand is spread out, and the other selectors pick one process at a
    time as before.  The group's members are then frozen parents first, so the respawning parent cannot start a new worker
    behind the freeze, and with the job-control shells above the group, as
    checkParents() does for a single process.

    The share is of raw fault counts, so the blacklist multiplier cannot
    lift a minor faulter over it; it only ranks the groups that pass.  A
    group with a whitelisted member, such as the window manager, is not
    ineligible, but its faults are divided by whitelist_score_divider, for
    the share and the ranking alike: at the default 50 % it must cause 64
    times as many faults as everything else together.

    A short-lived child that was never sampled counts for its parent's
    group even when it ran in a group of its own, and so does a child the
    last-known parent of which did not reap it.  The selector samples on
    every tick of a cooldown, and on a burst of major faults, so that the
    scan after a re-clog has a recent sample to compare with.  A scan
    without a sample at most PGROUP_SAMPLE_MAX_AGE seconds old only takes
    one.
    """

    def __init__(self) -> None:
        ## pid -> (ppid, majflt + cmajflt) at the last sample
        self.faults_by_pid: dict[int, tuple[int, int]] = {}
        self.sampled_at: float | None = None
        ## whether scan() has sampled since the last update(), in which case
        ## update() leaves it for this tick
        self.scanned: bool = False
        ## read here, as reading a file during a thrash may wait for the disk
        self.shells = frozenset(get_shells_from_etc())

    def update(self, prev: SystemState, cur: SystemState) -> None:
        scanned, self.scanned = self.scanned, False
        if scanned or config.pgroup_share <= 0:
            return
        surge = (
            cur.pagefaults is not None
            and prev.pagefaults is not None
            and cur.pagefaults - prev.pagefaults > config.pgmajfault_scan_threshold
        )
        if cur.cooldown_counter > 0 or surge:
            self._sample()

    def _sample(
        self,
    ) -> tuple[dict[int, list[tuple[int, ProcessSelector.procstat]]], dict[int, int], int, bool, float]:
        """Read every process and compare with the previous sample.

        Returns the members per group, the new faults per group, the total
        of new faults, whether the previous sample was fresh enough to
        compare with, and its age in seconds.
        """
        now = time.monotonic()
        previous = self.faults_by_pid
        age = now - self.sampled_at if self.sampled_at is not None else 0.0
        fresh = self.sampled_at is not None and 0 <= age <= PGROUP_SAMPLE_MAX_AGE

        faults: dict[int, tuple[int, int]] = {}
        delta: dict[int, int] = {}
        procs: dict[int, ProcessSelector.procstat] = {}
        for fn in glob.glob("/proc/*/stat"):
            try:
                pid = int(fn.split("/")[2])
            except ValueError:
                continue
            stats = self.readStat(fn)
            if not stats or self._is_kernel_thread(pid, stats):
                continue
            procs[pid] = stats
            faults[pid] = (stats.ppid, stats.majflt + stats.cmajflt)
            delta[pid] = faults[pid][1] - previous.get(pid, (0, 0))[1]
        ## A sampled child that is gone now has been reaped, and its faults
        ## - those of its whole life - went into its parent's cmajflt.  The
        ## ones up to the previous sample were counted for the child then.
        for pid, (ppid, counted) in previous.items():
            if pid not in faults and ppid in delta:
                delta[ppid] -= counted
        self.faults_by_pid = faults
        self.sampled_at = now

        groups: dict[int, list[tuple[int, ProcessSelector.procstat]]] = {}
        group_faults: dict[int, int] = {}
        total = 0
        for pid, stats in procs.items():
            d = max(0, delta[pid])
            total += d
            groups.setdefault(stats.pgrp, []).append((pid, stats))
            group_faults[stats.pgrp] = group_faults.get(stats.pgrp, 0) + d
        return groups, group_faults, total, fresh, age

    def scan(self) -> ProcessGroupPids | None:
        share = config.pgroup_share
        if share <= 0:
            return None
        groups, group_faults, total, fresh, age = self._sample()
        self.scanned = True
        if not fresh:
            logging.debug("process group scan: sample taken, nothing selected")
            return None
        if not total:
            return None

        own = (getpid(), getppid())
        ## A share of a handful of faults is noise: with the real culprit
        ## frozen, any group that faults at all holds most of what is left.
        ## A group must fault at the thrashing rate, per interval of the
        ## sample's age; a cooldown tick is shorter, and counts as one.
        floor = config.swap_page_threshold * max(1.0, age / config.interval)
        ## (rank, weighted faults) of each group above the share
        passing: dict[int, tuple[float, float]] = {}
        shell_names = self.shells.union(config.cmd_jobctrllist)
        for pgrp, members in groups.items():
            raw = group_faults[pgrp]
            if pgrp <= 0 or raw <= floor:
                continue
            if any(pid in own or self._never_freeze(pid, stats) for pid, stats in members):
                continue
            weighted = float(raw)
            ## A whitelisted member (the window manager, the session) weights
            ## the whole group down.  Shells and sudo don't count: they are
            ## whitelisted, but `bash script.sh` or `sh -c` is a job like any.
            if any(
                stats.cmd in config.cmd_whitelist and stats.cmd.lstrip("-") not in shell_names for _, stats in members
            ):
                weighted /= config.whitelist_score_divider
            ## the rest of the box is not reweighted for this group's sake
            if weighted * 100 <= share * (weighted + total - raw):
                continue
            rank = weighted
            if any(stats.cmd in config.cmd_blacklist for _, stats in members):
                rank *= config.blacklist_score_multiplier
            passing[pgrp] = (rank, weighted)
        if not passing:
            logging.debug("process group scan: no group above %s%% of %d faults" % (share, total))
            return None
        pgrp = max(passing, key=lambda g: passing[g][0])

        procs = {pid: stats for pid, stats in groups[pgrp] if stats.state not in ("Z", "X")}

        def depth(pid: int) -> int:
            d = 0
            seen = {pid}
            while procs[pid].ppid in procs and procs[pid].ppid not in seen:
                pid = procs[pid].ppid
                seen.add(pid)
                d += 1
            return d

        members = sorted(procs, key=lambda pid: (depth(pid), pid))
        unfrozen = [pid for pid in members if not self._is_frozen(pid, procs[pid])]
        if not unfrozen:
            return None
        unfrozen = unfrozen[:MAX_FORK_BOMB_FREEZE]
        top = members[0]
        shells = tuple(pid for pid in self.checkParents(top, procs[top].ppid)[:-1] if pid not in procs)

        logging.info(
            "process group %d caused %d%% of %d major faults, freezing %d of its %d processes"
            % (pgrp, 100 * group_faults[pgrp] / total, total, len(unfrozen), len(procs))
        )
        if diagnostic_log:
            diagnostic_log(
                f"ProcessGroupProcessSelector: pgrp={pgrp}, faults={group_faults[pgrp]}, "
                f"weighted={passing[pgrp][1]}, rank={passing[pgrp][0]}, total={total}"
            )
        ret = ProcessGroupPids(shells + tuple(unfrozen))
        ret.paced = len(shells)
        ret.pgid = pgrp
        return ret


class GlobalProcessSelector(ProcessSelector):
    """
    This is a collection of the various process selectors.
    """

    def __init__(self, blacklist: FreezeBlacklist | None = None) -> None:
        ## Sets up a prioritized list of selectors:
        ## * LastFrozenProcessSelector is the cheapest and it's surely
        ##   smart to be quick on refreezing a recently unfrozen process
        ##   if unfreezing it causes immediate swap problems.  So it's
        ##   the first method.
        ## * BlacklistProcessSelector targets known repeat offenders that
        ##   were previously identified by LastFrozenProcessSelector.
        ## * CgroupPressureProcessSelector is the best at targeting but
        ##   slightly more expensive
        ## * ProcessGroupProcessSelector only fires when one process group
        ##   causes most of the faults, such as a job respawning workers too
        ##   fast for the per-pid selectors to catch
        ## * OOMScoreProcessSelector is cheaper than
        ##   PageFaultingProcessSelector()
        ## * PageFaultingProcessSelector() is expensive and gives many false
        ##   positives, so it's last.
        ## I'm not sure if we need all of those.  Perhaps it would make sense
        ## to shed some of the older obsoleted selecting methods (TODO).
        self.blacklist: FreezeBlacklist | None = blacklist
        ## The window in which a re-offence counts as caused by the resume
        ## is the same one the blacklist forgets an offender after.
        selectors: list[ProcessSelector] = [
            LastFrozenProcessSelector(calm_period=blacklist.expiry_time)
            if blacklist is not None
            else LastFrozenProcessSelector(),
        ]
        if blacklist is not None:
            selectors.append(BlacklistProcessSelector(blacklist))
        selectors.extend(
            [
                CgroupPressureProcessSelector(),
                ProcessGroupProcessSelector(),
                OOMScoreProcessSelector(),
                PageFaultingProcessSelector(),
            ]
        )
        self.collection: list[ProcessSelector] = selectors
        self.scan_method_count: int = 0
        ## Checked before the round-robin: a fork bomb outgrows anything
        ## the other selectors could free one process at a time
        self.fork_bomb_selector: ForkBombProcessSelector = ForkBombProcessSelector()

    def update(self, prev: SystemState, cur: SystemState) -> None:
        if cur.unfrozen_pid:
            self.scan_method_count = 0
        for c in self.collection:
            c.update(prev, cur)

    def scan(self) -> tuple[int, ...] | None:
        logging.debug("scan_processes")

        ret = self.fork_bomb_selector.scan()
        if ret:
            if diagnostic_log:
                diagnostic_log(f"selected pids {ret} via ForkBombProcessSelector")
            return ret

        ## a for loop here to make sure we fall back on the next method if the first method fails to find anything.
        for i in range(0, len(self.collection)):
            selector = self.collection[self.scan_method_count % len(self.collection)]
            logging.debug("scan method: %s" % (self.scan_method_count % len(self.collection)))
            ret = selector.scan()
            self.scan_method_count += 1
            if ret:
                # When LastFrozenProcessSelector fires, it means the last
                # unfrozen process is being re-selected because thrashing
                # resumed immediately.  Record this as a repeat offender.
                if isinstance(selector, LastFrozenProcessSelector) and self.blacklist is not None:
                    self.blacklist.add(ret)
                if diagnostic_log:
                    diagnostic_log(
                        f"selected pids {ret} via {type(selector).__name__} (method #{self.scan_method_count - 1})"
                    )
                return ret

    logging.debug("found nothing to stop!? :-(")


def get_date_string() -> str:
    if config.date_human_readable:
        now = datetime.now()
        return now.strftime("%Y-%m-%d %H:%M:%S") + f".{now.microsecond // 1000:03d}"
    else:
        return str(time.time())


## Seconds to wait for ps.  It can hang on a process that is stuck, and the
## stop signals are looked for only once it is done.
PS_TIMEOUT = 2


## returns string with detailed process information
def get_process_info(pid: int) -> str:
    try:
        ## TODO: we should fetch this information from /proc filesystem instead of using ps
        ## ps inherits the blocked stop signals (see block_stop_signals()).
        ## Unblocking them takes a preexec_fn, thus a real fork() instead of a
        ## vfork(), which may fail when memory is short.  The timeout uses
        ## SIGKILL, so it does without.
        info = check_output(["ps", "-p", str(pid), "uf"], timeout=PS_TIMEOUT).decode("utf-8", "ignore")
        info = info.split("\n")[1]
        info = info.split()
        if len(info) >= 4:
            return "u:%10s  CPU:%5s%%  MEM:%5s%%  CMD: %s" % (info[0], info[2], info[3], " ".join(info[10:]))
        else:
            return "No information available, the process was probably killed or 'ps' returns unexpected output."
    except TimeoutExpired:
        logging.info("Could not fetch process user information, ps took too long")
        return "problem fetching process information"
    except Exception:
        logging.info("Could not fetch process user information, the process is probably gone")
        return "problem fetching process information"


def ignore_failure(method: Callable[..., Any]) -> Callable[..., None]:
    def _try_except_pass(*args: Any, **kwargs: Any) -> None:
        try:
            method(*args, **kwargs)
        except Exception:
            logging.critical("Exception ignored", exc_info=True)

    return _try_except_pass


## One state file and one log file (config.state_file, config.log_file).
## state file can be monitored, i.e. through nagios.  todo: advanced logging


def cgroup_state_file() -> str:
    """The list of frozen cgroups, beside the list of frozen pids."""
    return FROZEN_CGROUP_FILE if config.state_file == FROZEN_PID_FILE else config.state_file + ".cgroups"


def check_paths() -> None:
    """Exit if the log or state file can't be there.

    Writing them at a freeze is not allowed to fail (see log_frozen), so
    otherwise the daemon would die in the middle of the emergency.
    """
    for option, path in (("--log-file", config.log_file), ("--state-file", config.state_file)):
        if os.path.isdir(path):
            sys.exit(f"thrash-protect: {option}: {path} is a directory")
        if not os.path.isdir(os.path.dirname(path)):
            sys.exit(f"thrash-protect: {option}: no directory for {path}")


def _write_log_entry(action: str, pid: int, log_user_data: bool, all_frozen: list[tuple[int, ...]]) -> None:
    """Write a log entry to the thrash-protect log file."""
    with open(config.log_file, "ab") as logfile:
        if log_user_data:
            logfile.write(
                (
                    "%s - %s   pid %5s - %s - list: %s\n"
                    % (get_date_string(), action, str(pid), get_process_info(pid), all_frozen)
                ).encode("utf-8")
            )
        else:
            if all_frozen:
                logfile.write(
                    ("%s - %s pid %s - frozen list: %s\n" % (get_date_string(), action, pid, all_frozen)).encode(
                        "utf-8"
                    )
                )
            else:
                logfile.write(("%s - %s pid %s\n" % (get_date_string(), action, pid)).encode("utf-8"))


def _update_frozen_pid_file(all_frozen: list[tuple[int, ...]]) -> None:
    """Update or remove the frozen PID list file and cgroup list file."""
    if all_frozen:
        with open(config.state_file, "w") as f:
            f.write(" ".join([" ".join([str(pid) for pid in pid_group]) for pid_group in all_frozen]) + "\n")
    else:
        try:
            unlink(config.state_file)
        except (FileNotFoundError, OSError):
            pass
    # Also persist frozen cgroup paths for crash recovery
    if _tp.frozen_cgroup_paths:
        with open(cgroup_state_file(), "w") as f:
            for path in _tp.frozen_cgroup_paths:
                f.write(path + "\n")
    else:
        try:
            unlink(cgroup_state_file())
        except (FileNotFoundError, OSError):
            pass


# Intentionally has no @ignore_failure — every frozen PID must be logged
# and persisted for crash recovery.  Operations are lightweight local file
# writes, so failure indicates a serious problem.
def log_frozen(pid: int) -> None:
    all_frozen = get_all_frozen_pids()
    _write_log_entry("frozen", pid, config.log_user_data_on_freeze, all_frozen)
    _update_frozen_pid_file(all_frozen)


# Uses @ignore_failure because it gathers extra process info (get_process_info)
# that may fail for exited processes.  Failing to log an unfreeze is tolerable
# since the process is already unfrozen.
@ignore_failure
def log_unfrozen(pid: int) -> None:
    all_frozen = get_all_frozen_pids()
    _write_log_entry("unfrozen", pid, config.log_user_data_on_unfreeze, all_frozen)
    _update_frozen_pid_file(all_frozen)


def _debug_check_state(pid: int, should_be_suspended: bool = False) -> None:
    procstate = ProcessSelector().readStat(pid)
    if not procstate and not should_be_suspended:
        return
    if not procstate:
        logging.warn("Pid %s should be suspended, but is gone" % pid)
        return
    is_suspended = "T" in procstate.state
    if is_suspended != should_be_suspended:
        logging.warn("Pid %s - state: %s, should_be_suspended: %s - mismatch" % (pid, procstate, should_be_suspended))


# debug_check_state is set up by init_config() based on debug_checkstate setting
debug_check_state = lambda a, b: None


def _diagnostic_log(msg: str) -> None:
    """Log diagnostic information at INFO level (only called when --diagnostic is enabled)."""
    logging.info("DIAGNOSTIC: %s" % msg)


# diagnostic_log is set up by init_config() based on diagnostic_logging setting.
# When disabled, set to None so `if diagnostic_log:` guards skip string formatting.
diagnostic_log = None


class _BlacklistEntry:
    """A single entry in the freeze blacklist."""

    __slots__ = ("last_refreshed", "skip_remaining", "allowance")

    def __init__(self, now: float, max_skip_count: int) -> None:
        self.last_refreshed: float = now
        self.skip_remaining: int = max_skip_count
        ## The allowance this offender has earned.  Grows on re-offence; the
        ## entry is discarded wholesale by expire(), so behaving for a full
        ## expiry window is what resets it.
        self.allowance: int = max_skip_count


class FreezeBlacklist:
    """Tracks processes that cause immediate re-thrashing after unfreeze.

    When a process is unfrozen and immediately causes thrashing again,
    it gets blacklisted. Blacklisted processes:
    1. Are preferred targets for freezing (via BlacklistProcessSelector)
    2. Stay frozen longer (skipped during unfreeze cycles)
    """

    def __init__(self, expiry_time: float = 60.0, max_skip_count: int = 3, escalation_cap: int = 8) -> None:
        self.entries: dict[tuple[int, ...], _BlacklistEntry] = {}
        self.expiry_time: float = expiry_time
        self.max_skip_count: int = max_skip_count
        ## Below 1 the cap would sit under the base allowance, so a re-offender
        ## would come out with a *shorter* hold than a first offender.
        self.escalation_cap: int = max(1, escalation_cap)

    def add(self, pids: tuple[int, ...] | list[int]) -> None:
        """Add a blacklist entry, or escalate an existing one.

        A first offence gets max_skip_count.  Each re-offence adds another
        max_skip_count to the allowance, capped at max_skip_count *
        escalation_cap, so a process that keeps re-thrashing on resume stays
        suspended longer each time round rather than getting the same short
        hold forever.  Escalation survives partial consumption of the current
        allowance; only expire() takes it away.
        """
        ## a ProcessGroupPids key keeps its pacing for BlacklistProcessSelector
        pids = pids if isinstance(pids, tuple) else tuple(pids)
        now = time.time()
        entry = self.entries.get(pids)
        if entry is None:
            self.entries[pids] = _BlacklistEntry(now, self.max_skip_count)
            logging.debug("blacklisted pids %s (skip_remaining=%d)" % (pids, self.max_skip_count))
            return
        cap = self.max_skip_count * self.escalation_cap
        entry.allowance = min(entry.allowance + self.max_skip_count, cap)
        entry.skip_remaining = entry.allowance
        entry.last_refreshed = now
        logging.debug("blacklist escalated for pids %s (skip_remaining=%d)" % (pids, entry.skip_remaining))

    def is_blacklisted(self, pids: tuple[int, ...] | list[int]) -> bool:
        """Check if a PID tuple is currently blacklisted."""
        return tuple(pids) in self.entries

    def should_skip_unfreeze(self, pids: tuple[int, ...] | list[int]) -> bool:
        """Check if this item should be skipped during unfreeze.

        If blacklisted and skip_remaining > 0, decrements and returns True.
        Otherwise returns False.
        """
        entry = self.entries.get(tuple(pids))
        if entry is None:
            return False
        if entry.skip_remaining > 0:
            entry.skip_remaining -= 1
            logging.debug("skipping unfreeze of blacklisted pids %s (skip_remaining=%d)" % (pids, entry.skip_remaining))
            return True
        return False

    def expire(self) -> None:
        """Remove entries older than expiry_time."""
        now = time.time()
        expired = [pids for pids, entry in self.entries.items() if now - entry.last_refreshed > self.expiry_time]
        for pids in expired:
            del self.entries[pids]
            logging.debug("blacklist entry expired for pids %s" % (pids,))

    def clear(self) -> None:
        """Remove all entries."""
        self.entries.clear()


## SIGINT and SIGHUP are Ctrl-C and a closed terminal, when started by hand.
STOP_SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)


class ThrashProtectState:
    """Encapsulates the runtime state of thrash-protect.

    Holds frozen process tracking, process selectors, and the OOM predictor.
    Provides freeze/unfreeze/cleanup methods that operate on this state.
    """

    def __init__(self) -> None:
        self.frozen_items: list[tuple[str, ...]] = []
        ## Ticks remaining before an OOM-driven freeze may be released.  See
        ## note_oom_freeze() for why the swap-based cooldown cannot serve here.
        self.oom_hold_counter: int = 0
        self.frozen_cgroup_paths: set[str] = set()
        ## Frozen fork bomb items and when they may be resumed.  Resuming a
        ## fork bomb restarts it, so these are held past the OOM hold.
        self.held_until: dict[tuple[str, ...], float] = {}
        self.num_unfreezes: int = 0
        self.freeze_blacklist: FreezeBlacklist = FreezeBlacklist()
        self.process_selector: GlobalProcessSelector = GlobalProcessSelector(blacklist=self.freeze_blacklist)
        self.memory_predictor: MemoryExhaustionPredictor | None = None
        self._init_floor_state()
        ## Last time each periodic diagnostic heartbeat was written.
        self.diagnostic_heartbeats: dict[str, float] = {}
        ## When /proc/swaps is next probed; init_config() probed it at startup.
        self.next_swap_reprobe: float = time.monotonic() + SWAP_REPROBE_INTERVAL
        ## zram device name -> backing device holding written-back pages, or None.
        self.zram_writeback: dict[str, str | None] = {}
        # Lazily cached cgroup path for our own process.
        # Sentinel "_unset" distinguishes "not computed" from None (no cgroup).
        self._own_cgroup_path: str | None = "_unset"
        ## The signals stop_requested() looks for, and the one that has come.
        self.stop_signals: set[signal.Signals] = set()
        self.stop_signal: int | None = None

    def reset(self) -> None:
        """Reset all state (useful for testing)."""
        self.frozen_items = []
        self.oom_hold_counter = 0
        self.frozen_cgroup_paths.clear()
        self.held_until = {}
        self.num_unfreezes = 0
        self.freeze_blacklist = FreezeBlacklist()
        self.process_selector = GlobalProcessSelector(blacklist=self.freeze_blacklist)
        self.memory_predictor = None
        self._init_floor_state()
        self.diagnostic_heartbeats = {}
        self.next_swap_reprobe = time.monotonic() + SWAP_REPROBE_INTERVAL
        self.zram_writeback = {}
        self._own_cgroup_path = "_unset"
        self.stop_signals = set()
        self.stop_signal = None

    def block_stop_signals(self) -> None:
        """Keep the STOP_SIGNALS pending until the main loop asks for them.

        Whatever the signal interrupted - a SIGSTOP not yet recorded in
        frozen_items, an item taken off it but not yet resumed, cleanup() -
        would leave processes suspended.  Blocked, it can't interrupt
        anything, so there is no handler and no exception to get right.
        They stay blocked until the process exits, so another signal can't
        interrupt cleanup() either.
        """
        ## A blocked signal is kept pending even if it is ignored.  SIGINT is
        ## ignored in the background jobs of a shell script, SIGHUP under nohup.
        self.stop_signals = {s for s in STOP_SIGNALS if signal.getsignal(s) != signal.SIG_IGN}
        signal.pthread_sigmask(signal.SIG_BLOCK, self.stop_signals)

    def pause(self, seconds: float) -> None:
        """Sleep, but not past a request to stop."""
        if not self.stop_signals:
            time.sleep(seconds)
        elif self.stop_signal is None:
            received = signal.sigtimedwait(self.stop_signals, seconds)
            if received:
                self.stop_signal = received.si_signo

    def stop_requested(self) -> bool:
        if self.stop_signals:
            self.pause(0)
        return self.stop_signal is not None

    def _init_floor_state(self) -> None:
        ## The floor targets the biggest memory consumer directly: at the floor
        ## the question is who holds the memory, not who is faulting.
        self.floor_selector: ProcessSelector = OOMScoreProcessSelector()
        ## pids of items the floor suspended, as freeze_something() returned them.
        self.floor_frozen: list[tuple[int, ...]] = []
        ## Ticks before the floor may try again after finding nothing to suspend.
        self.floor_backoff: int = 0
        ## Things said once per floor episode.
        self.floor_logged: set[str] = set()

    def maybe_reprobe_swap_storage(self, now: float, busy: bool = False) -> None:
        """Call reprobe_swap_storage() once SWAP_REPROBE_INTERVAL has passed (monotonic `now`).

        Not while busy or while anything is frozen, so the thresholds do not
        change in the middle of an episode; it is done on the next quiet tick.
        """
        if busy or self.frozen_items or now < self.next_swap_reprobe:
            return
        self.next_swap_reprobe = now + SWAP_REPROBE_INTERVAL
        reprobe_swap_storage()

    def diagnostic_heartbeat_due(self, key: str, now: float, interval: float = 60.0) -> bool:
        """Whether a quiet diagnostic line for `key` should be written now.

        Always while anything is frozen - those ticks explain how long it
        stays frozen - and otherwise at most once per `interval` seconds, the
        first time included.  A clock stepping backwards counts as due.
        """
        if self.frozen_items:
            return True
        last = self.diagnostic_heartbeats.get(key)
        if last is not None and 0 <= now - last < interval:
            return False
        self.diagnostic_heartbeats[key] = now
        return True

    def get_all_frozen_pids(self) -> list[tuple[int, ...]]:
        """Get combined list of all frozen pids (both SIGSTOP and cgroup frozen)."""
        return [unpack_frozen_item(item)[2] for item in self.frozen_items]

    def note_oom_freeze(self) -> None:
        """Arm the hold that stops an OOM-driven freeze being released at once.

        The unfreeze criterion in the main loop is `cooldown_counter`, which is
        written by check_swap_threshold from swap traffic and bumped by
        check_delay() on a timer alert.  Neither measures memory headroom, so a
        freeze ordered by the OOM predictor has nothing holding it: when swap is
        full there is no swap traffic to count, the counter is already zero, and
        the next tick resumes the process "because the box is not thrashing" -
        which is precisely the situation it was frozen for.

        The hold is global, not per-process: while it is armed *nothing* is
        resumed, including items suspended earlier by the swap detector.  A
        prediction says the whole box is in trouble, so that is the intended
        reading, but it is deliberately modest - it is not an attempt to decide
        how long any one process should stay down.  A repeat offender earns a
        longer hold through FreezeBlacklist escalation instead.

        A negative `oom_hold_ticks` would make `may_unfreeze()` false for ever
        and send the counter runaway-negative, so it is clamped here rather than
        trusted; 0 disables the hold.
        """
        self.oom_hold_counter = max(0, config.oom_hold_ticks)

    def tick_oom_hold(self) -> None:
        """Age the OOM hold by one tick.  Call once per loop iteration."""
        if self.oom_hold_counter > 0:
            self.oom_hold_counter -= 1

    def may_unfreeze(self, cooldown_counter: int) -> bool:
        """Whether anything may be resumed this tick.

        Both criteria have to agree: no thrashing (the swap-based cooldown) and
        no OOM hold outstanding.
        """
        return not cooldown_counter and not self.oom_hold_counter

    def _floor_log_once(self, key: str, msg: str, *args: Any) -> None:
        if key not in self.floor_logged:
            self.floor_logged.add(key)
            logging.info(msg, *args)

    def floor_freeze(self) -> tuple[int, ...]:
        """Act on the memory floor: suspend the biggest consumer, bounded.

        Suspending frees no memory, so a box parked under the floor stays
        there; without a bound it would lose one more process every hold
        period until everything was stopped, which is worse than an OOM kill.
        The aim is friction - slow the biggest consumers and buy the operator
        time - so at most `oom_floor_max_frozen` floor-suspended items are kept,
        and after that the floor only re-arms the hold, keeping them (and
        everything else) suspended until it clears.  Returns the pids
        suspended now, () if none.
        """
        frozen = self.get_all_frozen_pids()
        self.floor_frozen = [pids for pids in self.floor_frozen if pids in frozen]
        if len(self.floor_frozen) >= config.oom_floor_max_frozen:
            self._floor_log_once(
                "capped",
                "OOM protection: below the floor with %d process(es) suspended for it (oom_floor_max_frozen), "
                "holding them until it clears",
                len(self.floor_frozen),
            )
            self.note_oom_freeze()
            return ()
        froze = self.freeze_something(self.floor_selector.scan())
        if froze:
            self.floor_frozen.append(froze)
        else:
            self._floor_log_once("nothing", "OOM protection: below the floor, but found nothing to suspend")
            ## No hold - nothing was suspended - but no retry on every tick either.
            self.floor_backoff = max(1, config.oom_hold_ticks)
        return froze

    def freeze_something(self, pids_to_freeze: tuple[int, ...] | list[int] | int | None = None) -> tuple[int, ...]:
        selected = pids_to_freeze or self.process_selector.scan()
        pids_to_freeze = normalize_pids(selected)
        if not pids_to_freeze:
            ## process disappeared. ignore failure
            logging.debug("nothing to freeze found, or the process we were going to suspend has already exited")
            return ()
        if getpid() in pids_to_freeze:
            logging.error("Oups.  Own pid is next on the list of processes to freeze.  This is very bad.  Skipping.")
            return ()
        if self.stop_requested():
            return ()

        targets = signal_targets(pids_to_freeze)
        if not targets:
            logging.debug("no member of process group %s is left to freeze" % (pids_to_freeze,))
            return ()

        # Check if any process in the chain should use cgroup freezing
        # (for tmux/screen sessions where SIGSTOP doesn't work properly)
        cgroup_path = None
        ## A fork bomb is stopped by SIGSTOP and stop_descendants(): a tmux
        ## scope also holds the panes the operator would deal with it from.
        for pid in () if isinstance(selected, ForkBombPids) else targets:
            cgroup_path = should_use_cgroup_freeze(pid)
            if cgroup_path:
                break

        # Prevent self-freezing deadlock: if the target cgroup contains
        # thrash-protect itself, fall back to SIGSTOP for the individual process.
        if cgroup_path and cgroup_path == get_own_cgroup_path():
            logging.warning(
                "target cgroup %s contains thrash-protect's own process, falling back to SIGSTOP" % cgroup_path
            )
            cgroup_path = None

        if cgroup_path and freeze_cgroup(cgroup_path):
            # Cgroup freezing succeeded - freezes all processes atomically
            # Check if already frozen (avoid duplicates) - keyed on cgroup_path
            if not any(item[0] == "cgroup" and item[1] == cgroup_path for item in self.frozen_items):
                self.frozen_items.append(("cgroup", cgroup_path, pids_to_freeze))
            self.frozen_cgroup_paths.add(cgroup_path)
            for pid_to_freeze in pids_to_freeze:
                logging.info("froze pid %s (via cgroup)" % str(pid_to_freeze))
                log_frozen(pid_to_freeze)
                ## The first entry persisted the whole item.  Logging hundreds of
                ## pids may outlast the patience of whoever is stopping us.
                if self.stop_requested():
                    break
            return pids_to_freeze

        # Use SIGSTOP (original behavior)
        paced = _paced_count(targets)
        for i, pid_to_freeze in enumerate(targets):
            try:
                debug_check_state(pid_to_freeze, 0)
                kill(pid_to_freeze, signal.SIGSTOP)
                if i < paced:
                    self.pause(config.max_acceptable_time_delta / 3)
            except ProcessLookupError:
                pass
            ## Without the pause a shell would see its job stop.  cleanup()
            ## resumes the whole item, stopped or not.
            if self.stop_requested():
                break
        if isinstance(selected, ForkBombPids) and not self.stop_requested():
            pids_to_freeze += tuple(stop_descendants(pids_to_freeze))
        # Check if already frozen (avoid duplicates)
        if not any(item[0] == "sigstop" and item[1] == pids_to_freeze for item in self.frozen_items):
            self.frozen_items.append(("sigstop", pids_to_freeze))
        if isinstance(selected, ForkBombPids):
            self._hold(("sigstop", pids_to_freeze))

        for pid_to_freeze in targets if isinstance(pids_to_freeze, ProcessGroupPids) else pids_to_freeze:
            ## Logging after freezing - as logging itself may be resource- and timeconsuming.
            ## Perhaps we should even fork it out.
            logging.info("froze pid %s" % str(pid_to_freeze))
            log_frozen(pid_to_freeze)
            if self.stop_requested():
                break
        return pids_to_freeze

    def _hold(self, item: tuple[str, ...]) -> None:
        """Keep a frozen fork bomb item frozen for config.fork_bomb_hold seconds."""
        self.held_until.setdefault(item, time.monotonic() + config.fork_bomb_hold)

    def _pick_unfreeze_item(self) -> tuple[tuple[str, ...], int] | None:
        """Pick the next item to unfreeze, skipping blacklisted and held items.

        Returns (item, pop_index) or None if nothing to unfreeze.
        Blacklisted and held items are put back at the opposite end of the
        list.  If every item that is not held is blacklisted, the first
        blacklisted one is unfrozen anyway to avoid deadlock.  A held fork
        bomb is never forced out that way; its hold expires on its own.
        """
        if not self.frozen_items:
            return None

        if self.num_unfreezes % config.unfreeze_pop_ratio:
            pop_index = -1
        else:
            pop_index = 0

        first_skipped = None
        tried = 0

        while tried < len(self.frozen_items):
            item = self.frozen_items.pop(pop_index)
            tried += 1
            _, _, pids = unpack_frozen_item(item)
            pids = tuple(normalize_pids(pids))

            if self.held_until.get(item, 0) > time.monotonic():
                if pop_index == -1:
                    self.frozen_items.insert(0, item)
                else:
                    self.frozen_items.append(item)
                continue

            if self.freeze_blacklist.should_skip_unfreeze(pids):
                if first_skipped is None:
                    first_skipped = item
                # Put back at opposite end
                if pop_index == -1:
                    self.frozen_items.insert(0, item)
                else:
                    self.frozen_items.append(item)
                continue

            self.held_until.pop(item, None)
            return item, pop_index

        # All items were skipped — unfreeze the first one we skipped (deadlock guard)
        if first_skipped is not None:
            # It's already been re-inserted; remove and return it
            self.frozen_items.remove(first_skipped)
            self.held_until.pop(first_skipped, None)
            logging.debug("all frozen items not held are blacklisted, force-unfreezing one to avoid deadlock")
            return first_skipped, pop_index

        return None

    def unfreeze_something(self) -> list[int] | ProcessGroupPids | None:
        pick = self._pick_unfreeze_item()
        if pick is None:
            return None

        item, pop_index = pick
        item_type, cgroup_path, stored_pids = unpack_frozen_item(item)
        pids_to_unfreeze = list(normalize_pids(stored_pids))

        if cgroup_path:
            # Unfreeze via cgroup
            logging.info("unfreezing pids %s (via cgroup)", pids_to_unfreeze)
            # A cgroup that has vanished has no processes left to resume
            if not unfreeze_cgroup(cgroup_path) and os.path.isdir(cgroup_path):
                logging.warning("failed to unfreeze cgroup %s, re-inserting" % cgroup_path)
                self.frozen_items.insert(pop_index if pop_index == 0 else len(self.frozen_items), item)
                return None
            self.frozen_cgroup_paths.discard(cgroup_path)
        else:
            # Unfreeze via SIGCONT
            logging.info("unfreezing pids %s", pids_to_unfreeze)
            ## Resumed in reverse: a pause after the topmost member of a
            ## process group, and after each shell above it.
            targets = signal_targets(stored_pids, resume=True)
            paced = _paced_count(targets)
            for i in reversed(range(len(targets))):
                pid_to_unfreeze = targets[i]
                try:
                    logging.debug("going to unfreeze %s" % str(pid_to_unfreeze))
                    debug_check_state(pid_to_unfreeze, 1)
                    kill(pid_to_unfreeze, signal.SIGCONT)
                    if paced and i <= paced:
                        self.pause(config.max_acceptable_time_delta)
                except ProcessLookupError:
                    ## ignore failure
                    pass

        for pid_to_unfreeze in pids_to_unfreeze:
            log_unfrozen(pid_to_unfreeze)
            if self.stop_requested():
                break

        self.num_unfreezes += 1
        if isinstance(stored_pids, ProcessGroupPids):
            ## LastFrozenProcessSelector refreezes it, paced the same way
            return stored_pids
        return pids_to_unfreeze

    def cleanup(self) -> None:
        """Resume everything, before exiting.

        What can't be resumed stays in the state files, for the next start.
        """
        if self.frozen_items:
            logging.info("exiting - resuming pids %s", self.get_all_frozen_pids())
        self.oom_hold_counter = 0
        self.freeze_blacklist.clear()
        self.held_until.clear()
        left: list[tuple[str, ...]] = []
        for item in self.frozen_items:
            item_type, cgroup_path, pids = unpack_frozen_item(item)
            if item_type == "cgroup":
                # A cgroup that has vanished has no processes left to resume
                if not unfreeze_cgroup(cgroup_path) and os.path.isdir(cgroup_path):
                    left.append(item)
            else:  # sigstop
                failed = []
                for pid_to_unfreeze in reversed(signal_targets(normalize_pids(pids), resume=True)):
                    try:
                        kill(pid_to_unfreeze, signal.SIGCONT)
                    except ProcessLookupError:
                        pass
                    except OSError as e:
                        logging.warning("failed to resume pid %s: %s", pid_to_unfreeze, e)
                        failed.insert(0, pid_to_unfreeze)
                if failed:
                    left.append(("sigstop", tuple(failed)))
        self.frozen_items[:] = left
        self.frozen_cgroup_paths.clear()
        self.frozen_cgroup_paths.update(item[1] for item in left if item[0] == "cgroup")
        _update_frozen_pid_file(self.get_all_frozen_pids())

    def run(self, args: argparse.Namespace | None = None) -> None:
        """Main thrash-protect loop, until a stop is requested."""
        current = SystemState()

        ## A best-effort attempt on running mlockall()
        try:
            import ctypes

            try:
                assert not ctypes.cdll.LoadLibrary("libc.so.6").mlockall(ctypes.c_int(7))
            except Exception:
                assert not ctypes.cdll.LoadLibrary("libc.so.6").mlockall(ctypes.c_int(3))
        except Exception:
            logging.warning(
                "failed to do mlockall() - this makes the program vulnerable of being swapped out in an extreme thrashing event (maybe you're not running the script as root?)",
                exc_info=False,
            )

        while not self.stop_requested():
            prev = current
            current = SystemState()
            busy = current.check_thrashing(prev)

            ## Check OOM prediction (proactive memory exhaustion protection)
            oom_predicted = False
            floor_hit = False
            if self.memory_predictor and not busy:
                oom_predicted = self.memory_predictor.should_freeze(
                    allow_floor=not self.oom_hold_counter and not self.floor_backoff
                )
                floor_hit = oom_predicted and self.memory_predictor.last_trigger == "floor"
                if not self.memory_predictor.floor_active:
                    self.floor_logged.clear()

            ## If we're thrashing or OOM is predicted, then freeze something.
            if busy or oom_predicted:
                froze = self.floor_freeze() if floor_hit else self.freeze_something()
                ## Hold it down for a few ticks - the swap-based cooldown
                ## counter says nothing about memory exhaustion and would
                ## release it on the very next tick.  Only if we actually
                ## suspended something: arming on a prediction that found
                ## nothing to freeze would block unrelated releases for
                ## nothing, and marking a freeze that did not happen would
                ## keep the predictor settling for ever.
                if oom_predicted and froze:
                    self.note_oom_freeze()
                    # Old observations reflect pre-freeze memory trends and
                    # would immediately re-trigger.  Mark the freeze so they
                    # count only as far as the decline since confirms them.
                    self.memory_predictor.reset()
            elif self.may_unfreeze(current.cooldown_counter):
                ## If no swapping has been observed for a while and no OOM
                ## freeze is still being held, then unfreeze something.
                current.unfrozen_pid = self.unfreeze_something()

            ## Age the hold only on a tick where releasing was actually on the
            ## table.  `oom_predicted` is only computed when `busy` is false, so
            ## aging on every non-predicting tick would let thrashing ticks -
            ## on which nothing could be released anyway - eat the whole hold.
            if not busy and not oom_predicted:
                self.tick_oom_hold()
            if not busy and self.floor_backoff:
                self.floor_backoff -= 1

            ## Blacklist bookkeeping, once per iteration.  It used to live in
            ## _pick_unfreeze_item(), which the unfreeze gate above can now keep
            ## us out of for a whole storm - and then no entry would ever expire.
            self.freeze_blacklist.expire()
            self.maybe_reprobe_swap_storage(time.monotonic(), busy)

            self.process_selector.update(prev, current)

            if current.check_delay() and not busy:
                sleep_interval = current.get_sleep_interval()
                logging.debug("going to sleep %s" % sleep_interval)
                self.pause(sleep_interval)
                current.check_delay(sleep_interval)


def unfreeze_from_tmpfile() -> None:
    """
    Cleanup - unfreezing pids from last run, if applicable

    this may arguably be harmful, if box has been rebooted, or long
    time has passed, and the pidfile actually contains processes that
    should be frozen.  At the other hand, if thrash-protect dies for
    any reason, and is instantly restarted by systemd, it's probably a
    good thing to start fresh from scratch.  (or maybe the system will
    go insta-thrashed, that would be quite bad indeed).
    """
    try:
        with open(config.state_file) as pidfile:
            logging.info("cleaning up - unfreezing pids from last run")
            pids_to_open = pidfile.read()
            for pid in pids_to_open.split():
                try:
                    kill(int(pid), signal.SIGCONT)
                except (ProcessLookupError, ValueError):
                    pass
                except OSError as e:
                    logging.warning("failed to resume pid %s: %s", pid, e)
    except FileNotFoundError:
        pass
    # Also unfreeze any cgroups from a previous run
    try:
        with open(cgroup_state_file()) as cgfile:
            logging.info("cleaning up - unfreezing cgroups from last run")
            for line in cgfile:
                path = line.strip()
                if path:
                    unfreeze_cgroup(path)
    except FileNotFoundError:
        pass


## Module-level singleton instance
_tp = ThrashProtectState()

# Backward-compatible module-level aliases for globals.
# These are references to the mutable containers in _tp, so mutations
# (append, pop, add, discard) work through the alias. However,
# reassignment (e.g. `frozen_items = []`) replaces the module attribute
# only - use _tp.reset() or _tp.frozen_items = [] for that.
frozen_items = _tp.frozen_items
frozen_cgroup_paths = _tp.frozen_cgroup_paths
num_unfreezes = _tp.num_unfreezes
global_process_selector = _tp.process_selector
memory_predictor = _tp.memory_predictor


# Backward-compatible module-level functions that delegate to singleton
def get_all_frozen_pids() -> list[tuple[int, ...]]:
    return _tp.get_all_frozen_pids()


def freeze_something(pids_to_freeze: tuple[int, ...] | list[int] | int | None = None) -> tuple[int, ...]:
    return _tp.freeze_something(pids_to_freeze)


def unfreeze_something() -> list[int] | None:
    return _tp.unfreeze_something()


def cleanup() -> None:
    return _tp.cleanup()


def thrash_protect(args: argparse.Namespace | None = None) -> None:
    return _tp.run(args)


def setup_logging(debug: bool) -> None:
    """INFO is what the daemon did (froze, unfroze, predicted exhaustion) and is
    always logged; --diagnostic adds per-interval arithmetic on top, at INFO."""
    logging.root.setLevel(logging.DEBUG if debug else logging.INFO)


def main() -> None:
    """Main entry point for thrash-protect."""
    p = create_argument_parser()
    args = p.parse_args()

    # Before init_config(), so that its own INFO messages are not lost
    setup_logging(debug=False)

    # Initialize configuration from all sources (CLI > file > env > defaults)
    init_config(args)
    setup_logging(debug=config.debug_logging)
    check_paths()

    _tp.block_stop_signals()
    unfreeze_from_tmpfile()

    try:
        thrash_protect(args)
    finally:
        cleanup()
    ## systemd takes 0 for a clean stop; for the others, what a shell reports
    if _tp.stop_signal not in (None, signal.SIGTERM):
        sys.exit(128 + _tp.stop_signal)


if __name__ == "__main__":
    main()

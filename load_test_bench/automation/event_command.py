"""External command run on safety events, e.g. to switch off a smart plug with the charger.

The DL24P cannot interrupt an external charger; a user command can (Home Assistant,
Tasmota, a relay script ...). The command gets the event and its values in
environment variables:

    ATORCH_EVENT       temp_cutoff, temp_limit, voltage_reached or test
    ATORCH_TEMP_C      external probe temperature (°C), if known
    ATORCH_LIMIT_C     temperature limit (°C) for the temperature events
    ATORCH_VOLTAGE_V   voltage (V), if known
    ATORCH_LIMIT_V     voltage limit (V) for voltage_reached

The command runs without a shell (split like a shell command line); it must finish
within COMMAND_TIMEOUT_S. Only works while the app runs.
"""

import math
import os
import shlex
import signal
import subprocess
import tempfile
import threading
from typing import Callable, Optional

COMMAND_TIMEOUT_S = 60
# Output kept for the log/message
MAX_OUTPUT_CHARS = 2000

TEMP_CUTOFF = "temp_cutoff"  # The temperature cutoff switched the load off during a test
TEMP_LIMIT = "temp_limit"  # Monitor: the probe reached the temperature limit
VOLTAGE_REACHED = "voltage_reached"  # Monitor: the voltage reached the limit
TEST = "test"  # Settings: test the command

ENV_NAMES = {
    "temp_c": "ATORCH_TEMP_C",
    "limit_c": "ATORCH_LIMIT_C",
    "voltage_v": "ATORCH_VOLTAGE_V",
    "limit_v": "ATORCH_LIMIT_V",
}


def split_command(command: str):
    """What Popen runs: a list of arguments (POSIX), the command line itself on Windows.

    Windows parses its command line itself (quoted paths with spaces stay intact);
    ValueError if empty or badly quoted.
    """
    command = (command or "").strip()
    if os.name == "nt":
        if not command:
            raise ValueError("No command set")
        return command
    args = shlex.split(command)
    if not args:
        raise ValueError("No command set")
    return args


def command_env(event: str, values: Optional[dict] = None) -> dict:
    env = dict(os.environ)
    env["ATORCH_EVENT"] = event
    for key, value in (values or {}).items():
        name = ENV_NAMES.get(key)
        if name and isinstance(value, (int, float)) and math.isfinite(value):
            env[name] = f"{value:.3f}".rstrip("0").rstrip(".")
    return env


def _start(command: str, event: str, values: Optional[dict]):
    """Start the command in its own process group, its output going to a temporary file.

    A file instead of a pipe: a process the command leaves running in the background
    (e.g. "curl ... &") would keep a pipe open and block reading the output.
    """
    out = tempfile.TemporaryFile()
    kwargs = {}
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    try:
        proc = subprocess.Popen(split_command(command), env=command_env(event, values),
                                stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, **kwargs)
    except Exception:
        out.close()
        raise
    return proc, out


def _kill_group(proc) -> None:
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except Exception:
        pass
    try:
        proc.kill()
    except Exception:
        pass


def _wait(proc, out, timeout: float) -> tuple:
    """(exit code, output); exit code None = timed out, the command and its group were killed."""
    try:
        try:
            code = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_group(proc)
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
            code = None
        out.seek(0)
        text = out.read().decode("utf-8", errors="replace").strip()
        return code, text[-MAX_OUTPUT_CHARS:]
    finally:
        out.close()


def run_command(command: str, event: str, values: Optional[dict] = None,
                timeout: float = COMMAND_TIMEOUT_S) -> tuple:
    """Run and wait: (exit code, output). Exit code None = timed out (the command was killed).

    Raises ValueError for an empty/badly quoted command and OSError if it cannot be started.
    """
    proc, out = _start(command, event, values)
    return _wait(proc, out, timeout)


def run_command_async(command: str, event: str, values: Optional[dict] = None,
                      on_done: Optional[Callable[[Optional[int], str], None]] = None,
                      timeout: float = COMMAND_TIMEOUT_S) -> None:
    """Start the command and return at once; on_done(exit code, output) runs in a worker thread.

    A command that cannot be started raises here (ValueError/OSError), not in the thread.
    """
    proc, out = _start(command, event, values)

    def wait():
        code, text = _wait(proc, out, timeout)
        if on_done is not None:
            on_done(code, text)

    threading.Thread(target=wait, daemon=True, name=f"event-command-{event}").start()

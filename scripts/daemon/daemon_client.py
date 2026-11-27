"""Standard-library client for creative-host-daemon protocol v1."""

import ctypes
from contextlib import contextmanager
from datetime import datetime
from http.client import HTTPConnection, HTTPException
import json
import math
import os
from pathlib import Path
import re
import subprocess
import threading
import time
from urllib.parse import quote


PROTOCOL_VERSION = 1
DEFAULT_STATE_DIR = Path(__file__).resolve().parents[2] / "runtime" / "daemon"
DEFAULT_NODE_EXE = os.environ.get("NODE_BIN", "node")
DAEMON_SCRIPT = Path(__file__).with_name("creative-host-daemon.mjs").resolve()
STOPPED_STATES = ("Unknown", "Landed", "ReopenVerified", "Failed", "Cancelled", "Conflict")


class DaemonHttpError(RuntimeError):
    def __init__(self, status, body):
        self.status = status
        self.body = body
        self.code = body.get("code")
        super().__init__(body.get("message") or self.code or f"Daemon HTTP {status}")


class JobWaitTimeout(TimeoutError):
    code = "JOB_WAIT_TIMEOUT"

    def __init__(self, job):
        self.job = job
        super().__init__("The job did not reach a requested state before the wait expired")


class VramLeaseUnavailable(RuntimeError):
    """Raised before entering the work block, with the daemon's decision intact."""

    def __init__(self, status):
        self.status = status
        self.decision = status["decision"]
        self.code = ("VRAM_QUEUE_TIMEOUT" if self.decision == "queued_for_vram"
                     else self.decision.upper())
        super().__init__(f"VRAM work cannot start: {self.code}")


class VramLease:
    def __init__(self, status):
        self.status = status
        self.lease_id = status["leaseId"]
        self.lost = threading.Event()
        self.error = None

    def check_active(self):
        """Check between work units, or supply lost to an interruptible worker."""
        if self.lost.is_set():
            raise RuntimeError("The daemon VRAM lease could not be renewed") from self.error


def _state_dir(state_dir):
    return Path(state_dir if state_dir is not None else
                os.environ.get("CREATIVE_HOST_DAEMON_STATE_DIR", DEFAULT_STATE_DIR))


def _valid_connection(state):
    return (isinstance(state, dict)
            and type(state.get("port")) is int and 0 < state["port"] <= 65535
            and isinstance(state.get("token"), str)
            and re.fullmatch(r"[0-9a-f]{64}", state["token"]) is not None)


def read_daemon_state(state_dir=None):
    """Read the atomically published local rendezvous record, if valid."""
    try:
        state = json.loads((_state_dir(state_dir) / "daemon.json").read_text(encoding="utf-8"))
    except (FileNotFoundError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if (not _valid_connection(state) or type(state.get("protocolVersion")) is not int
            or state["protocolVersion"] != PROTOCOL_VERSION
            or type(state.get("pid")) is not int or not 0 < state["pid"] <= 2**53 - 1
            or not isinstance(state.get("startedAt"), str)
            or not isinstance(state.get("dbPath"), str)):
        return None
    try:
        datetime.fromisoformat(state["startedAt"])
    except ValueError:
        return None
    return state


def _pid_alive(pid):
    if os.name == "nt":
        # On Windows os.kill(pid, 0) can terminate the process.
        if pid > 0xFFFFFFFF:
            return False
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        kernel.WaitForSingleObject.restype = wintypes.DWORD
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel.CloseHandle.restype = wintypes.BOOL
        process = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not process:
            return ctypes.get_last_error() == 5  # Access denied still warrants a health check.
        try:
            return kernel.WaitForSingleObject(process, 0) == 258  # WAIT_TIMEOUT
        finally:
            kernel.CloseHandle(process)
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except (ProcessLookupError, OverflowError):
        return False


def _seconds(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise ValueError("A positive finite timeout or polling interval is required")
    return value


def _job_path(job_id):
    return "/jobs/" + quote(job_id, safe="")


def _lease_path(lease_id):
    return "/vram/leases/" + quote(lease_id, safe="")


class DaemonClient:
    """The request payloads and returned dictionaries use the Node wire keys."""

    def __init__(self, state, *, timeout_s=10.0):
        if not _valid_connection(state):
            raise ValueError("A valid loopback daemon connection is required")
        self._port = state["port"]
        self._token = state["token"]
        self.timeout_s = _seconds(timeout_s)
        self._started_process = None

    def _request(self, method, path, body=None, *, timeout_s=None, expected_status=None):
        timeout = self.timeout_s if timeout_s is None else _seconds(timeout_s)
        headers = {"Authorization": "Bearer " + self._token, "Connection": "close"}
        payload = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            payload = json.dumps(body, ensure_ascii=False, allow_nan=False).encode("utf-8")
        connection = HTTPConnection("127.0.0.1", self._port, timeout=timeout)
        try:
            connection.request(method, path, body=payload, headers=headers)
            with connection.getresponse() as response:
                status = response.status
                parsed = json.loads(response.read())
        finally:
            connection.close()
        if not isinstance(parsed, dict):
            raise ValueError("Daemon response must be a JSON object")
        if not 200 <= status < 300 or (expected_status is not None and status != expected_status):
            raise DaemonHttpError(status, parsed)
        return parsed

    def health(self, *, timeout_s=None):
        return self._request("GET", "/health", timeout_s=timeout_s, expected_status=200)

    def submit_or_reclaim_job(self, job, *, wait_for_dispatch=None, timeout_s=None):
        suffix = "" if wait_for_dispatch is None else ("?wait=dispatch" if wait_for_dispatch else "?wait=none")
        return self._request("POST", "/jobs" + suffix, job, timeout_s=timeout_s)

    def get_job(self, job_id, *, timeout_s=None):
        return self._request("GET", _job_path(job_id), timeout_s=timeout_s)["job"]

    def get_job_by_key(self, key, *, timeout_s=None):
        return self._request("GET", "/jobs/by-key/" + quote(key, safe=""), timeout_s=timeout_s)["job"]

    def wait_for_job(self, job_id, *, states=STOPPED_STATES, timeout_s=30.0, poll_interval_s=0.03):
        deadline = time.monotonic() + _seconds(timeout_s)
        interval = _seconds(poll_interval_s)
        states = frozenset(states)
        job = None
        while (remaining := deadline - time.monotonic()) > 0:
            job = self.get_job(job_id, timeout_s=min(self.timeout_s, remaining))
            if job["state"] in states:
                return job
            time.sleep(max(0, min(interval, deadline - time.monotonic())))
        raise JobWaitTimeout(job)

    def transition_job(self, job_id, transition, *, timeout_s=None):
        return self._request("POST", _job_path(job_id) + "/transition", transition,
                             timeout_s=timeout_s)["job"]

    def cancel_job(self, job_id, *, timeout_s=None):
        return self._request("POST", _job_path(job_id) + "/cancel", {}, timeout_s=timeout_s)["job"]

    def request_vram_lease(self, budget, *, timeout_s=None):
        return self._request("POST", "/vram/leases", budget, timeout_s=timeout_s)

    def heartbeat_vram_lease(self, lease_id, *, timeout_s=None):
        return self._request("POST", _lease_path(lease_id) + "/heartbeat", {}, timeout_s=timeout_s)

    def release_vram_lease(self, lease_id, *, timeout_s=None):
        return self._request("DELETE", _lease_path(lease_id), timeout_s=timeout_s)

    @contextmanager
    def vram_lease(self, *, estimated_vram_mib, owner_id=None, safety_margin_mib=None, ttl_ms=None,
                   on_insufficient="queue", wait_timeout_s=60.0, poll_interval_s=0.15):
        """Queue once, renew at one-third TTL, and release the lease or queue ticket."""
        wait = _seconds(wait_timeout_s)
        deadline = time.monotonic() + wait
        interval = _seconds(poll_interval_s)
        budget = {"estimatedVramMiB": estimated_vram_mib, "onInsufficient": on_insufficient}
        for key, value in (("ownerId", owner_id), ("safetyMarginMiB", safety_margin_mib), ("ttlMs", ttl_ms)):
            if value is not None:
                budget[key] = value

        status = self.request_vram_lease(budget, timeout_s=min(wait, self.timeout_s))
        lease_id = status["leaseId"]
        primary_error = None
        try:
            while status["decision"] == "queued_for_vram":
                time.sleep(max(0, min(interval, deadline - time.monotonic())))
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                status = self.request_vram_lease({"leaseId": lease_id},
                                                 timeout_s=min(self.timeout_s, remaining))
            if status["decision"] != "granted":
                raise VramLeaseUnavailable(status)
            lease = VramLease(status)
            stopped = threading.Event()
            period = status["lease"]["ttlMs"] / 3000

            def renew():
                while not stopped.wait(period):
                    try:
                        lease.status = self.heartbeat_vram_lease(
                            lease_id, timeout_s=min(self.timeout_s, period))
                    except Exception as error:
                        lease.error = error
                        lease.lost.set()
                        return

            heartbeat = threading.Thread(target=renew, name="creative-vram-heartbeat", daemon=True)
            heartbeat.start()
            try:
                yield lease
            finally:
                stopped.set()
                heartbeat.join()
            lease.check_active()
        except BaseException as error:
            primary_error = error
            raise
        finally:
            try:
                self.release_vram_lease(lease_id)
            except DaemonHttpError as error:
                if error.status != 404:
                    if primary_error is None:
                        raise
                    primary_error.add_note(f"VRAM lease release failed: {error}")
            except Exception as error:
                if primary_error is None:
                    raise
                primary_error.add_note(f"VRAM lease release failed: {error}")

    def shutdown(self, *, timeout_s=None):
        result = self._request("POST", "/shutdown", {}, timeout_s=timeout_s)
        if self._started_process is not None:
            self._started_process.wait(timeout=self.timeout_s if timeout_s is None else timeout_s)
        return result


def _connected(state_dir, timeout_s):
    state = read_daemon_state(state_dir)
    if state is None or not _pid_alive(state["pid"]):
        return None, None
    client = DaemonClient(state)
    try:
        health = client.health(timeout_s=timeout_s)
    except (OSError, HTTPException, ValueError, DaemonHttpError):
        return None, None
    if all(health.get(key) == state[key] for key in ("pid", "startedAt", "protocolVersion")):
        return client, state["pid"]
    return None, None


def ensure_daemon_running(state_dir=None, node_exe=DEFAULT_NODE_EXE, timeout_s=12.0):
    """Reuse an identified healthy daemon or start the local singleton detached."""
    deadline = time.monotonic() + _seconds(timeout_s)
    directory = _state_dir(state_dir).resolve()
    client, _ = _connected(directory, min(timeout_s, 2.5))
    if client is not None:
        return client
    if time.monotonic() >= deadline:
        raise TimeoutError("Creative host daemon health check timed out")

    if os.name == "nt":
        startup = subprocess.STARTUPINFO()
        startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        flags = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS,
                 "startupinfo": startup}
    else:
        flags = {"start_new_session": True}
    process = subprocess.Popen(
        [os.fspath(node_exe), os.fspath(DAEMON_SCRIPT), "--state-dir", os.fspath(directory)],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **flags)
    while (remaining := deadline - time.monotonic()) > 0:
        client, pid = _connected(directory, min(2.5, remaining))
        if client is not None:
            if pid == process.pid:
                client._started_process = process
            else:
                process.poll()
            return client
        process.poll()
        time.sleep(max(0, min(0.075, deadline - time.monotonic())))
    raise TimeoutError(f"Creative host daemon did not publish a healthy endpoint (launcher exit: {process.poll()})")

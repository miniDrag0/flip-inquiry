"""Agent account inquiry Flip untuk dindapay.

Jalankan satu agent di setiap komputer yang memegang HP atau emulator Flip. Agent
mengecek `adb devices` tiap 10 detik dan menjalankan satu worker per serial. Setiap
worker menarik pekerjaan dari dindapay lewat HTTPS keluar:

  heartbeat tiap 20 detik, claim, lookup.py --serial <serial>, kirim result

Selama lookup berjalan, sewa (lease) diperpanjang tiap 30 detik. dindapay tidak
pernah membuka koneksi ke komputer ini, dan ADB tidak perlu dibuka ke jaringan.

Dashboard monitoring ada di http://127.0.0.1:8790 (ubah dengan --ui-port, 0 untuk
mematikan). Dari sana HP bisa dijeda, dilanjutkan, atau dicek ulang.

Isi config.json dengan url dindapay, lalu:

  py agent.py

Log dan dashboard tidak pernah berisi nama pemilik, dan nomor rekening disamarkan.
"""

from __future__ import annotations

import argparse
import http.client
import json
import socket
import logging
import os
import random
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, deque
from dataclasses import dataclass
from pathlib import Path

import dashboard
import lookup

LOOKUP = Path(__file__).with_name("lookup.py")
DEVICE_SCAN_INTERVAL = 10
HEARTBEAT_INTERVAL = 20
RENEW_INTERVAL = 30
HTTP_TIMEOUT = 10
CHECK_TIMEOUT = 60
IDLE_POLL = (2.0, 3.5)
NOT_READY_BACKOFF = 30
LONG_BACKOFF = 300
FAILURES_BEFORE_LONG_BACKOFF = 3
RESULT_ATTEMPTS = 3
OUTCOMES = ("done", "account_error", "device_error")
NETWORK_ERRORS = (OSError, http.client.HTTPException)

logger = logging.getLogger("flip-agent")


@dataclass(frozen=True)
class Settings:
    url: str
    machine_id: str
    serials: frozenset[str]
    lookup_timeout: float
    cooldown: float
    ui_port: int
    debug: bool


@dataclass(frozen=True)
class Outcome:
    status: str
    owner_name: str | None = None
    error_code: str | None = None


def mask(account: str) -> str:
    if len(account) <= 4:
        return "*" * len(account)
    return f"{'*' * (len(account) - 4)}{account[-4:]}"


def parse_json(raw: bytes) -> dict:
    try:
        data = json.loads(raw or b"{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


class RecentLog(logging.Handler):
    def __init__(self, size: int = 300) -> None:
        super().__init__(level=logging.INFO)
        self.records: deque[dict] = deque(maxlen=size)

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append({"at": record.created, "level": record.levelname, "message": record.getMessage()})

    def latest(self, limit: int) -> list[dict]:
        return list(self.records)[-limit:][::-1]


class Dindapay:
    def __init__(self, url: str, machine_id: str) -> None:
        self.url = url.rstrip("/")
        self.machine_id = machine_id
        self.last_ok_at: float | None = None
        self.problem: str | None = None
        self.problem_at: float | None = None

    def post(self, path: str, payload: dict) -> tuple[int, dict]:
        request = urllib.request.Request(
            f"{self.url}{path}",
            data=json.dumps({"machine_id": self.machine_id, **payload}).encode("utf-8"),
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": "flip-inquiry-agent",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as response:
                status, body = response.status, parse_json(response.read())
        except urllib.error.HTTPError as error:
            status, body = error.code, parse_json(error.read())
        except NETWORK_ERRORS as error:
            self.note(str(error) or type(error).__name__)
            raise
        if status >= 500:
            self.note(f"dindapay error (HTTP {status})")
        else:
            self.note(None)
        return status, body

    def note(self, problem: str | None) -> None:
        if problem is None:
            self.last_ok_at = time.time()
            self.problem = None
        else:
            self.problem = problem
            self.problem_at = time.time()

    def health(self) -> dict:
        return {
            "ok": self.problem is None and self.last_ok_at is not None,
            "last_ok_at": self.last_ok_at,
            "problem": self.problem,
            "problem_at": self.problem_at,
        }

    def heartbeat(self, serial: str, ready: bool, last_error: str | None) -> tuple[int, dict]:
        return self.post(
            "/api/v1/inquiry_devices/heartbeat",
            {"device_serial": serial, "ready": ready, "last_error": last_error},
        )

    def claim(self, serial: str) -> tuple[int, dict]:
        return self.post("/api/v1/account_inquiries/claim", {"device_serial": serial})

    def renew(self, serial: str, inquiry_id: int, lease_token: str) -> tuple[int, dict]:
        return self.post(
            f"/api/v1/account_inquiries/{int(inquiry_id)}/renew",
            {"device_serial": serial, "lease_token": lease_token},
        )

    def result(self, serial: str, inquiry_id: int, lease_token: str, outcome: Outcome) -> tuple[int, dict]:
        payload = {"device_serial": serial, "lease_token": lease_token, "outcome": outcome.status}
        if outcome.owner_name:
            payload["owner_name"] = outcome.owner_name
        if outcome.error_code:
            payload["error_code"] = outcome.error_code
        return self.post(f"/api/v1/account_inquiries/{int(inquiry_id)}/result", payload)


class Worker(threading.Thread):
    def __init__(self, serial: str, api: Dindapay, settings: Settings, stats: dict, paused: bool = False) -> None:
        super().__init__(name=f"worker-{serial}", daemon=True)
        self.serial = serial
        self.api = api
        self.settings = settings
        self.stats = stats
        self.stopping = threading.Event()
        self.paused = threading.Event()
        if paused:
            self.paused.set()
        self.nudge = threading.Event()
        self.force_check = False
        self.ready = False
        self.last_error: str | None = "starting"
        self.failures = 0
        self.heartbeat_failing = False
        self.phase = "starting"
        self.phase_since = time.time()
        self.retry_at: float | None = None
        self.inquiry: dict | None = None
        self.paused_by_console = False

    def stop(self) -> None:
        self.stopping.set()
        self.nudge.set()

    def pause(self) -> None:
        self.paused.set()
        self.nudge.set()

    def resume(self) -> None:
        self.paused.clear()
        self.nudge.set()

    def recheck(self) -> None:
        self.force_check = True
        self.nudge.set()

    def sleep(self, seconds: float) -> None:
        """Tidur, tapi bangun lebih cepat kalau dijeda, dilanjutkan, dicek ulang, atau dihentikan."""
        self.nudge.wait(seconds)
        self.nudge.clear()

    def set_phase(self, phase: str, retry_at: float | None = None) -> None:
        if phase != self.phase:
            self.phase = phase
            self.phase_since = time.time()
        self.retry_at = retry_at

    def status(self) -> str:
        if self.phase == "idle":
            return "ready" if self.ready else "not_ready"
        if self.phase == "backoff":
            return "not_ready"
        return self.phase

    def snapshot(self) -> dict:
        return {
            "status": self.status(),
            "phase_since": self.phase_since,
            "retry_at": self.retry_at,
            "last_error": self.last_error,
            "inquiry": self.inquiry,
            "failures": self.failures,
            "heartbeat_ok": not self.heartbeat_failing,
        }

    def run(self) -> None:
        logger.info("[%s] worker mulai", self.serial)
        self.send_heartbeat()
        threading.Thread(target=self.heartbeat_loop, name=f"heartbeat-{self.serial}", daemon=True).start()
        try:
            self.prepare_device()
            while not self.stopping.is_set():
                if self.paused.is_set():
                    self.set_phase("paused")
                    self.set_state(False, "paused")
                    self.sleep(HEARTBEAT_INTERVAL)
                elif self.ready and not self.force_check:
                    self.work_once()
                else:
                    self.preflight()
        except Exception:
            logger.exception("[%s] worker berhenti karena error", self.serial)
        finally:
            self.stopping.set()
            self.set_phase("stopping")
            self.ready, self.last_error = False, "agent_stopped"
            self.send_heartbeat()
            logger.info("[%s] worker berhenti", self.serial)

    def heartbeat_loop(self) -> None:
        while not self.stopping.wait(HEARTBEAT_INTERVAL):
            self.send_heartbeat()

    def send_heartbeat(self) -> None:
        status = 0
        body: dict = {}
        try:
            status, body = self.api.heartbeat(self.serial, self.ready, self.last_error)
            problem = None if status == 200 else f"HTTP {status}"
        except NETWORK_ERRORS as error:
            problem = str(error)
        if problem and not self.heartbeat_failing:
            logger.warning("[%s] heartbeat gagal: %s", self.serial, problem)
        elif not problem and self.heartbeat_failing:
            logger.info("[%s] heartbeat pulih", self.serial)
        self.heartbeat_failing = problem is not None
        if status == 200:
            self.apply_console(body.get("enabled"))

    def apply_console(self, enabled) -> None:
        """On/Off di console ONX. Jeda dari dashboard lokal tidak ikut dinyalakan lagi."""
        if enabled is False and not self.paused.is_set():
            self.paused_by_console = True
            self.pause()
            logger.info("[%s] dimatikan dari console", self.serial)
        elif enabled is True and self.paused_by_console:
            self.paused_by_console = False
            self.resume()
            logger.info("[%s] dinyalakan dari console", self.serial)

    def set_state(self, ready: bool, last_error: str | None) -> None:
        if (ready, last_error) == (self.ready, self.last_error):
            return
        self.ready, self.last_error = ready, last_error
        self.send_heartbeat()

    def adb(self, *args: str) -> None:
        try:
            lookup.adb("-s", self.serial, *args, check=False)
        except lookup.AccountLookupError as error:
            logger.warning("[%s] adb %s gagal: %s", self.serial, args[0], error)

    def prepare_device(self) -> None:
        # lookup.py tidak menyentuh pengaturan ini lagi kalau nilainya sudah 7.
        self.adb("shell", "settings", "put", "global", "stay_on_while_plugged_in", "7")

    def record_failure(self, error_code: str | None) -> None:
        self.failures += 1
        self.set_state(False, error_code or "lookup_failed")
        logger.warning("[%s] belum siap: %s", self.serial, self.last_error)
        if self.failures == FAILURES_BEFORE_LONG_BACKOFF:
            logger.error("[%s] gagal %s kali berturut-turut, perlu dicek manual", self.serial, self.failures)

    def preflight(self) -> None:
        self.force_check = False
        self.set_phase("checking")
        outcome = self.run_lookup(["--check"], CHECK_TIMEOUT)
        if outcome.status == "ready":
            self.failures = 0
            self.set_state(True, None)
            self.set_phase("idle")
            logger.info("[%s] siap menerima inquiry", self.serial)
            return
        self.record_failure(outcome.error_code)
        wait = LONG_BACKOFF if self.failures >= FAILURES_BEFORE_LONG_BACKOFF else NOT_READY_BACKOFF
        self.set_phase("backoff", retry_at=time.time() + wait)
        self.sleep(wait)

    def work_once(self) -> None:
        self.set_phase("idle")
        try:
            status, body = self.api.claim(self.serial)
        except NETWORK_ERRORS as error:
            logger.warning("[%s] claim gagal: %s", self.serial, error)
            self.sleep(10)
            return
        if status == 409:
            # dindapay belum melihat HP ini siap, atau sewa sebelumnya belum habis.
            self.send_heartbeat()
            self.sleep(5)
            return
        if status != 200:
            logger.warning("[%s] claim ditolak (HTTP %s)", self.serial, status)
            self.sleep(60 if status == 401 else 10)
            return
        if not body.get("inquiry_id"):
            retry_after = body.get("retry_after")
            self.sleep(retry_after if isinstance(retry_after, (int, float)) else random.uniform(*IDLE_POLL))
            return
        self.process(body)
        self.sleep(self.settings.cooldown)

    def process(self, job: dict) -> None:
        inquiry_id = job["inquiry_id"]
        lease_token = str(job.get("lease_token") or "")
        bank = str(job.get("flip_bank_code") or "")
        account = str(job.get("account_number") or "")
        logger.info("[%s] inquiry %s: %s %s", self.serial, inquiry_id, bank or "-", mask(account))
        self.inquiry = {"id": inquiry_id, "bank": bank or "-", "account": mask(account), "started_at": time.time()}
        self.set_phase("busy")
        try:
            outcome = self.execute(inquiry_id, lease_token, bank, account)
        finally:
            self.inquiry = None
            self.set_phase("idle")

        self.stats[outcome.status] += 1
        self.stats["last_result_at"] = time.time()
        if outcome.status == "device_error":
            self.adb("shell", "am", "force-stop", lookup.PACKAGE)
            self.record_failure(outcome.error_code)
        else:
            self.failures = 0

    def execute(self, inquiry_id: int, lease_token: str, bank: str, account: str) -> Outcome:
        if not bank or not account.isdigit():
            outcome = Outcome("account_error", error_code="unsupported_bank" if not bank else "invalid_account")
            self.report(inquiry_id, lease_token, outcome)
            return outcome

        finished = threading.Event()
        lease_lost = threading.Event()
        renewer = threading.Thread(
            target=self.renew_loop,
            args=(inquiry_id, lease_token, finished, lease_lost),
            name=f"renew-{self.serial}",
            daemon=True,
        )
        renewer.start()
        try:
            outcome = self.run_lookup(["--bank", bank, "--account", account], self.settings.lookup_timeout)
        finally:
            finished.set()
            renewer.join(timeout=HTTP_TIMEOUT + 1)

        if lease_lost.is_set():
            logger.warning("[%s] inquiry %s: sewa sudah diambil alih, hasil dibuang", self.serial, inquiry_id)
        else:
            self.report(inquiry_id, lease_token, outcome)
        return outcome

    def renew_loop(self, inquiry_id: int, lease_token: str, finished: threading.Event, lease_lost: threading.Event) -> None:
        while not finished.wait(RENEW_INTERVAL):
            try:
                status, _ = self.api.renew(self.serial, inquiry_id, lease_token)
            except NETWORK_ERRORS as error:
                logger.warning("[%s] perpanjang sewa gagal: %s", self.serial, error)
                continue
            if status == 409:
                lease_lost.set()
                return
            if status != 200:
                logger.warning("[%s] perpanjang sewa ditolak (HTTP %s)", self.serial, status)

    def report(self, inquiry_id: int, lease_token: str, outcome: Outcome) -> None:
        for attempt in range(1, RESULT_ATTEMPTS + 1):
            try:
                status, body = self.api.result(self.serial, inquiry_id, lease_token, outcome)
            except NETWORK_ERRORS as error:
                logger.warning("[%s] kirim hasil inquiry %s gagal (%s/%s): %s", self.serial, inquiry_id, attempt, RESULT_ATTEMPTS, error)
                time.sleep(2)
                continue
            if status == 200:
                detail = f" ({outcome.error_code})" if outcome.error_code else ""
                logger.info("[%s] inquiry %s: %s%s", self.serial, inquiry_id, outcome.status, detail)
            elif status == 409:
                logger.warning("[%s] inquiry %s: sewa sudah habis, hasil ditolak", self.serial, inquiry_id)
            else:
                logger.warning("[%s] inquiry %s: hasil ditolak (HTTP %s %s)", self.serial, inquiry_id, status, body.get("error"))
            return
        logger.error("[%s] hasil inquiry %s tidak terkirim; dindapay mengulang setelah sewa habis", self.serial, inquiry_id)

    def run_lookup(self, extra: list[str], timeout: float) -> Outcome:
        command = [sys.executable, str(LOOKUP), "--serial", self.serial, "--json", *extra]
        try:
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            self.adb("shell", "am", "force-stop", lookup.PACKAGE)
            return Outcome("device_error", error_code="lookup_timeout")
        if self.settings.debug and result.stderr.strip():
            logger.debug("[%s] lookup.py: %s", self.serial, result.stderr.strip())

        lines = result.stdout.strip().splitlines()
        data = parse_json(lines[-1].encode("utf-8")) if lines else {}
        status = data.get("status")
        if status == "ready" and result.returncode == 0:
            return Outcome("ready")
        if status == "done" and result.returncode == 0:
            name = str(data.get("owner_name") or "").strip()
            return Outcome("done", owner_name=name) if name else Outcome("device_error", error_code="name_not_found")
        if status in {"account_error", "device_error"}:
            return Outcome(status, error_code=str(data.get("error_code") or "lookup_failed"))
        return Outcome("device_error", error_code="lookup_crashed")


class Agent:
    """Supervisor: satu worker per serial, plus state yang dibaca dashboard."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.api = Dindapay(settings.url, settings.machine_id)
        self.recent = RecentLog()
        logger.addHandler(self.recent)
        self.started_at = time.time()
        self.lock = threading.Lock()
        self.workers: dict[str, Worker] = {}
        self.stats: dict[str, dict] = {}
        self.adb_states: dict[str, str] = {}
        self.adb_problem: str | None = None
        self.last_scan_at: float | None = None
        self.paused: set[str] = set()
        self.pause_new = False

    def allowed(self, serial: str) -> bool:
        return not self.settings.serials or serial in self.settings.serials

    def supervise(self) -> None:
        try:
            states, problem = lookup.device_states(), None
        except lookup.AccountLookupError as error:
            states, problem = {}, str(error)
            if self.adb_problem is None:
                logger.warning("adb devices gagal: %s", error)
        connected = {serial for serial, state in states.items() if state == "device" and self.allowed(serial)}

        with self.lock:
            self.adb_states, self.adb_problem, self.last_scan_at = states, problem, time.time()
            for serial, worker in list(self.workers.items()):
                if not worker.is_alive():
                    del self.workers[serial]
                elif serial not in connected and not worker.stopping.is_set():
                    logger.info("[%s] HP terlepas", serial)
                    worker.stop()

            # Worker lama yang masih menyelesaikan lookup tetap di dict, jadi satu serial tidak pernah punya dua worker.
            for serial in sorted(connected - self.workers.keys()):
                if self.pause_new:
                    self.paused.add(serial)
                stats = self.stats.setdefault(serial, {**dict.fromkeys(OUTCOMES, 0), "last_result_at": None})
                worker = Worker(serial, self.api, self.settings, stats, paused=serial in self.paused)
                self.workers[serial] = worker
                worker.start()

    def known(self, serial: str) -> bool:
        with self.lock:
            return serial in self.workers or serial in self.adb_states or serial in self.stats

    def worker(self, serial: str) -> Worker | None:
        with self.lock:
            return self.workers.get(serial)

    def pause(self, serial: str) -> bool:
        if not self.known(serial):
            return False
        with self.lock:
            self.paused.add(serial)
        if worker := self.worker(serial):
            worker.pause()
        logger.info("[%s] dimatikan dari dashboard", serial)
        return True

    def resume(self, serial: str) -> bool:
        if not self.known(serial):
            return False
        with self.lock:
            self.paused.discard(serial)
        if worker := self.worker(serial):
            worker.resume()
        logger.info("[%s] dinyalakan dari dashboard", serial)
        return True

    def recheck(self, serial: str) -> bool:
        worker = self.worker(serial)
        if worker is None:
            return False
        worker.recheck()
        logger.info("[%s] cek ulang dari dashboard", serial)
        return True

    def pause_all(self) -> None:
        with self.lock:
            self.pause_new = True
            self.paused.update(self.workers.keys())
            workers = list(self.workers.values())
        for worker in workers:
            worker.pause()
        logger.info("semua HP dimatikan dari dashboard")

    def resume_all(self) -> None:
        with self.lock:
            self.pause_new = False
            self.paused.clear()
            workers = list(self.workers.values())
        for worker in workers:
            worker.resume()
        logger.info("semua HP dinyalakan dari dashboard")

    def device_status(self, serial: str, adb_state: str | None) -> str:
        if adb_state is None:
            return "disconnected"
        if adb_state in {"unauthorized", "offline"}:
            return adb_state
        if adb_state != "device":
            return "offline"
        return "starting" if self.allowed(serial) else "ignored"

    def snapshot(self) -> dict:
        with self.lock:
            workers = dict(self.workers)
            states = dict(self.adb_states)
            stats = {serial: dict(values) for serial, values in self.stats.items()}
            paused = set(self.paused)
            adb_problem, last_scan_at, pause_new = self.adb_problem, self.last_scan_at, self.pause_new

        devices = []
        for serial in sorted(set(states) | set(workers) | set(stats)):
            worker = workers.get(serial)
            device = {
                "serial": serial,
                "adb_state": states.get(serial),
                "paused": serial in paused,
                "stats": stats.get(serial, {**dict.fromkeys(OUTCOMES, 0), "last_result_at": None}),
                "has_worker": worker is not None and worker.is_alive(),
            }
            if device["has_worker"]:
                device.update(worker.snapshot())
            else:
                device.update(
                    status=self.device_status(serial, states.get(serial)),
                    phase_since=None,
                    retry_at=None,
                    last_error=None,
                    inquiry=None,
                    failures=0,
                    heartbeat_ok=None,
                )
            devices.append(device)

        return {
            "machine_id": self.settings.machine_id,
            "dindapay_url": self.settings.url,
            "now": time.time(),
            "started_at": self.started_at,
            "last_scan_at": last_scan_at,
            "dindapay": self.api.health(),
            "adb_problem": adb_problem,
            "all_paused": pause_new,
            "counts": dict(Counter(device["status"] for device in devices)),
            "totals": {outcome: sum(values[outcome] for values in stats.values()) for outcome in OUTCOMES},
            "devices": devices,
            "log": self.recent.latest(150),
        }

    def shutdown(self) -> None:
        with self.lock:
            workers = list(self.workers.values())
        for worker in workers:
            worker.stop()
        for worker in workers:
            worker.join(timeout=self.settings.lookup_timeout + HTTP_TIMEOUT * RESULT_ATTEMPTS)
        for worker in workers:
            lookup.stop_fast_dump(worker.serial)


def secure_url(url: str) -> bool:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme == "https" and parsed.hostname:
        return True
    return parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1"}


def file_config() -> dict:
    path = Path(__file__).with_name("config.json")
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    return data if isinstance(data, dict) else {}


def machine_name() -> str:
    raw = socket.gethostname()
    cleaned = re.sub(r"[^\w.-]+", "-", raw).strip("-.")
    return cleaned or "host"


def parse_args(argv: list[str]) -> Settings:
    config = file_config()
    parser = argparse.ArgumentParser(description="Agent account inquiry Flip untuk dindapay.")
    parser.add_argument("--url", default=os.environ.get("DINDAPAY_URL") or config.get("url"), help="URL dindapay")
    parser.add_argument("--machine-id", default=os.environ.get("INQUIRY_MACHINE_ID") or machine_name(), help="Nama komputer ini")
    parser.add_argument(
        "--serial",
        action="append",
        help="Hanya pakai serial ini, boleh diulang (env INQUIRY_SERIALS, dipisah koma)",
    )
    parser.add_argument("--lookup-timeout", type=float, default=120, help="Batas satu lookup, dalam detik")
    parser.add_argument("--cooldown", type=float, default=1, help="Jeda per HP setelah satu inquiry, dalam detik")
    parser.add_argument(
        "--ui-port",
        type=int,
        default=int(os.environ.get("INQUIRY_UI_PORT", "8790")),
        help="Port dashboard di 127.0.0.1, 0 untuk mematikan (env INQUIRY_UI_PORT)",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Tampilkan stderr lookup.py. Bisa berisi teks layar Flip, jangan dipakai di produksi.",
    )
    args = parser.parse_args(argv)

    if not args.url:
        parser.error('isi config.json: {"url": "https://dindapay.example"}')
    if not secure_url(args.url):
        parser.error("URL dindapay harus https (http hanya untuk localhost)")
    if not re.fullmatch(r"[\w.-]+", args.machine_id):
        parser.error("nama komputer hanya boleh huruf, angka, titik, strip, dan garis bawah")
    serials = args.serial or [value.strip() for value in os.environ.get("INQUIRY_SERIALS", "").split(",") if value.strip()]
    return Settings(
        url=args.url,
        machine_id=args.machine_id,
        serials=frozenset(serials),
        lookup_timeout=args.lookup_timeout,
        cooldown=args.cooldown,
        ui_port=args.ui_port,
        debug=args.debug,
    )


def main(argv: list[str] | None = None) -> int:
    settings = parse_args(sys.argv[1:] if argv is None else argv)
    logging.basicConfig(
        level=logging.DEBUG if settings.debug else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    agent = Agent(settings)
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    logger.info("agent %s mulai, dindapay %s", settings.machine_id, settings.url)
    if settings.ui_port:
        try:
            dashboard.serve(agent, settings.ui_port)
            logger.info("dashboard: http://127.0.0.1:%s", settings.ui_port)
        except OSError as error:
            logger.error("dashboard tidak bisa jalan di port %s: %s", settings.ui_port, error)

    try:
        while not stop.is_set():
            agent.supervise()
            stop.wait(DEVICE_SCAN_INTERVAL)
    except KeyboardInterrupt:
        pass

    logger.info("agent berhenti, menunggu lookup yang sedang jalan")
    agent.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

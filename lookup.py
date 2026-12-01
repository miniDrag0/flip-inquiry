"""Cek nama pemilik rekening lewat aplikasi Flip di HP yang tersambung ADB.

Contoh:
  py lookup.py BCA 1234567890
  py lookup.py --serial emulator-5554 --bank bca --account 1234567890 --json
  py lookup.py --serial emulator-5554 --check --json
  py lookup.py --serial emulator-5554 --list-banks

Bank harus sama persis dengan kode bank Flip (kata setelah "Rekening" di daftar
bank Flip) atau nama yang tampil di daftar. --list-banks mencetak semuanya.

Skrip tidak menekan Lanjutkan dan tidak mengirim uang.

Exit code: 0 berhasil, 3 rekening atau bank ditolak Flip, 4 masalah HP, ADB, atau
layar Flip. Dengan --json, stdout berisi satu baris JSON: status, lalu owner_name
atau error_code. Pesan proses selalu ke stderr.

Env ADB bisa diisi path adb kalau adb tidak ada di PATH.
"""

from __future__ import annotations

import argparse
import atexit
import html
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from xml.etree import ElementTree

EWALLETS = {"dana", "gopay", "ovo", "shopeepay", "linkaja"}

PACKAGE = "id.flip"
ACTIVITY = "id.flip/.MainActivity"
DUMP_REMOTE = "/sdcard/flip-lookup-uidump.xml"
FAST_DUMP_DEX = Path(__file__).with_name("fastdump") / "fastdump.dex"
FAST_DUMP_REMOTE = "/data/local/tmp/flip-fastdump.dex"
FAST_DUMP_LOG = "/data/local/tmp/flip-fastdump.log"
FAST_DUMP_PID = "/data/local/tmp/flip-fastdump.pid"
FAST_DUMP_TOKEN = "/data/local/tmp/flip-fastdump.token"
FAST_DUMP_DEVICE_PORT = 27183
FAST_DUMP_VERSION = "4"
ADB = os.environ.get("ADB", "adb")
ADB_TIMEOUT = 30
MAX_BANK_SCROLLS = 40

EXIT_ACCOUNT_ERROR = 3
EXIT_DEVICE_ERROR = 4

LABELS = {
    "Simpan tujuan ini",
    "Save this destination",
    "Catatan Transfer",
    "Transfer Note",
    "Top Up Note",
    "Bayar makan siang",
    "Paying for lunch",
    "Masukkan Jumlah Transfer",
    "Input Transfer Amount",
    "Masukkan Rekening Tujuan",
    "Input Destination Account",
    "Nomor Rekening",
    "Account Number",
    "Cek Rekening",
    "Cek Nomor",
    "Check Account",
    "Check Number",
    "Nomor E-Wallet",
    "E-Wallet Number",
    "Masukkan Nomor E-Wallet",
    "Input E-Wallet Number",
    "Masukkan Jumlah Top Up",
    "Input Top Up Amount",
    "Enter beneficiary account",
    "Selesai",
    "Done",
    "Lanjutkan",
    "Continue",
    "Rp",
}

HOME_TABS = ("Beranda", "Home")
AMOUNT_TITLES = (
    "Masukkan Jumlah Transfer",
    "Masukkan Jumlah Top Up",
    "Input Transfer Amount",
    "Input Top Up Amount",
)
ACCOUNT_LABELS = ("Nomor Rekening", "Nomor E-Wallet", "Account Number", "E-Wallet Number")
ACCOUNT_PREFIXES = ("nomor rekening", "nomor e-wallet", "account number", "e-wallet number")
ACCOUNT_FORM_TITLES = (
    "Masukkan Rekening Tujuan",
    "Masukkan Nomor E-Wallet",
    "Input Destination Account",
    "Input E-Wallet Number",
)
CHECK_LABELS = ("Cek Rekening", "Cek Nomor", "Check Account", "Check Number")
BANK_LIST_MARKERS = (
    "pilih bank",
    "pilih e-wallet",
    "choose destination bank",
    "choose destination e-wallet",
)
NEW_DESTINATIONS = ("New Destination", "Tujuan Baru", "Rekening Baru", "Tambah Tujuan")
DESTINATION_TITLES = (
    "Pilih Bank Tujuan",
    "Pilih E-Wallet Tujuan",
    "Choose Destination Bank",
    "Choose Destination E-Wallet",
)
NAME_DESC_MARKERS = (
    "Catatan Transfer",
    "Pastikan jumlah",
    "Transfer Note",
    "Top Up Note",
    "Make sure the top up amount",
    "Make sure the amount",
)

# Urutan penting: pesan rekening dicek sebelum "coba lagi" / "try again" karena bisa muncul bersamaan.
SCREEN_ERRORS = (
    ("mohon tambah angkanya", "invalid_account"),
    ("please add more numbers", "invalid_account"),
    ("invalid account", "invalid_account"),
    ("tidak valid", "invalid_account"),
    ("tidak ditemukan", "account_not_found"),
    ("not found", "account_not_found"),
    ("pastikan nomor rekening", "account_not_found"),
    ("make sure the account", "account_not_found"),
    ("coba lagi", None),
    ("try again", None),
)

serial: str | None = None
screen: tuple[int, int] | None = None
fast_dump_port: int | None = None
fast_dump_token: str | None = None


class AccountLookupError(Exception):
    """HP, ADB, atau layar Flip bermasalah. Inquiry boleh dicoba lagi di HP lain."""

    def __init__(self, message: str, code: str = "lookup_failed") -> None:
        super().__init__(message)
        self.code = code


class AccountRejected(AccountLookupError):
    """Flip menolak rekening atau bank. Dicoba di HP lain hasilnya tetap sama."""


@dataclass
class Node:
    text: str
    desc: str
    bounds: tuple[int, int, int, int]
    clickable: bool
    clazz: str
    enabled: bool = True
    hint: str = ""

    @property
    def center(self) -> tuple[int, int]:
        x1, y1, x2, y2 = self.bounds
        return (x1 + x2) // 2, (y1 + y2) // 2

    @property
    def visible(self) -> bool:
        x1, y1, x2, y2 = self.bounds
        return x2 > x1 and y2 > y1


def log(message: str) -> None:
    print(message, file=sys.stderr)


def adb(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    target = ["-s", serial] if serial else []
    try:
        result = subprocess.run(
            [ADB, *target, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=ADB_TIMEOUT,
        )
    except FileNotFoundError as error:
        raise AccountLookupError("adb tidak ditemukan. Pasang platform-tools atau isi env ADB.", "adb_missing") from error
    except subprocess.TimeoutExpired as error:
        raise AccountLookupError("adb tidak merespons.", "adb_timeout") from error
    if check and result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise AccountLookupError(detail or f"adb {args[0]} gagal", "adb_failed")
    return result


def device_states() -> dict[str, str]:
    """Serial ke status adb: device, unauthorized, offline, dan lain-lain."""
    states = {}
    for line in adb("devices").stdout.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2:
            states[parts[0]] = parts[1]
    return states


def connected_serials() -> list[str]:
    return [name for name, state in device_states().items() if state == "device"]


def select_device(wanted: str | None) -> None:
    global serial
    serials = connected_serials()
    if wanted:
        if wanted not in serials:
            raise AccountLookupError(f"HP {wanted} tidak tersambung atau belum diizinkan USB debugging.", "no_device")
        serial = wanted
    elif len(serials) == 1:
        serial = serials[0]
    else:
        raise AccountLookupError(
            "Sambungkan satu HP Android dengan USB debugging nyala, atau pilih dengan --serial.",
            "no_device",
        )


def keep_screen_on() -> str | None:
    """Nyalakan stay-awake. Mengembalikan nilai lama kalau tadi diubah."""
    previous = adb("shell", "settings", "get", "global", "stay_on_while_plugged_in").stdout.strip()
    if previous == "7":
        return None
    adb("shell", "settings", "put", "global", "stay_on_while_plugged_in", "7")
    return "0" if previous in {"", "null"} else previous


def screen_size() -> tuple[int, int]:
    global screen
    if screen is None:
        # Baris "Override size" ada setelah "Physical size" dan itulah ukuran yang dipakai.
        sizes = re.findall(r"(\d+)x(\d+)", adb("shell", "wm", "size").stdout)
        if not sizes:
            raise AccountLookupError("Ukuran layar tidak terbaca.", "adb_failed")
        screen = int(sizes[-1][0]), int(sizes[-1][1])
    return screen


def swipe_up(start: float, end: float, duration_ms: int) -> None:
    width, height = screen_size()
    x = str(width // 2)
    adb("shell", "input", "swipe", x, str(int(height * start)), x, str(int(height * end)), str(duration_ms))


def keyguard_state() -> str:
    return adb("shell", "dumpsys", "window").stdout


def wake() -> None:
    adb("shell", "input keyevent KEYCODE_WAKEUP; wm dismiss-keyguard", check=False)


def ensure_unlocked() -> None:
    state = keyguard_state()
    if "isKeyguardShowing=true" not in state and "mDreamingLockscreen=true" not in state:
        return
    swipe_up(0.75, 0.29, 250)
    time.sleep(0.3)
    if "isKeyguardShowing=true" in keyguard_state():
        raise AccountLookupError("HP terkunci. Buka kuncinya dulu, lalu jalankan lagi.", "device_locked")


def local_dump_path() -> Path:
    name = re.sub(r"[^A-Za-z0-9]+", "_", serial or "default")
    return Path(tempfile.gettempdir()) / f"flip-lookup-{name}.xml"


def close_fast_dump_forward() -> None:
    global fast_dump_port, fast_dump_token
    if fast_dump_port is None:
        return
    try:
        adb("forward", "--remove", f"tcp:{fast_dump_port}", check=False)
    except AccountLookupError:
        pass
    fast_dump_port = None
    fast_dump_token = None


def stop_fast_dump(device: str) -> None:
    """Hentikan helper yang persisten ketika agent induk dimatikan."""
    try:
        subprocess.run(
            [
                ADB,
                "-s",
                device,
                "shell",
                f"pkill -f '^app_process /system/bin FastDump$'; "
                f"rm -f {FAST_DUMP_PID} {FAST_DUMP_TOKEN} {FAST_DUMP_LOG}",
            ],
            capture_output=True,
            timeout=5,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass


atexit.register(close_fast_dump_forward)


def fast_dump_request(command: str, timeout: float = 1.0) -> str:
    if fast_dump_port is None or fast_dump_token is None:
        raise OSError("fast dump belum tersambung")
    with socket.create_connection(("127.0.0.1", fast_dump_port), timeout=timeout) as connection:
        connection.settimeout(timeout)
        connection.sendall(f"{fast_dump_token} {command}\n".encode())
        chunks: list[bytes] = []
        size = 0
        while True:
            chunk = connection.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
            if size > 2_000_000:
                raise OSError("jawaban fast dump terlalu besar")
            ending = b"".join(chunks[-2:])
            if ending == b".\n" or ending.endswith(b"\n.\n"):
                break
    body = b"".join(chunks).decode("utf-8", errors="replace")
    if body == ".\n":
        return ""
    return body[:-3] if body.endswith("\n.\n") else body


def start_fast_dump() -> bool:
    global fast_dump_port, fast_dump_token
    if not FAST_DUMP_DEX.exists() or serial is None:
        return False
    if fast_dump_port is None:
        forwarded = adb("forward", "tcp:0", f"tcp:{FAST_DUMP_DEVICE_PORT}", check=False)
        if forwarded.returncode != 0:
            return False
        try:
            fast_dump_port = int(forwarded.stdout.strip())
        except ValueError:
            return False
    if fast_dump_token is None:
        saved = adb("shell", "cat", FAST_DUMP_TOKEN, check=False)
        candidate = saved.stdout.strip()
        if re.fullmatch(r"[0-9a-f]{32}", candidate):
            fast_dump_token = candidate
    try:
        if fast_dump_request("version", 0.3).strip() == f"VERSION {FAST_DUMP_VERSION}":
            return True
    except OSError:
        pass

    adb(
        "shell",
        "pkill",
        "-f",
        "^app_process /system/bin FastDump$",
        check=False,
    )
    pushed = adb("push", str(FAST_DUMP_DEX), FAST_DUMP_REMOTE, check=False)
    if pushed.returncode != 0:
        return False
    fast_dump_token = secrets.token_hex(16)
    command = (
        f"rm -f {FAST_DUMP_LOG}; printf %s {fast_dump_token} >{FAST_DUMP_TOKEN}; "
        f"chmod 600 {FAST_DUMP_TOKEN}; "
        f"nohup env CLASSPATH={FAST_DUMP_REMOTE}:/system/framework/uiautomator.jar "
        f"app_process /system/bin FastDump {fast_dump_token} >{FAST_DUMP_LOG} 2>&1 </dev/null & "
        f"echo $! >{FAST_DUMP_PID}"
    )
    if adb("shell", command, check=False).returncode != 0:
        return False
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        try:
            if fast_dump_request("version", 0.25).strip() == f"VERSION {FAST_DUMP_VERSION}":
                return True
        except OSError:
            time.sleep(0.05)
    return False


def unescape_fast_dump(value: str) -> str:
    output: list[str] = []
    escaped = False
    for char in value:
        if escaped:
            output.append("\t" if char == "t" else "\n" if char == "n" else char)
            escaped = False
        elif char == "\\":
            escaped = True
        else:
            output.append(char)
    if escaped:
        output.append("\\")
    return "".join(output)


def nodes_from_fast_dump(content: str) -> list[Node]:
    nodes: list[Node] = []
    for line in content.splitlines():
        if not line or line.startswith("ERROR "):
            continue
        fields = line.split("\t")
        if len(fields) != 10:
            continue
        try:
            bounds = tuple(int(value) for value in fields[2:6])
        except ValueError:
            continue
        nodes.append(
            Node(
                text=unescape_fast_dump(fields[0]),
                desc=unescape_fast_dump(fields[1]),
                bounds=bounds,
                clickable=fields[6] == "1",
                enabled=fields[7] == "1",
                clazz=unescape_fast_dump(fields[8]),
                hint=unescape_fast_dump(fields[9]),
            )
        )
    return nodes


def fast_dump_nodes() -> list[Node] | None:
    try:
        if not start_fast_dump():
            return None
        deadline = time.monotonic() + 4.5
        while time.monotonic() < deadline:
            remaining = deadline - time.monotonic()
            try:
                response = fast_dump_request("dump", min(4.0, max(0.25, remaining)))
            except OSError:
                if time.monotonic() < deadline:
                    time.sleep(0.04)
                    continue
                raise
            nodes = nodes_from_fast_dump(response)
            if nodes:
                return nodes
            if response and not response.startswith("ERROR "):
                break
            time.sleep(0.04)
        raise AccountLookupError("Layar Android belum siap dibaca.", "ui_dump_failed")
    except (AccountLookupError, OSError):
        if fast_dump_port is None:
            return None
        raise


def nodes_from_xml(content: str) -> list[Node]:
    start = content.find("<?xml")
    end = content.rfind("</hierarchy>")
    if start < 0 or end < 0:
        raise ElementTree.ParseError("xml tidak lengkap")
    root = ElementTree.fromstring(content[start : end + len("</hierarchy>")])
    nodes: list[Node] = []
    for element in root.iter("node"):
        match = re.match(
            r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]",
            element.attrib.get("bounds", ""),
        )
        if not match:
            continue
        nodes.append(
            Node(
                text=html.unescape(element.attrib.get("text", "")),
                desc=html.unescape(element.attrib.get("content-desc", "")),
                bounds=tuple(int(value) for value in match.groups()),
                clickable=element.attrib.get("clickable") == "true",
                clazz=element.attrib.get("class", ""),
                enabled=element.attrib.get("enabled") != "false",
                hint=html.unescape(element.attrib.get("hint", "")),
            )
        )
    return nodes


def dump_nodes() -> list[Node]:
    fast = fast_dump_nodes()
    if fast is not None:
        return fast
    last_error = "uiautomator dump gagal"
    local = local_dump_path()
    for _ in range(3):
        # Satu panggilan exec-out menghindari dump lalu pull. Beberapa HP hanya mendukung dump ke file.
        streamed = adb("exec-out", "uiautomator", "dump", "/dev/tty", check=False)
        if streamed.returncode == 0 and "</hierarchy>" in streamed.stdout:
            try:
                return nodes_from_xml(streamed.stdout)
            except ElementTree.ParseError as error:
                last_error = str(error)
        result = adb("shell", "uiautomator", "dump", DUMP_REMOTE, check=False)
        output = f"{result.stdout}\n{result.stderr}"
        if "dumped to" not in output:
            last_error = (streamed.stderr or output).strip() or last_error
            time.sleep(0.4)
            continue
        pulled = adb("pull", DUMP_REMOTE, str(local), check=False)
        if pulled.returncode != 0 or not local.exists():
            last_error = (pulled.stderr or pulled.stdout).strip()
            time.sleep(0.4)
            continue
        try:
            content = local.read_text(encoding="utf-8")
        finally:
            local.unlink(missing_ok=True)
        try:
            return nodes_from_xml(content)
        except ElementTree.ParseError as error:
            last_error = str(error)
            time.sleep(0.4)
    raise AccountLookupError(last_error, "ui_dump_failed")


def wait_nodes(predicate, timeout: float, label: str, code: str = "ui_timeout", settle: float = 0.0) -> list[Node]:
    # Fast dump murah untuk dipoll; dump bawaan Android perlu jeda agar tidak membuang beberapa detik.
    if settle:
        time.sleep(min(settle, 0.12) if fast_dump_port is not None else settle)
    deadline = time.time() + timeout
    last: list[Node] = []
    while time.time() < deadline:
        last = dump_nodes()
        if predicate(last):
            return last
        error = screen_error(last)
        if error:
            raise error
        time.sleep(0.05 if fast_dump_port is not None else 0.2)
    visible = ", ".join(texts(last)[:8]) or "layar kosong"
    raise AccountLookupError(f"Timeout menunggu {label}. Yang terlihat: {visible}", code)


def texts(nodes: list[Node]) -> list[str]:
    return [node.text for node in nodes if node.text]


def screen_error(nodes: list[Node]) -> AccountLookupError | None:
    for snippet, code in SCREEN_ERRORS:
        for node in nodes:
            if snippet in node.text.casefold():
                if code:
                    return AccountRejected(node.text, code)
                return AccountLookupError(node.text, "flip_error")
    return None


def find_text(nodes: list[Node], value: str) -> Node | None:
    return next((node for node in nodes if node.text == value), None)


def find_desc(nodes: list[Node], value: str) -> Node | None:
    return next((node for node in nodes if node.desc == value and node.clickable and node.visible), None)


def find_text_any(nodes: list[Node], values: tuple[str, ...]) -> Node | None:
    for value in values:
        found = find_text(nodes, value)
        if found is not None:
            return found
    return None


def find_desc_any(nodes: list[Node], values: tuple[str, ...]) -> Node | None:
    for value in values:
        found = find_desc(nodes, value)
        if found is not None:
            return found
    return None


def typed_text(node: Node) -> str:
    # Hint yang tampil di kolom kosong bukan isi yang diketik pengguna.
    if node.hint and node.text == node.hint:
        return ""
    return node.text


def tap(node: Node) -> None:
    x, y = node.center
    adb("shell", "input", "tap", str(x), str(y))


def tap_points(points: list[tuple[int, int, float]]) -> None:
    parts: list[str] = []
    for x, y, delay in points:
        parts.append(f"input tap {x} {y}")
        if delay:
            parts.append(f"sleep {delay}")
    adb("shell", "; ".join(parts))


def norm(value: str) -> str:
    value = html.unescape(value or "").casefold().replace("_", " ")
    value = re.sub(r"\s+", " ", value).strip()
    value = re.sub(r"^rekening\s+", "", value)
    value = re.sub(r"^bank\s+", "", value)
    return value


def bank_aliases(value: str) -> set[str]:
    # "BRI / BRI VA" dan "CIMB/CIMB Syariah" tetap cocok dengan bri dan cimb.
    # "BCA Syariah" tidak dipecah, supaya tidak pernah ketuker dengan BCA.
    folded = norm(value)
    aliases = {folded} if folded else set()
    for part in re.split(r"\s*/\s*", folded):
        part = part.strip()
        if part:
            aliases.add(part)
    return aliases


def same_bank(value: str, query: str) -> bool:
    return norm(query) in bank_aliases(value)


def row_label(nodes: list[Node], row: Node) -> str:
    x1, y1, x2, y2 = row.bounds
    parts = []
    for node in nodes:
        if not node.text:
            continue
        cx, cy = node.center
        if x1 <= cx <= x2 and y1 <= cy <= y2:
            parts.append(node.text)
    return " ".join(parts)


def bank_rows(nodes: list[Node]) -> list[Node]:
    return [
        node
        for node in nodes
        if node.clickable and node.visible and node.desc.casefold().startswith("rekening ")
    ]


def flip_bank_code(row: Node) -> str:
    return row.desc.split(" ", 1)[1].strip()


def match_bank_row(nodes: list[Node], bank: str) -> Node | None:
    # Hanya cocok persis supaya "BCA" tidak pernah menekan "BCA Syariah".
    # Kalau ada beberapa node, pakai yang paling kecil supaya kontainer selebar layar tidak mengalahkan kartunya.
    query = norm(bank)
    matches = [
        row
        for row in bank_rows(nodes)
        if same_bank(row.desc, query) or same_bank(row_label(nodes, row), query)
    ]
    if not matches:
        return None
    exact = [
        row
        for row in matches
        if norm(flip_bank_code(row)) == query or norm(row_label(nodes, row)) == query
    ]
    pool = exact or matches

    def area(row: Node) -> int:
        return (row.bounds[2] - row.bounds[0]) * (row.bounds[3] - row.bounds[1])

    return min(pool, key=area)


def on_home(nodes: list[Node]) -> bool:
    return find_text(nodes, "Transfer") is not None and find_text_any(nodes, HOME_TABS) is not None


def on_bank_list(nodes: list[Node]) -> bool:
    if not bank_rows(nodes):
        return False
    if any(any(marker in node.text.casefold() for marker in BANK_LIST_MARKERS) for node in nodes):
        return True
    # Form yang sedang terbuka bisa masih menyimpan baris bank dari sheet sebelumnya.
    if account_label(nodes) is not None or check_button(nodes) is not None:
        return False
    return True


def is_ewallet(bank: str) -> bool:
    return norm(bank) in EWALLETS


def account_label(nodes: list[Node]) -> Node | None:
    exact = find_text_any(nodes, ACCOUNT_LABELS)
    if exact is not None:
        return exact
    # BRI dan beberapa bank memakai "Nomor Rekening / Virtual Account".
    return next((node for node in nodes if node.text.casefold().startswith(ACCOUNT_PREFIXES)), None)


def check_button(nodes: list[Node]) -> Node | None:
    found = find_desc_any(nodes, CHECK_LABELS)
    if found is not None:
        return found
    return next((node for node in nodes if node.text in CHECK_LABELS and node.clickable and node.visible), None)


def account_input(nodes: list[Node]) -> Node | None:
    label = account_label(nodes)
    button = check_button(nodes)
    if label is None or button is None:
        return None
    fields = [
        node
        for node in nodes
        if node.clazz.endswith("EditText")
        and node.visible
        and label.bounds[1] < node.bounds[1] < button.bounds[1]
        and node.bounds[2] - node.bounds[0] >= (label.bounds[2] - label.bounds[0]) // 2
        and not (node.hint or node.text).casefold().startswith(("search name", "cari nama"))
    ]
    return min(fields, key=lambda node: node.bounds[1]) if fields else None


def on_account_form(nodes: list[Node]) -> bool:
    # Sheet pilih bank masih menumpuk di atas form lama, jadi form itu belum yang baru.
    if on_bank_list(nodes):
        return False
    return (
        find_text_any(nodes, ACCOUNT_FORM_TITLES) is not None
        and account_label(nodes) is not None
        and check_button(nodes) is not None
        and account_input(nodes) is not None
    )


def form_shows_bank(nodes: list[Node], bank: str) -> bool:
    if not on_account_form(nodes):
        return False
    title = find_text_any(nodes, ACCOUNT_FORM_TITLES)
    label = account_label(nodes)
    if title is None or label is None:
        return False
    query = norm(bank)
    return any(
        title.bounds[3] <= node.center[1] < label.bounds[1]
        and (same_bank(node.text, query) or same_bank(node.desc, query))
        for node in nodes
    )


def form_ready_for_bank(nodes: list[Node], bank: str) -> bool:
    if not form_shows_bank(nodes, bank):
        return False
    available = {
        node.desc.split("-", 1)[1]
        for node in nodes
        if node.clickable and node.visible and node.desc.startswith("undefined-")
    }
    return set("0123456789").issubset(available) and "delete" in available


def found_title(nodes: list[Node]) -> Node | None:
    prefixes = (
        "rekening tujuan ditemukan",
        "e-wallet tujuan ditemukan",
        "destination account found",
        "destination e-wallet found",
        "account found",
    )
    return next((node for node in nodes if node.text.casefold().startswith(prefixes)), None)


def on_amount_screen(nodes: list[Node]) -> bool:
    return find_text_any(nodes, AMOUNT_TITLES) is not None or found_title(nodes) is not None


def on_final_amount_screen(nodes: list[Node]) -> bool:
    return find_text_any(nodes, AMOUNT_TITLES) is not None


def new_destination(nodes: list[Node]) -> Node | None:
    found = find_desc_any(nodes, NEW_DESTINATIONS)
    if found is not None:
        return found
    return next((node for node in nodes if node.text in NEW_DESTINATIONS and node.clickable and node.visible), None)


def transfer_button(nodes: list[Node]) -> Node:
    label = find_text(nodes, "Transfer")
    if label is None:
        raise AccountLookupError("Tombol Transfer tidak ketemu.", "ui_not_found")
    lx1, ly1, lx2, ly2 = label.bounds
    candidates = []
    for node in nodes:
        if not node.clickable or not node.visible:
            continue
        x1, y1, x2, y2 = node.bounds
        if x2 < lx1 or x1 > lx2 or y2 < ly1 - 160 or y1 > ly2 + 10:
            continue
        candidates.append(((x2 - x1) * (y2 - y1), node))
    if not candidates:
        raise AccountLookupError("Tombol Transfer tidak bisa ditekan.", "ui_not_found")
    candidates.sort(key=lambda item: item[0])
    return candidates[0][1]


def ensure_flip_installed() -> None:
    if "package:" not in adb("shell", "pm", "path", PACKAGE, check=False).stdout:
        raise AccountLookupError("Aplikasi Flip belum terpasang di HP ini.", "flip_missing")


def looks_like_flip(nodes: list[Node]) -> bool:
    return (
        on_home(nodes)
        or on_bank_list(nodes)
        or on_account_form(nodes)
        or on_amount_screen(nodes)
        or choosing_destination(nodes) is not None
        or favorites_for(nodes, False)
        or favorites_for(nodes, True)
        or find_desc(nodes, "Tombol Transfer Rekening Bank") is not None
        or find_desc(nodes, "Tombol Transfer E-Wallet") is not None
    )


def choosing_destination(nodes: list[Node]) -> Node | None:
    return next(
        (node for node in nodes if node.text in DESTINATION_TITLES and node.visible),
        None,
    )


def favorites_for(nodes: list[Node], ewallet: bool) -> bool:
    """Layar tujuan favorit, sebelum daftar bank atau e-wallet dibuka."""
    # Form dan layar jumlah masih menyisakan teks favorit di belakang sheet. Itu bukan daftar yang bisa ditekan.
    if (
        on_account_form(nodes)
        or on_amount_screen(nodes)
        or choosing_destination(nodes) is not None
        or new_destination(nodes) is None
        or on_bank_list(nodes)
    ):
        return False
    blob = " ".join(node.text for node in nodes).casefold()
    if ewallet:
        return "favorite e-wallet" in blob or "e-wallet favorit" in blob or "search name, e-wallet" in blob
    return "favorite destination" in blob or "tujuan favorit" in blob or "search name, bank" in blob


def list_matches(nodes: list[Node], ewallet: bool) -> bool:
    if not on_bank_list(nodes):
        return False
    wallets = any(norm(flip_bank_code(row)) in EWALLETS for row in bank_rows(nodes))
    return wallets if ewallet else not wallets


def cold_start() -> list[Node]:
    log("Membuka Flip...")
    adb("shell", "am", "force-stop", PACKAGE)
    adb("shell", "am", "start", "-n", ACTIVITY)
    return wait_nodes(on_home, 20, "halaman utama Flip", "flip_not_ready", settle=1.0)


def open_flip() -> list[Node]:
    nodes = dump_nodes()
    if on_home(nodes):
        log("Flip sudah terbuka.")
        return nodes
    return cold_start()


def open_destination_list(nodes: list[Node], ewallet: bool) -> list[Node]:
    choice = "Tombol Transfer E-Wallet" if ewallet else "Tombol Transfer Rekening Bank"
    log("Membuka transfer e-wallet..." if ewallet else "Membuka transfer rekening bank...")
    if not on_home(nodes) and find_desc(nodes, choice) is None:
        nodes = open_flip()
    if find_desc(nodes, choice) is None:
        tap(transfer_button(nodes))
        nodes = wait_nodes(lambda current: find_desc(current, choice) is not None, 8, "pilihan transfer", settle=0.45)
    button = find_desc(nodes, choice)
    assert button is not None
    tap(button)
    label = "daftar e-wallet" if ewallet else "daftar bank"
    nodes = wait_nodes(
        lambda current: list_matches(current, ewallet) or new_destination(current) is not None,
        8,
        label,
        settle=0.45,
    )
    # Flip berbahasa Inggris menampilkan tujuan favorit dulu. Daftar bank ada di balik "New Destination".
    if list_matches(nodes, ewallet):
        return nodes
    button = new_destination(nodes)
    assert button is not None
    log("Membuka tujuan baru...")
    tap(button)
    return wait_nodes(lambda current: list_matches(current, ewallet), 8, label, settle=0.45)


def open_bank_list(nodes: list[Node]) -> list[Node]:
    return open_destination_list(nodes, False)


def scroll_bank_list() -> list[Node]:
    swipe_up(0.71, 0.44, 280)
    time.sleep(0.5)
    return dump_nodes()


def search_field(nodes: list[Node]) -> Node | None:
    edits = [node for node in nodes if node.clazz.endswith("EditText") and node.visible]
    # Kolom cari di layar tujuan favorit tetap ada di pohon UI di belakang sheet bank.
    edits = [
        node
        for node in edits
        if not (node.hint or node.text).casefold().startswith(("search name", "cari nama"))
    ]
    label = account_label(nodes)
    if label is not None:
        edits = [node for node in edits if node.bounds[3] <= label.bounds[1]]
    if not edits:
        return None
    rows = bank_rows(nodes)
    if rows:
        top = min(row.bounds[1] for row in rows)
        above = [node for node in edits if node.bounds[1] < top]
        if above:
            return max(above, key=lambda node: node.bounds[1])
    return min(edits, key=lambda node: node.bounds[1])


def set_search_field(field: Node, value: str) -> None:
    tap(field)
    time.sleep(0.12)
    parts = ["input keyevent 67; sleep 0.05" for _ in range(len(typed_text(field)) + 2)]
    parts.extend(f"input text {char}; sleep 0.10" for char in value)
    if parts:
        adb("shell", "; ".join(parts))


def search_is_empty(nodes: list[Node]) -> bool:
    field = search_field(nodes)
    return field is not None and not typed_text(field)


def search_bank(bank: str, nodes: list[Node]) -> list[Node] | None:
    """Saring daftar bank lewat kolom cari. Lebih cepat daripada menggulir puluhan baris."""
    query = re.sub(r"[^a-z0-9_]", "", bank.casefold())
    if not query:
        return None
    field = search_field(nodes)
    if field is None:
        return None
    row = None
    for _ in range(3):
        # Animasi sheet kadang menelan fokus pertama; verifikasi hasil dan ulang sekali.
        set_search_field(field, query)
        time.sleep(0.15)
        nodes = dump_nodes()
        row = match_bank_row(nodes, bank)
        if row is not None:
            break
        field = search_field(nodes)
        if field is None:
            break
    if row is None:
        return None
    tap(row)
    time.sleep(0.2)
    nodes = dump_nodes()
    if form_ready_for_bank(nodes, bank):
        return nodes
    # Pada beberapa versi Flip ketukan pertama hanya menutup keyboard pencarian.
    row = match_bank_row(nodes, bank)
    if row is None:
        raise AccountLookupError("Hasil pencarian bank menghilang.", "ui_timeout")
    tap(row)
    return wait_nodes(lambda current: form_ready_for_bank(current, bank), 2, "form nomor rekening", settle=0.3)


def open_bank_row(bank: str, nodes: list[Node]) -> list[Node] | None:
    row = match_bank_row(nodes, bank)
    if row is None:
        return None
    tap(row)
    return wait_nodes(lambda current: form_ready_for_bank(current, bank), 1.5, "form nomor rekening", settle=0.3)


def select_bank(bank: str, nodes: list[Node] | None = None) -> list[Node]:
    log(f"Memilih {bank}...")
    nodes = nodes or dump_nodes()
    # Bank populer sudah ada di layar. Mencari lagi menambah ketukan dan dua kali baca UI.
    if match_bank_row(nodes, bank) is not None:
        try:
            opened = open_bank_row(bank, nodes)
            if opened is not None:
                return opened
        except AccountLookupError:
            nodes = dump_nodes()
    found = search_bank(bank, nodes)
    if found is not None:
        return found
    nodes = dump_nodes()
    previous: list[str] | None = None
    for _ in range(MAX_BANK_SCROLLS):
        if form_ready_for_bank(nodes, bank):
            return nodes
        row = match_bank_row(nodes, bank)
        if row is not None:
            tap(row)
            return wait_nodes(lambda current: form_ready_for_bank(current, bank), 6, "form nomor rekening", settle=0.4)
        visible = [item.desc for item in bank_rows(nodes)]
        if visible == previous:
            break
        previous = visible
        nodes = scroll_bank_list()
    raise AccountRejected(f"{bank} tidak ada di daftar Flip.", "unsupported_bank")


def list_banks() -> list[tuple[str, str]]:
    wake()
    nodes = open_bank_list(open_flip())
    banks: dict[str, str] = {}
    previous: list[str] | None = None
    for _ in range(MAX_BANK_SCROLLS * 2):
        rows = bank_rows(nodes)
        for row in rows:
            banks.setdefault(flip_bank_code(row), row_label(nodes, row))
        visible = [row.desc for row in rows]
        if visible == previous:
            break
        previous = visible
        nodes = scroll_bank_list()
    adb("shell", "am", "force-stop", PACKAGE, check=False)
    return sorted(banks.items())


def account_field(nodes: list[Node]) -> Node:
    field = account_input(nodes)
    if field is None:
        raise AccountLookupError("Kolom nomor rekening tidak ketemu.", "ui_not_found")
    return field


def keypad(nodes: list[Node]) -> dict[str, Node]:
    keys = {}
    for node in nodes:
        if node.clickable and node.visible and node.desc.startswith("undefined-"):
            keys[node.desc.split("-", 1)[1]] = node
    missing = [digit for digit in "0123456789" if digit not in keys]
    if missing or "delete" not in keys:
        raise AccountLookupError("Keypad nomor rekening tidak ketemu.", "ui_not_found")
    return keys


def clear_button(nodes: list[Node], field: Node) -> Node | None:
    _, y1, x2, y2 = field.bounds
    mid_y = (y1 + y2) / 2
    for node in nodes:
        if not node.clickable or not node.visible or node is field:
            continue
        cx, cy = node.center
        width = node.bounds[2] - node.bounds[0]
        height = node.bounds[3] - node.bounds[1]
        if width < 140 and height < 140 and abs(cy - mid_y) < 40 and x2 - 80 <= cx <= x2 + 40:
            return node
    return None


def enter_account(account: str, nodes: list[Node] | None = None) -> list[Node]:
    log("Mengisi nomor rekening...")
    nodes = nodes or dump_nodes()
    field = account_field(nodes)
    current = typed_text(field)
    if current == account:
        return nodes
    keys = keypad(nodes)
    points: list[tuple[int, int, float]] = []
    clearer = clear_button(nodes, field) if current else None
    if clearer is not None:
        x, y = clearer.center
        points.append((x, y, 0.3))
    else:
        delete = keys["delete"].center
        points.extend((delete[0], delete[1], 0.06) for _ in current)
    for digit in account:
        x, y = keys[digit].center
        points.append((x, y, 0.04))
    tap_points(points)

    nodes = wait_nodes(lambda current: account_input(current) is not None, 1, "kolom nomor rekening", settle=0.05)
    typed = typed_text(account_field(nodes))
    if typed == account:
        return nodes

    log("Nomor belum pas, diisi ulang...")
    keys = keypad(nodes)
    delete = keys["delete"].center
    points = [(delete[0], delete[1], 0.08) for _ in typed]
    for digit in account:
        x, y = keys[digit].center
        points.append((x, y, 0.18))
    tap_points(points)
    nodes = wait_nodes(lambda current: account_input(current) is not None, 1, "kolom nomor rekening", settle=0.05)
    typed = typed_text(account_field(nodes))
    if typed != account:
        raise AccountLookupError("Nomor rekening yang terisi tidak sama dengan yang diminta.", "typing_mismatch")
    return nodes


def short_name(value: str) -> str:
    return re.split(r"[\n,]", value, maxsplit=1)[0].strip()


def looks_like_person(value: str) -> bool:
    value = short_name(value)
    if len(value) < 4 or len(value) > 50 or "/" in value or re.search(r"\d", value):
        return False
    if not re.search(r"[A-Za-z]", value):
        return False
    folded = value.casefold()
    blocked = ("rekening", "ditemukan", "transfer", "top up", "admin", "biaya", "bank ")
    return not folded.startswith(blocked) and not any(word in folded for word in blocked[:5])


def owner_name(nodes: list[Node]) -> str:
    for marker in NAME_DESC_MARKERS:
        pattern = rf",\s*(.+?),\s*{re.escape(marker)}"
        for node in nodes:
            match = re.search(pattern, node.desc)
            if match and looks_like_person(match.group(1)):
                return short_name(match.group(1))

    title = find_text_any(nodes, AMOUNT_TITLES) or found_title(nodes)
    if title is None:
        raise AccountLookupError("Nama pemilik tidak ketemu.", "name_not_found")
    for node in nodes:
        if node.bounds[1] <= title.bounds[3] or not node.text or node.text in LABELS:
            continue
        if looks_like_person(node.text):
            return short_name(node.text)
    raise AccountLookupError("Nama pemilik tidak ketemu.", "name_not_found")


def read_owner_name(nodes: list[Node] | None = None) -> str:
    log("Mengecek rekening...")
    nodes = nodes or dump_nodes()

    def ready(current: list[Node]) -> bool:
        button = check_button(current)
        return button is not None and button.enabled

    if not ready(nodes):
        nodes = wait_nodes(ready, 6, "tombol cek rekening", settle=0.25)
    button = check_button(nodes)
    if button is None:
        raise AccountLookupError("Tombol cek rekening tidak ketemu.", "ui_not_found")
    x, y = button.center
    # Tombol sering menempel di tepi bawah. Ketuk bagian atasnya supaya tidak kena bilah navigasi.
    if y > button.bounds[3] - 30:
        y = button.bounds[1] + 16
    adb("shell", "input", "tap", str(x), str(y))
    nodes = wait_nodes(on_amount_screen, 10, "nama pemilik rekening", settle=0.8)
    return owner_name(nodes)


def check_ready() -> None:
    ensure_flip_installed()
    wake()
    nodes = dump_nodes()
    if looks_like_flip(nodes):
        return
    ensure_unlocked()
    cold_start()


def prepare_list(ewallet: bool) -> list[Node]:
    wake()
    nodes = dump_nodes()
    if not looks_like_flip(nodes):
        ensure_unlocked()
        nodes = cold_start()
    choice = "Tombol Transfer E-Wallet" if ewallet else "Tombol Transfer Rekening Bank"
    label = "daftar e-wallet" if ewallet else "daftar bank"
    for _ in range(6):
        if found_title(nodes) is not None and not on_final_amount_screen(nodes):
            # Flip masih menganimasikan hasil cek menuju layar jumlah. Back pada saat ini
            # bisa dibatalkan oleh transisi otomatis dan mengembalikan rekening sebelumnya.
            nodes = wait_nodes(on_final_amount_screen, 3, "layar jumlah", settle=0.1)
            continue
        if on_account_form(nodes) or on_amount_screen(nodes):
            adb("shell", "input keyevent KEYCODE_BACK", check=False)
            nodes = wait_nodes(lambda current: True, 4, "kembali", settle=0.3)
            continue
        if list_matches(nodes, ewallet):
            field = search_field(nodes)
            if field is not None and typed_text(field):
                set_search_field(field, "")
                nodes = wait_nodes(
                    lambda current: list_matches(current, ewallet) and search_is_empty(current),
                    2,
                    label,
                )
            return nodes
        choosing = choosing_destination(nodes)
        if choosing is not None:
            title = choosing.text.casefold()
            matches_kind = ("e-wallet" in title) == ewallet
            if matches_kind:
                field = search_field(nodes)
                if field is not None and typed_text(field):
                    set_search_field(field, "")
                return wait_nodes(
                    lambda current: list_matches(current, ewallet) and search_is_empty(current),
                    3,
                    label,
                )
            adb("shell", "input", "keyevent", "KEYCODE_BACK", check=False)
            nodes = wait_nodes(lambda current: True, 4, "kembali", settle=0.2)
            continue
        if favorites_for(nodes, ewallet):
            log("Membuka tujuan baru...")
            tap(new_destination(nodes))
            return wait_nodes(lambda current: list_matches(current, ewallet), 8, label, settle=0.45)
        if on_home(nodes) or find_desc(nodes, choice) is not None:
            return open_destination_list(nodes, ewallet)
        adb("shell", "input keyevent KEYCODE_BACK", check=False)
        nodes = wait_nodes(lambda current: True, 4, "kembali", settle=0.35)
        if not looks_like_flip(nodes):
            nodes = cold_start()
            continue
    if not (on_home(nodes) or find_desc(nodes, choice) is not None or list_matches(nodes, ewallet)):
        nodes = cold_start()
    return open_destination_list(nodes, ewallet)


def lookup_account_name(bank: str, account: str) -> str:
    bank = bank.strip()
    account = account.strip()
    if not norm(bank):
        raise AccountRejected("Bank wajib diisi.", "unsupported_bank")
    if not account.isdigit():
        raise AccountRejected("Nomor rekening harus berupa angka.", "invalid_account")

    nodes = prepare_list(is_ewallet(bank))
    nodes = select_bank(bank, nodes)
    nodes = enter_account(account, nodes)
    return read_owner_name(nodes)


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Cek nama pemilik rekening di aplikasi Flip.")
    parser.add_argument("bank_arg", nargs="?", help="Kode atau nama bank di Flip, contoh: bca")
    parser.add_argument("account_arg", nargs="?", help="Nomor rekening")
    parser.add_argument("--bank", help="Kode atau nama bank di Flip, contoh: bca")
    parser.add_argument("--account", help="Nomor rekening")
    parser.add_argument("--serial", help="Serial HP dari `adb devices`; wajib kalau ada lebih dari satu HP")
    parser.add_argument("--json", action="store_true", help="Cetak hasil sebagai satu baris JSON")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="Cek HP dan Flip siap dipakai, tanpa inquiry")
    mode.add_argument("--list-banks", action="store_true", help="Cetak kode dan nama bank di daftar Flip")
    args = parser.parse_args(argv)
    args.bank = args.bank or args.bank_arg
    args.account = args.account or args.account_arg
    if not (args.check or args.list_banks) and (not args.bank or not args.account):
        parser.error("isi bank dan nomor rekening, contoh: py lookup.py bca 1234567890")
    return args


def run(args: argparse.Namespace) -> dict:
    select_device(args.serial)
    restore = keep_screen_on()
    try:
        if args.check:
            check_ready()
            return {"status": "ready"}
        if args.list_banks:
            return {"status": "done", "banks": [{"code": code, "label": label} for code, label in list_banks()]}
        return {"status": "done", "owner_name": lookup_account_name(args.bank, args.account)}
    finally:
        adb("shell", "rm", "-f", DUMP_REMOTE, check=False)
        if restore is not None:
            adb("shell", "settings", "put", "global", "stay_on_while_plugged_in", restore, check=False)


def print_result(args: argparse.Namespace, result: dict) -> None:
    if args.json:
        print(json.dumps(result))
    elif "banks" in result:
        for bank in result["banks"]:
            print(f"{bank['code']}\t{bank['label']}")
    elif "owner_name" in result:
        print(result["owner_name"])
    else:
        print("Siap")


def main(argv: list[str] | None = None) -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    args = parse_args(sys.argv[1:] if argv is None else argv)
    try:
        print_result(args, run(args))
        return 0
    except AccountLookupError as error:
        rejected = isinstance(error, AccountRejected)
        print(f"Gagal: {error}", file=sys.stderr)
        if args.json:
            print(json.dumps({"status": "account_error" if rejected else "device_error", "error_code": error.code}))
        return EXIT_ACCOUNT_ERROR if rejected else EXIT_DEVICE_ERROR


if __name__ == "__main__":
    raise SystemExit(main())

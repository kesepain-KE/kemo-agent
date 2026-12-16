"""Local, mutually authenticated PTY control. Never unpickle a client payload."""
from __future__ import annotations

import json
from multiprocessing import AuthenticationError
from multiprocessing.connection import Client, Listener
import os
import secrets
import threading
import time
from typing import Any, Callable

_FAMILY = "AF_PIPE" if os.name == "nt" else "AF_UNIX"
_MAX_MESSAGE = 64 * 1024


def terminal_size(cols: int | None, rows: int | None) -> dict[str, int]:
    if type(cols) is not int or type(rows) is not int or not (10 <= cols <= 400 and 2 <= rows <= 150):
        raise ValueError("终端尺寸需要 cols=10..400、rows=2..150")
    return {"cols": cols, "rows": rows}


def terminal_request(action: str, sequence: int | None, stdin: str, cols: int | None,
                     rows: int | None) -> dict[str, Any]:
    if type(sequence) is not int or sequence < 1:
        raise ValueError("请先 read，再传回最新的 next_sequence 作为 sequence")
    if action == "write":
        if not isinstance(stdin, str) or not 0 < len(stdin.encode("utf-8")) <= 8192:
            raise ValueError("write 必须提供 1..8192 字节的 UTF-8 stdin")
        return {"action": action, "sequence": sequence, "stdin": stdin}
    if action != "resize":
        raise ValueError("终端控制只接受 write/resize")
    return {"action": action, "sequence": sequence, **terminal_size(cols, rows)}


def send_terminal_control(record: dict, request: dict) -> dict:
    if record.get("status") != "running" or not record.get("_terminal_control"):
        raise ValueError("终端未运行，请先核对作业状态")
    address, key = record["_terminal_control"]
    if os.name == "nt" and not address.startswith("\\\\.\\pipe\\pyc-"):
        raise ValueError("终端控制地址无效")
    try:
        with Client(address, family=_FAMILY, authkey=bytes.fromhex(key)) as conn:
            conn.send_bytes(json.dumps(request, ensure_ascii=False).encode())
            if not conn.poll(3):
                raise TimeoutError
            return json.loads(conn.recv_bytes(1024))
    except (OSError, EOFError, ValueError, AuthenticationError) as exc:
        raise ValueError("无法确认终端操作结果，请 read 核对；不要换序号盲目重发") from exc


class TerminalControl:
    def __init__(self, process, current: Callable[[], dict], commit: Callable[[dict], None]):
        self.process = process
        self.current = current
        self.commit = commit
        key = secrets.token_bytes(32)
        self.listener = Listener(family=_FAMILY, authkey=key)
        self.endpoint = [self.listener.address, key.hex()]
        self.closed = threading.Event()

    def start(self):
        threading.Thread(target=self._serve, daemon=True).start()

    def close(self):
        self.closed.set()
        self.listener.close()

    def _serve(self):
        while not self.closed.is_set():
            try:
                with self.listener.accept() as conn:
                    if not conn.poll(2):
                        continue
                    payload = json.loads(conn.recv_bytes(_MAX_MESSAGE))
                    if not isinstance(payload, dict):
                        continue
                    request = terminal_request(payload.get("action", ""), payload.get("sequence"),
                                               payload.get("stdin", ""), payload.get("cols"), payload.get("rows"))
                    conn.send_bytes(json.dumps(self._apply(request)).encode())
            except (AuthenticationError, EOFError, OSError, ValueError, RecursionError):
                continue

    def _apply(self, request):
        record = self.current()
        sequence = record["next_sequence"]
        if (self.closed.is_set() or record["status"] != "running" or record.get("cancel_requested")
                or (record.get("deadline_at") is not None and time.time() >= record["deadline_at"])
                or self.process.poll() is not None):
            return {"ok": False, "output": "终端已停止或正在关闭"}
        if request["sequence"] != sequence:
            return {"ok": False, "output": "操作序号过期或跳号，未执行；请重新 read 核对"}
        # One writer per job. Consume before I/O: partial writes and lost replies
        # must not allow the same input to be executed a second time.
        self.commit({"next_sequence": sequence + 1})
        if request["action"] == "resize":
            self.process.resize(request["cols"], request["rows"])
            self.commit({"cols": request["cols"], "rows": request["rows"]})
        else:
            data = request["stdin"].encode("utf-8")
            while data:
                written = self.process.stdin.write(data)
                if not written:
                    raise OSError("终端输入已关闭")
                data = data[written:]
        return {"ok": True, "output": "终端操作已发送，请用 read 检查程序响应"}

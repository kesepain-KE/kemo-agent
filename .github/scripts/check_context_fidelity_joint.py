"""Real Agent -> loopback Gateway -> deterministic upstream; no paid APIs."""
import argparse
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from urllib.parse import urlsplit

from run.engine import iter_request_events
from tests.core.test_automatic_chat_runtime import workspace


def run(gateway, scratch, stream, empty_first):
    fixture = Path(__file__).with_name("context_fidelity_gateway_fixture.py")
    gateway_data = scratch / "gateway"
    gateway_data.mkdir(mode=0o700)
    env = {**os.environ, "PYTHONPATH": str(gateway), "KEMO_FIXTURE_EMPTY_FIRST": "1" if empty_first else "0"}
    owner = subprocess.Popen([sys.executable, str(fixture), str(gateway_data)], cwd=gateway,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env, text=True)
    try:
        target = None
        for _ in range(200):
            if owner.poll() is not None:
                raise RuntimeError(owner.stdout.read())
            try:
                target = json.loads((gateway_data / "ready.json").read_text())
                host = urlsplit(target["url"])
                with socket.create_connection((host.hostname, host.port), timeout=.2):
                    break
            except (OSError, ValueError):
                time.sleep(.1)
        else:
            raise RuntimeError("Offline Gateway did not start")
        root = scratch / "agent"
        model = "deepseek-fixture"
        config = workspace(root, model, stream)
        config["provider"].update({"type": "kemo", "base_url": target["url"], "api_key": target["token"],
                                   "kemo_context_fidelity": True, "reasoning_enabled": True})
        config["provider_security"] = {"allowed_hosts": ["127.0.0.1"], "allow_private_network": True}
        for path in (root / "config/global_config.yaml", root / "users/alice/user_config.yaml"):
            path.write_text(json.dumps(config), encoding="utf-8")
        events = list(iter_request_events({"user": "alice", "source": "web",
                                          "session_id": "context-fidelity-joint",
                                          "prompt": "Echo A and echo B independently"}, root=root))
        receipts = {evt.metadata.get("original_call", {}).get("arguments", {}).get("value")
                    for evt in events if evt.type == "tool_call_result"}
        receipts.discard(None)
        if receipts != {"A", "B"} or events[-1].type != "done" or events[-1].metadata.get("status") != "completed":
            code = (events[-1].error or {}).get("code", "not-completed")
            raise AssertionError(f"stream={stream}: independent receipts {receipts}, run error={code}, signals={[(e.type, e.error) for e in events if e.error]}")
        assert (gateway_data / "request-count.txt").read_text() == "3", "not exactly three upstream requests"
        print(f"stream={stream}, explicit-empty-first={empty_first}: Agent executed A and B, three native requests preserved reasoning and IDs")
    finally:
        owner.terminate()
        try:
            owner.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            owner.kill()
            owner.communicate(timeout=5)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--gateway", type=Path, required=True)
    args = p.parse_args()
    for stream in (False, True):
        for empty_first in (False, True):
            with TemporaryDirectory() as path:
                run(args.gateway.resolve(), Path(path), stream, empty_first)

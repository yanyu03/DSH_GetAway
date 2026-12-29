#!/usr/bin/env python3
"""
EasyToPlay Live Showcase: RuntimeFeel + 3-Header/8-Slot Serialized Command Frame + PostLifeSpan (2->8).
Run against a live gateway (default http://127.0.0.1:8799) or pass URL as argv[1].
"""
from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request

BASE = (sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8799").rstrip("/")


def call(method: str, path: str, body: dict | None = None, extra_headers: dict | None = None) -> tuple[int, dict]:
    headers = {"Content-Type": "application/json"}
    if extra_headers:
        headers.update(extra_headers)
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def main() -> None:
    print(f"=== Aegis EasyToPlay Demo ({BASE}) ===")
    sc, feel = call("GET", "/gw/feel")
    assert sc == 200 and feel.get("ok"), (sc, feel)
    host = feel["host"]
    shell_kind = feel["shell"]["kind"]
    print(f"[1] RuntimeFeel OK: {host['system']} {host['release']} ({host['machine']}) | shell={shell_kind}")

    sid = "easy-demo"
    cmd_head = "python" if host["system"] == "Windows" else "python3"
    frame = {
        "session_id": sid,
        "fields": {
            "os_system": host["system"],
            "os_version": host["release"],
            "terminal": shell_kind,
            "slot_1": cmd_head,
            "slot_2": "--version",
            "slot_3": "NULL",
            "slot_4": "NULL",
            "slot_5": "NULL",
            "slot_6": "NULL",
            "slot_7": "NULL",
            "slot_8": "NULL",
        },
    }

    c1, r1 = call("POST", "/gw/cmd/prepare", frame)
    c2, r2 = call("POST", "/gw/cmd/prepare", frame)
    c3, r3 = call("POST", "/gw/cmd/prepare", frame)
    print(f"[2] PostLifeSpan cold-start (2/8): req1={c1}, req2={c2}, req3={c3} ({r3.get('code')})")
    assert c1 == 200 and c2 == 200 and c3 == 429

    e1, er1 = call("POST", "/gw/cmd/send", {}, {"X-GW-Ticket": r1["ticket"]})
    e2, er2 = call("POST", "/gw/cmd/send", {}, {"X-GW-Ticket": r2["ticket"]})
    print(f"[3] Reclaim & slow-start promote: exec1={e1} ({er1.get('stdout','').strip()}), new_quota={er2['lifespan']['granted_concurrency']}/8")
    assert e1 == 200 and e2 == 200 and er2["lifespan"]["granted_concurrency"] == 4

    rc, rr = call("POST", "/gw/cmd/send", {}, {"X-GW-Ticket": r1["ticket"]})
    mc, mr = call("POST", "/gw/cmd/send", {})
    fc, fr = call("POST", "/gw/cmd/send", {"cmd": f"{cmd_head} --version"})
    print(f"[4] Taxonomy check: replay={rc}({rr.get('code')}) | missing={mc}({mr.get('code')}) | raw_cmd={fc}({fr.get('code')})")
    assert rc == 422 and mc == 401 and fc == 403
    print("=== ALL EASY-TO-PLAY CHECKS PASSED ===")


if __name__ == "__main__":
    main()

"""Bounded read-only X recovery preflight; no posting or shared-state writes."""
from __future__ import annotations
import json
from pathlib import Path
import requests
from scripts import publish_x

OUTPUT = Path("x-recovery-preflight.json")
START = "2026-12-01T00:00:00Z"
MAX_PAGES = 3


def run(*, session=requests, auth=None):
    auth = publish_x.oauth() if auth is None else auth
    report = {"status": "HOLD", "read_only": True, "requests": 0,
              "scan_start": START, "posts": [], "complete": False,
              "max_read_cost_usd": 1.51, "balance_basis": "user confirmed USD 25"}

    def get(url, params=None):
        report["requests"] += 1
        response = session.get(url, auth=auth, params=params, timeout=30,
                               allow_redirects=False)
        if response.status_code != 200:
            report["http_status"] = response.status_code
            raise ValueError(f"X read-only preflight HTTP {response.status_code}")
        payload = response.json()
        if not isinstance(payload, dict) or payload.get("errors"):
            raise ValueError("X response malformed or partial")
        return payload

    try:
        me = get(publish_x.ME_URL).get("data")
        if not isinstance(me, dict) or not str(me.get("id", "")).isdigit():
            raise ValueError("X identity missing")
        user_id = str(me["id"])
        report["identity"] = {k: me.get(k) for k in ("id", "username", "name")}
        seen = set()
        token = None
        for _ in range(MAX_PAGES):
            params = {"max_results": 100, "start_time": START,
                      "tweet.fields": "created_at,entities"}
            if token:
                params["pagination_token"] = token
            payload = get(f"https://api.x.com/2/users/{user_id}/tweets", params)
            rows, meta = payload.get("data", []), payload.get("meta")
            if not isinstance(rows, list) or not isinstance(meta, dict):
                raise ValueError("X history data or pagination missing")
            if len(rows) > 100 or meta.get("result_count") != len(rows):
                raise ValueError("X history count inconsistent")
            for row in rows:
                if not isinstance(row, dict) or not str(row.get("id", "")).isdigit() or not row.get("created_at"):
                    raise ValueError("X history row incomplete")
                report["posts"].append(row)
            token = meta.get("next_token")
            if not token:
                report.update(status="PASS", complete=True)
                break
            if not isinstance(token, str) or token in seen:
                raise ValueError("X pagination token invalid or repeated")
            seen.add(token)
        else:
            raise ValueError("X history exceeds bounded three-page preflight; HOLD")
    except (requests.RequestException, ValueError, TypeError) as exc:
        report["error"] = type(exc).__name__
        report["status"] = "HOLD"
    return report


def main():
    report = run()
    OUTPUT.write_text(json.dumps(report, ensure_ascii=False, indent=2)+"\n", encoding="utf-8")
    print(json.dumps({k: report[k] for k in ("status", "requests", "complete")}))
    return 0 if report["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())

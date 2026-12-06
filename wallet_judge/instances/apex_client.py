"""HTTP client for one Apex Trader instance. Read endpoints and the one write Wallet Finder uses.

Every method hits an endpoint verified in the Apex 2.0 checkout on 2026-12-06 (dashboard.py):
  GET  /health                         GET  /api/status            GET  /api/auto-roster
  GET  /api/roster-prune?dry_run=true  GET  /api/wallets           GET  /api/blocklist
  GET  /api/wallet-eligibility         POST /api/roster-follow {addr, action: add|remove, token?}

The transport is injectable so every code path is testable without a network. There is NO dry-run
on the Apex side of roster-follow: Wallet Finder's dry run means this client is never asked to POST.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable, Optional

# (method, url, json_body_or_None, timeout_s) -> (http_status, decoded_json)
Transport = Callable[[str, str, Optional[dict], float], tuple[int, object]]


class ApexError(Exception):
    """A refused, failed or unreachable Apex call. `status` is the HTTP status, 0 when no response."""

    def __init__(self, status: int, message: str, body: object = None):
        super().__init__(f"HTTP {status}: {message}" if status else message)
        self.status, self.message, self.body = status, message, body


def _urllib_transport(method: str, url: str, body: Optional[dict], timeout_s: float) -> tuple[int, object]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json"} if data else {})
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw) if raw else None
        except ValueError:
            return e.code, raw.decode(errors="replace")


class ApexClient:
    def __init__(self, base_url: str, token: Optional[str] = None, transport: Optional[Transport] = None,
                 timeout_s: float = 10.0):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.transport = transport or _urllib_transport
        self.timeout_s = timeout_s

    # ---- plumbing ----------------------------------------------------------------------------
    def _call(self, method: str, path: str, body: Optional[dict] = None, params: Optional[dict] = None):
        url = self.base_url + path + (("?" + urllib.parse.urlencode(params)) if params else "")
        try:
            status, data = self.transport(method, url, body, self.timeout_s)
        except ApexError:
            raise
        except Exception as e:  # noqa: BLE001 - unreachable / timeout / bad JSON all mean "no usable answer"
            raise ApexError(0, f"{type(e).__name__}: {e}") from e
        if status >= 400:
            msg = data.get("error") if isinstance(data, dict) and data.get("error") else str(data)[:200]
            raise ApexError(status, str(msg), data)
        return data

    # ---- reads -------------------------------------------------------------------------------
    def health(self) -> dict:
        return self._call("GET", "/health") or {}

    def status(self) -> dict:
        return self._call("GET", "/api/status") or {}

    def auto_roster(self) -> dict:
        return self._call("GET", "/api/auto-roster") or {}

    def roster_prune_preview(self) -> dict:
        """Evaluates what the pruner would remove WITHOUT acting (dashboard.py: `?dry_run=true`)."""
        return self._call("GET", "/api/roster-prune", params={"dry_run": "true"}) or {}

    def roster(self) -> list[str]:
        """Addresses this instance currently follows (/api/wallets rows carry `wallet`)."""
        rows = self._call("GET", "/api/wallets") or []
        return sorted({str(r.get("wallet", "")).lower() for r in rows if isinstance(r, dict) and r.get("wallet")})

    def blocklist(self) -> list[dict]:
        doc = self._call("GET", "/api/blocklist") or {}
        out = []
        for e in doc.get("wallets", []) or []:
            if isinstance(e, dict) and e.get("wallet"):
                out.append({"wallet": str(e["wallet"]).lower(), "reason": e.get("reason")})
            elif isinstance(e, str):
                out.append({"wallet": e.lower(), "reason": None})
        return out

    def eligibility(self, wallet: str, deep: bool = False) -> dict:
        return self._call("GET", "/api/wallet-eligibility", params={"wallet": wallet, "deep": str(deep).lower()}) or {}

    # ---- the one write -----------------------------------------------------------------------
    def roster_follow(self, addr: str, action: str) -> dict:
        """POST /api/roster-follow. `action` is add or remove. Raises ApexError on 403 (unauthorised),
        409 (add refused by a roster invariant) or any other failure; the caller records the outcome."""
        if action not in ("add", "remove"):
            raise ValueError("action must be 'add' or 'remove'")
        body = {"addr": addr, "action": action}
        if self.token:
            body["token"] = self.token
        return self._call("POST", "/api/roster-follow", body=body) or {}

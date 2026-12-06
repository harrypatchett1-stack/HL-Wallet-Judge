"""An in-memory Apex instance behind the ApexClient transport. Records every call so tests can prove
what left Wallet Finder (and, crucially, what did not)."""
from __future__ import annotations

import urllib.parse


class FakeApex:
    def __init__(self, paper_trade=True, auto_authorised=False, roster=(), blocklist=(), identity=None,
                 healthy=True, follow_status=200, follow_body=None, expose_paper=True, expose_identity=True,
                 auto_roster_readable=True):
        self.paper_trade, self.auto_authorised = paper_trade, auto_authorised
        self.roster, self.blocklist = [w.lower() for w in roster], [dict(b) for b in blocklist]
        self.identity = identity or {"root": "/srv/apex-a", "port": "8053", "title": "Apex A"}
        self.healthy, self.follow_status, self.follow_body = healthy, follow_status, follow_body
        self.expose_paper, self.expose_identity, self.auto_roster_readable = expose_paper, expose_identity, auto_roster_readable
        self.calls: list[tuple[str, str, dict | None]] = []

    @property
    def posts(self):
        return [c for c in self.calls if c[0] == "POST"]

    def transport(self, method, url, body, timeout):
        u = urllib.parse.urlsplit(url)
        path, q = u.path, dict(urllib.parse.parse_qsl(u.query))
        self.calls.append((method, path, body))
        if not self.healthy:
            raise ConnectionError("connection refused")
        if method == "GET":
            if path == "/health":
                return 200, {"ok": True}
            if path == "/api/status":
                st = {"equity_usd": 12_345.0, "realised_usd": 100.0, "committed_usd": 4_000.0, "open_positions": 2}
                if self.expose_paper:
                    st["paper_trade"] = self.paper_trade
                if self.expose_identity:
                    st["instance"] = dict(self.identity)
                return 200, st
            if path == "/api/auto-roster":
                return (200, {"authorised": self.auto_authorised}) if self.auto_roster_readable else (500, {"error": "boom"})
            if path == "/api/roster-prune":
                assert q.get("dry_run") == "true", "pruner must only be previewed"
                return 200, {"enabled": True, "would_prune": []}
            if path == "/api/wallets":
                return 200, [{"wallet": w, "equity": 1.0} for w in self.roster]
            if path == "/api/blocklist":
                return 200, {"count": len(self.blocklist), "wallets": list(self.blocklist)}
            if path == "/api/wallet-eligibility":
                return 200, {"wallet": q.get("wallet"), "eligible": True}
            return 404, {"error": "no such route"}
        if method == "POST" and path == "/api/roster-follow":
            if self.follow_status != 200:
                return self.follow_status, self.follow_body or {"ok": False, "error": f"refused ({self.follow_status})"}
            addr, action = body["addr"].lower(), body["action"]
            if action == "add" and addr not in self.roster:
                self.roster.append(addr)
            if action == "remove":
                self.roster = [w for w in self.roster if w != addr]
                self.blocklist.append({"wallet": addr, "reason": "operator: unfollowed"})
            return 200, self.follow_body or {"ok": True, "addr": addr, "action": action, "roster": "added" if action == "add" else "pruned"}
        return 404, {"error": "no such route"}

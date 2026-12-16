"""v0.5.0 — short-lived pre-authorized download links (file_url tickets).

Covers: the in-process ticket store (issue/get/revoke/expiry/sweep), file_url
issuing tokenized URLs bound to (doc_id, subject), and the /file route serving
them with NO MCP token while re-checking the v0.4.0 download hierarchy at
CLICK time — folder master switch, profile text-only grant, and profile
revocation must all bite links that are already out.
"""
import asyncio
import json
import os
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, urlsplit

from librarian import access, mcp_http
from librarian.access import CURRENT, ORIGIN, TICKETS
from librarian.config import (Config, Profile, add_profile, add_root,
                              set_profile_enabled, set_profile_files,
                              set_root_files, set_server_value)
from librarian.db import init_db

# Config.load() prefers the LIBRARIAN_DATA env var over its argument — set it
# explicitly and restore it always (same discipline as the other test files).
_ORIG_LD = os.environ.get("LIBRARIAN_DATA")


def _mk_env(tmp: Path, root_names=("A", "B")) -> Config:
    os.environ["LIBRARIAN_DATA"] = str(tmp / "data")
    (tmp / "data").mkdir(parents=True, exist_ok=True)
    (tmp / "data" / "config.toml").write_text(Config.template())
    cfg = Config.load(tmp / "data")
    for n in root_names:
        d = tmp / "libs" / n
        d.mkdir(parents=True, exist_ok=True)
        add_root(cfg, str(d), n)
        cfg = Config.load(tmp / "data")
    return cfg


async def _echo_app(scope, receive, send):
    await send({"type": "http.response.start", "status": 200,
                "headers": [(b"content-type", b"text/plain")]})
    await send({"type": "http.response.body", "body": b"passthrough"})


def _scope(path: str, query: bytes = b"", tok: str = ""):
    headers = []
    if tok:
        headers = [(b"authorization", f"Bearer {tok}".encode())]
    return {"type": "http", "method": "GET", "path": path,
            "query_string": query, "headers": headers,
            "raw_path": path.encode()}


async def _call(app, scope):
    out = {"status": None, "body": b""}
    state = {"n": 0}

    async def receive():
        # first: an empty request body; after that block forever, like a real
        # server whose socket stays open (FileResponse listens for disconnect)
        state["n"] += 1
        if state["n"] == 1:
            return {"type": "http.request", "body": b"", "more_body": False}
        await asyncio.Event().wait()
        return {"type": "http.disconnect"}

    async def send(msg):
        if msg["type"] == "http.response.start":
            out["status"] = msg["status"]
        elif msg["type"] == "http.response.body":
            out["body"] += msg.get("body", b"")

    await app(scope, receive, send)
    return out


class _TicketStoreTests(unittest.TestCase):
    def test_issue_get_revoke(self):
        s = access._TicketStore(ttl=900)
        tok, exp = s.issue(7, "admin")
        self.assertEqual(len(tok), 43)               # 256-bit urlsafe b64
        self.assertGreaterEqual(exp, int(time.time()) + 890)
        self.assertEqual(s.get(tok), (7, "admin", exp))
        self.assertIsNone(s.get("nope"))
        self.assertIsNone(s.get(""))
        s.revoke(tok)
        self.assertIsNone(s.get(tok))
        # tokens are random: two issues for the same doc never collide
        self.assertNotEqual(s.issue(1, "admin")[0], s.issue(1, "admin")[0])

    def test_sweep_drops_expired(self):
        s = access._TicketStore(ttl=0)
        s.issue(1, "admin")
        time.sleep(1.1)
        s._sweep(time.monotonic() + 120)   # force the sweep window open
        self.assertEqual(len(s), 0)


class _TicketRouteTests(unittest.TestCase):
    """The real gate+route wrapper: ticket links click open with no token,
    and the download policy is re-checked at click time."""

    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.cfg = _mk_env(self.dir)
        db = init_db(self.cfg.db_path, 4)
        for i, (root, name) in enumerate((("A", "a.txt"), ("B", "b.txt")), 1):
            p = self.dir / "libs" / root / name
            p.write_text(f"content of {name} for ticket tests")
            db.execute("INSERT INTO docs(id,path,root,folder,kind,title,ext,size,mtime,chars)"
                       " VALUES(?,?,?,?,?,?,?,?,?,?)",
                       (i, str(p), root, "/", "text", name, "txt",
                        p.stat().st_size, 0, 30))
        db.commit()
        db.close()
        set_server_value(self.cfg, "mcp_token", "big-master")
        self._rebuild()

    def tearDown(self):
        if _ORIG_LD is None:
            os.environ.pop("LIBRARIAN_DATA", None)
        else:
            os.environ["LIBRARIAN_DATA"] = _ORIG_LD

    def _rebuild(self):
        self.resolver = access.Resolver(self.dir / "data")
        self.app = mcp_http._gate(_echo_app, self.resolver, self.dir / "data")

    def _get(self, path, query=b"", tok=""):
        return asyncio.run(_call(self.app, _scope(path, query, tok)))

    def _ticket(self, doc_id, subject):
        tok, _ = TICKETS.issue(doc_id, subject)
        return f"t={tok}".encode()

    def test_admin_ticket_clicks_open_without_token(self):
        r = self._get("/file/1", self._ticket(1, "admin"))
        self.assertEqual(r["status"], 200)
        self.assertIn(b"content of a.txt", r["body"])

    def test_bad_tickets(self):
        good = self._ticket(1, "admin")
        r = self._get("/file/1", b"t=garbage")           # unknown token
        self.assertEqual(r["status"], 401)
        r = self._get("/file/2", good)                   # ticket for another doc
        self.assertEqual(r["status"], 401)
        # expired entry -> 410 with a useful body
        dead, _ = TICKETS.issue(1, "admin")
        ent = TICKETS.get(dead)
        TICKETS._d[dead] = (ent[0], ent[1], int(time.time()) - 5)
        r = self._get("/file/1", f"t={dead}".encode())
        self.assertEqual(r["status"], 410)
        self.assertIn(b"expired", r["body"])

    def test_profile_ticket_and_click_time_policy(self):
        cfg = Config.load(self.dir / "data")
        add_profile(cfg, "dl", ["A"])
        set_profile_files(Config.load(self.dir / "data"), "dl", True)
        self._rebuild()
        # issued for the profile: the click works while the grant stands
        q = self._ticket(1, "dl")
        r = self._get("/file/1", q)
        self.assertEqual(r["status"], 200)
        self.assertIn(b"content of a.txt", r["body"])
        # folder master switch flipped AFTER issuance -> the click now 403s
        set_root_files(Config.load(self.dir / "data"), "A", False)
        r = self._get("/file/1", q)
        self.assertEqual(r["status"], 403)
        self.assertIn(b"switched off", r["body"])
        # ...and the same link works again once the switch is back
        set_root_files(Config.load(self.dir / "data"), "A", True)
        r = self._get("/file/1", q)
        self.assertEqual(r["status"], 200)
        # profile disabled after issuance -> its links die (401)
        set_profile_enabled(Config.load(self.dir / "data"), "dl", False)
        self._rebuild()
        r = self._get("/file/1", q)
        self.assertEqual(r["status"], 401)
        # bare-token route unchanged (regression)
        r = self._get("/file/1", tok="big-master")
        self.assertEqual(r["status"], 200)
        r = self._get("/file/1")
        self.assertEqual(r["status"], 401)

    def test_handmade_tickets_still_obey_policy(self):
        # an admin-subject ticket overrides a folder master block, exactly
        # like the token route does
        set_root_files(Config.load(self.dir / "data"), "A", False)
        r = self._get("/file/1", self._ticket(1, "admin"))
        self.assertEqual(r["status"], 200)
        set_root_files(Config.load(self.dir / "data"), "A", True)
        # a text-only profile's ticket 403s at click time even though the
        # ticket itself was hand-made valid
        cfg = Config.load(self.dir / "data")
        add_profile(cfg, "to", ["A"])                    # default files=False
        self._rebuild()
        r = self._get("/file/1", self._ticket(1, "to"))
        self.assertEqual(r["status"], 403)
        self.assertIn(b"text-only", r["body"])


class _FileUrlTicketToolTests(unittest.TestCase):
    """file_url itself: issues tickets bound to (doc, subject), refuses by
    policy first, and leaves the stdio path untouched."""

    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.cfg = _mk_env(self.dir)
        db = init_db(self.cfg.db_path, 4)
        p = self.dir / "libs" / "A" / "a.txt"
        p.write_text("hello ticket")
        db.execute("INSERT INTO docs(id,path,root,folder,kind,title,ext,size,mtime)"
                   " VALUES(?,?,?,?,?,?,?,?,?)",
                   (1, str(p), "A", "/", "text", "a.txt", "txt", 12, 0))
        db.commit()
        db.close()
        from librarian import mcp_server
        from librarian.db import connect
        self.srv = mcp_server
        mcp_server._cfg = self.cfg
        mcp_server._tls.db = connect(self.cfg.db_path, read_only=True)
        self._saved_ld = os.environ.get("LIBRARIAN_DATA")
        os.environ["LIBRARIAN_DATA"] = str(self.dir / "data")

    def tearDown(self):
        if self._saved_ld is None:
            os.environ.pop("LIBRARIAN_DATA", None)
        else:
            os.environ["LIBRARIAN_DATA"] = self._saved_ld

    def _url_ticket(self, url):
        q = parse_qs(urlsplit(url).query)
        return TICKETS.get(q["t"][0])

    def test_issue_and_subject_binding(self):
        # admin caller: ticket bound to (doc 1, "admin")
        t1 = CURRENT.set(None)
        t2 = ORIGIN.set("http://box:8770")
        try:
            r = json.loads(self.srv.file_url(1))
            self.assertTrue(r["url"].startswith("http://box:8770/file/1?t="))
            self.assertGreaterEqual(r["expires_in"], 890)
            ent = self._url_ticket(r["url"])
            self.assertEqual((ent[0], ent[1]), (1, "admin"))
        finally:
            CURRENT.reset(t1); ORIGIN.reset(t2)
        # profile caller: the ticket subject is the profile NAME
        t1 = CURRENT.set(Profile(name="f", token_hash="", roots=["A"], files=True))
        t2 = ORIGIN.set("http://box:8770")
        try:
            r = json.loads(self.srv.file_url(1))
            ent = self._url_ticket(r["url"])
            self.assertEqual((ent[0], ent[1]), (1, "f"))
        finally:
            CURRENT.reset(t1); ORIGIN.reset(t2)
        # text-only profile: policy refusal BEFORE any ticket exists
        before = len(TICKETS)
        t1 = CURRENT.set(Profile(name="t", token_hash="", roots=["A"], files=False))
        t2 = ORIGIN.set("http://box:8770")
        try:
            r = json.loads(self.srv.file_url(1))
            self.assertIn("text-only", r["error"])
            self.assertEqual(len(TICKETS), before)
        finally:
            CURRENT.reset(t1); ORIGIN.reset(t2)

    def test_stdio_unchanged(self):
        t1 = CURRENT.set(None)
        t2 = ORIGIN.set(None)
        try:
            before = len(TICKETS)
            r = json.loads(self.srv.file_url(1))
            self.assertIsNone(r["url"])
            self.assertIn("path_on_server", r)
            self.assertEqual(len(TICKETS), before)   # stdio issues no ticket
        finally:
            CURRENT.reset(t1); ORIGIN.reset(t2)


if __name__ == "__main__":
    unittest.main()
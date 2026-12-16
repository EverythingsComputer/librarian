"""MCP stdio server: exposes the librarian tools to any MCP client
(Hermes Agent, LMStudio, Claude Desktop, ...).

Run:  <venv>/bin/python -m librarian.mcp_server
Optional env: LIBRARIAN_DATA=/path/to/data (same as CLI).
"""
from __future__ import annotations

import json
import threading
from pathlib import Path

try:  # mcp >= 2
    from mcp.server.mcpserver import MCPServer as _Server
except ImportError:  # mcp 1.x
    from mcp.server.fastmcp import FastMCP as _Server

from .config import Config
from .db import connect
from .embed import Embedder
from . import search as S

mcp = _Server(
    "librarian",
    instructions="""\
Librarian: search a private document library (PDF/PPTX/DOCX/TXT/MSG).
Workflow for thorough answers:
1. library() once to see what's there, or go straight to coverage(query) — it lists
   EVERY document touching a topic with exact occurrence counts (the 'all needles' view).
2. search()/multi_search() to pull best passages; multi_search takes several rephrasings
   of the same question in one call — use it when the user's wording may not match the
   documents' wording (acronyms, synonyms, foreign terms).
3. read_doc(doc_id) to read whole documents (page-range with 'label_contains') and
   doc_card(doc_id) for a doc's summary/outline before committing to a full read.
4. related(doc_id) to hop to neighboring documents; find_term for exact-phrase census.
5. need the actual file (not just text)? file_url(doc_id) gives a PRE-AUTHORIZED
   download URL for the original bytes — it opens directly in a browser and dies
   in ~15 minutes (re-issue after that); GET /file/<doc_id> with your token also
   works. Either way the admin's download policy applies (folder + profile).
Cite documents by title + doc_id + page/slide label.
Note: the user can switch individual library folders off (disable); switched-off
folders are automatically excluded from every result — if the user mentions a
folder that returns nothing, ask whether it is switched off.
If your access token is a SHARED PROFILE, you see only the library folders it
was granted: they are ALL the folders that exist *for you* — do not assume
anything else exists, and never conclude 'missing' from that view.
update_index() is the ONE mutating tool: it re-scans the server's own disks and
can drop rows for files that are gone (with mass-deletion guardrails). Call it
only when the user says files were added/changed/removed — never to "check"
something, and remember the server sees its disks, not yours.
""",
)

_cfg: Config | None = None
_embedder: Embedder | None = None
_embedder_lock = threading.Lock()
# mcp >= 2 dispatches sync tools onto anyio worker threads and the pool rotates,
# so a cached sqlite connection is only valid on the thread that created it
# ("SQLite objects created in a thread can only be used in that same thread").
# Give every thread its own read-only connection instead.
_tls = threading.local()


def cfg() -> Config:
    global _cfg
    if _cfg is None:
        _cfg = Config.load()
    return _cfg


def db():
    db = getattr(_tls, "db", None)
    if db is None:
        db = _tls.db = connect(cfg().db_path, read_only=True)
    return db


def embedder() -> Embedder:
    global _embedder
    if _embedder is None:
        with _embedder_lock:
            if _embedder is None:
                c = cfg()
                e = Embedder(c.embed_backend, c.embed_model, c.embed_base_url, c.embed_api_key)
                if c.embed_backend == "fastembed":
                    e._fast()
                else:
                    e.dims = len(e.embed_one("probe"))
                _embedder = e
    return _embedder


def _j(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, default=str)


def _excl() -> list[str] | None:
    """Library folders hidden from this request: the ones the user switched
    off, PLUS — when the credential is a shared-access PROFILE — every folder
    the profile was not granted. Re-reads config.toml each call so UI/CLI
    edits apply without a restart."""
    from .access import CURRENT, excluded_roots
    from .config import Config
    return excluded_roots(Config.load(cfg().data_dir), CURRENT.get())


def _profile() -> bool:
    from .access import CURRENT
    return CURRENT.get() is not None


def _doc_guard(doc_id: int) -> str | None:
    """For ID-based tools: a profile may only reach documents whose library
    folder it was granted. Admin sees everything except disabled folders."""
    from .access import CURRENT, doc_root, visible_root
    prof = CURRENT.get()
    if prof is None:
        return None
    root = doc_root(db(), doc_id)
    if root is False:
        return None                      # unknown id: the tool's own error path
    from .config import Config
    if not visible_root(Config.load(cfg().data_dir), prof, root):
        return _j({"error": "document not in your profile",
                   "note": "your token grants access to a fixed set of library "
                           "folders; this document lives outside them"})
    return None


INSTRUCTIONS_NOTE = "see server instructions"


@mcp.tool()
def status() -> str:
    """Index stats: doc/chunk counts, folders, last build time. The 'sync'
    field shows live progress while an index build runs (active, done/total,
    current file, seconds on it)."""
    from .config import Config
    from .export import export_progress_snapshot
    from .ingest import status as _status
    out = _status(Config.load(), exclude_roots=_excl())   # fresh + profile-scoped
    out["export"] = export_progress_snapshot()
    return _j(out)


@mcp.tool()
def library(folder: str | None = None, limit: int = 150) -> str:
    """Map of the library: folders with doc counts + doc cards (id/title/summary).
    Call once per session before broad questions. folder: filter by name fragment.
    With many docs the card list is capped (total_docs says the real size) —
    drill into one folder instead of raising limit."""
    return _j(S.library(db(), folder=folder, limit=limit, exclude_roots=_excl()))


@mcp.tool()
def search(query: str, k: int = 10, mode: str = "hybrid", folder: str | None = None) -> str:
    """Top passages for a query. mode: hybrid (default), lexical (exact words/BM25),
    semantic (meaning). folder: restrict to name fragment. Returns snippets with
    doc_id + page/slide label — cite those. Any wording is safe, including hyphenated
    model numbers (LT2-F, MMP-15). To read a hit's page: read_doc(doc_id,
    label_contains=<the hit's label>)."""
    return _j(S.search(db(), embedder(), query, k=k, mode=mode, folder=folder, exclude_roots=_excl()))


@mcp.tool()
def multi_search(queries: list[str], k: int = 12, folder: str | None = None) -> str:
    """Several phrasings of the SAME need in one call, results fused (chunks found by
    more phrasings rank first). Best tool when wording may differ from the documents:
    e.g. ['quarterly budget totals', 'Q3 spending limits', 'budget cap per team']."""
    return _j(S.multi_search(db(), embedder(), queries, k=k, folder=folder, exclude_roots=_excl()))


@mcp.tool()
def coverage(query: str, k_docs: int = 15) -> str:
    """THE 'ALL NEEDLES' TOOL. For a topic, returns EVERY document that touches it:
    exact term-occurrence counts across the whole library, best snippets per doc, and
    each doc's summary — not just the top passage. Use before answering questions like
    'what do my documents say about X'. Lexical census (no semantic drift, safe on huge
    libraries); for meaning-based recall use search. Broad recall: partial word matches
    inflate counts — judge docs by concept_chunks/concept_density, confirm with
    find_term, then read_doc the ones that matter."""
    return _j(S.coverage(db(), embedder(), query, k_docs=k_docs, exclude_roots=_excl()))


@mcp.tool()
def find_term(term: str) -> str:
    """Exact-phrase census: every document containing the phrase and occurrence counts.
    Good for standard numbers, codes, names, e.g. 'ISO 9001', 'error E-4012', 'SN-88213'."""
    return _j(S.find_term(db(), term, exclude_roots=_excl()))


@mcp.tool()
def doc_card(doc_id: int) -> str:
    """One document: metadata, summary, note (duplicates/video link), section outline."""
    deny = _doc_guard(doc_id)
    if deny:
        return deny
    return _j(S.doc_card(db(), doc_id))


@mcp.tool()
def read_doc(doc_id: int, label_contains: str | None = None, max_chars: int = 24000) -> str:
    """Read a document's text with [p.N]/[slide N] markers. Truncates at max_chars;
    when truncated, the output's last line tells you the NEXT label to request —
    call again with label_contains set to THAT (never re-read from the start).
    label_contains selects pages whose label matches ('p.24' matches 'p.24 (cont 1)');
    if nothing matches you get an error listing real labels — never put product names
    or body text in it, that is search()'s job."""
    deny = _doc_guard(doc_id)
    if deny:
        return deny
    return _j(S.read_doc(db(), doc_id, label_contains=label_contains, max_chars=max_chars))


@mcp.tool()
def related(doc_id: int, k: int = 8) -> str:
    """Documents nearest to this one in meaning — good for following a thread across files."""
    deny = _doc_guard(doc_id)
    if deny:
        return deny
    return _j(S.related(db(), embedder(), doc_id, k=k, exclude_roots=_excl()))


@mcp.tool()
def file_url(doc_id: int) -> str:
    """URL that serves this document's ORIGINAL file, byte for byte, from this
    same server. The URL is pre-authorized: open it directly (browser or plain
    GET, no token) and it works for ~15 minutes, then it must be re-issued; a
    server restart also kills outstanding links. Agents may instead GET
    /file/<doc_id> with their MCP access token (?token=*** or Authorization
    header). Subject to the admin's download policy: some folders and some
    profiles are restricted — an error here is policy, not a bug, and never
    retry-loop. On stdio transport no URL exists (local-only); then the note
    gives the on-disk path for the machine owner."""
    deny = _doc_guard(doc_id)
    if deny:
        return deny
    import os
    from .access import CURRENT, ORIGIN, doc_root, download_block
    from .config import Config
    root = doc_root(db(), doc_id)
    if root is False:
        return _j({"error": "no such document"})
    block = download_block(Config.load(cfg().data_dir), CURRENT.get(), root)
    if block:
        return _j({"error": block})
    row = db().execute("SELECT path, title FROM docs WHERE id=?", (doc_id,)).fetchone()
    path = row["path"]
    size = os.path.getsize(path) if os.path.isfile(path) else None
    origin = ORIGIN.get()
    if not origin:
        return _j({"url": None, "path_on_server": str(path),
                   "note": "stdio transport has no HTTP URL; this is the file's "
                           "path on the machine running the server"})
    import time as _t
    from .access import TICKETS, ticket_subject
    tok, exp = TICKETS.issue(doc_id, ticket_subject())
    return _j({"url": f"{origin}/file/{doc_id}?t={tok}",
               "name": os.path.basename(path),
               "bytes": size,
               "expires_in": exp - int(_t.time()),
               "how": "pre-authorized link: opens directly (browser or plain "
                      "GET), no token needed; dead at expiry or server restart "
                      "- re-issue after that. Agents: GET /file/<doc_id> with "
                      "your MCP token also works"})


@mcp.tool()
def update_index() -> str:
    """Scan library roots and index new/changed files (incremental). Use when
    the user says they just added or changed files. Files that failed earlier
    because an extraction tool was missing are retried automatically.
    It also drops index rows for files that are GONE — with guardrails: a root
    that scans as empty is treated as an offline mount (protected), and a mass
    deletion (>25% of the library) is BLOCKED, not executed. If you (the agent)
    are running on a DIFFERENT machine than this server, never call this to
    'check' something — the server sees its own disks, you see none.
    ADMIN ONLY: shared-access profiles cannot call this (and it is hidden
    from their tool list)."""
    if _profile():
        return ("error: update_index requires the admin token. Shared profiles "
                "are read-only; ask the library owner to run the sync.")
    from .config import Config
    from .ingest import SYNC_LOCK, GLOBAL_CANCEL, build_or_update
    if not SYNC_LOCK.acquire(blocking=False):
        return "a sync is already running; try again in a minute"
    GLOBAL_CANCEL.clear()
    try:
        rep: dict = {}
        build_or_update(Config.load(), report=rep, cancel=GLOBAL_CANCEL)   # fresh roots/ocr
        return ("added=%s changed=%s removed=%s blocked=%s cancelled=%s docs=%s chunks=%s seconds=%s textless=%s"
                % tuple(rep.get(k) for k in ("added", "changed", "removed", "prune_blocked",
                                             "cancelled", "docs", "chunks", "seconds", "textless")))
    except Exception as e:
        return f"update failed: {type(e).__name__}: {e}"
    finally:
        SYNC_LOCK.release()


if __name__ == "__main__":
    mcp.run(transport="stdio")

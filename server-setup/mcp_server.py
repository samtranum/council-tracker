"""
mcp_server.py - Remote MCP server (Streamable HTTP) for Council Document Search
==============================================================================

Lets Claude search the council documents that search.py serves, as a custom
connector. It reads the same index files and text files as search.py; it never
changes them.

Tools:
  search_documents      keyword search, optional council / date range / meeting filters
  get_document          full text of one document by its ID (in pages for long ones)
  list_recent_meetings  most recent meetings, optionally for one council

Access needs the secret token in /opt/council-search/mcp_token, sent either as
  Authorization: Bearer <token>        (Claude's "API key" sign-in option), or
  https://<domain>/mcp/<token>          (token inside the connector URL)

Normally started by systemd (council-mcp.service), listening on 127.0.0.1 only;
Caddy passes https://<domain>/mcp to it.
"""

import glob
import hashlib
import hmac
import json
import os
import re
import threading
from urllib.parse import urlsplit

import anyio
import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations

# -------------------------------------------------------------------
# Settings (can be overridden with environment variables in the service file)
# -------------------------------------------------------------------
BASE_DIR = os.environ.get("COUNCIL_BASE_DIR", "/opt/council-search")
TOKEN_FILE = os.environ.get("MCP_TOKEN_FILE", os.path.join(BASE_DIR, "mcp_token"))
DOMAIN = os.environ.get("MCP_DOMAIN", "councildocumentsearch.ie")
LISTEN_HOST = os.environ.get("MCP_LISTEN_HOST", "127.0.0.1")
LISTEN_PORT = int(os.environ.get("MCP_LISTEN_PORT", "8765"))

# Index files and data folders are found automatically:
#   /opt/council-search/index.json, index-dcc.json, index-fingal.json, ...
#   /opt/council-search/data, data-dcc, data-fingal, ...
INDEX_GLOB = os.path.join(BASE_DIR, "index*.json")
DATA_GLOB = os.path.join(BASE_DIR, "data*")

MAX_SEARCH_RESULTS = 50
DEFAULT_DOC_CHARS = 40000
MAX_DOC_CHARS = 100000

MONTHS = {"jan": "01", "feb": "02", "mar": "03", "apr": "04", "may": "05", "jun": "06",
          "jul": "07", "aug": "08", "sep": "09", "oct": "10", "nov": "11", "dec": "12"}


# -------------------------------------------------------------------
# Index loading (reloaded automatically when an index file changes)
# -------------------------------------------------------------------
_cache_lock = threading.Lock()
_cache = {"key": None, "docs": [], "by_id": {}}


def extract_date(meeting_title):
    """Same date rules as search.py: '12 March 2024' -> '2024-03-12', else the year."""
    m = re.search(r"(\d{1,2})\s+(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\w*\s+(\d{4})",
                  meeting_title or "", re.IGNORECASE)
    if m:
        return f"{m.group(3)}-{MONTHS[m.group(2).lower()[:3]]}-{m.group(1).zfill(2)}"
    m = re.search(r"(\d{4})", meeting_title or "")
    return m.group(1) if m else ""


def make_doc_id(council, url, title):
    return hashlib.sha1(f"{council}|{url}|{title}".encode("utf-8")).hexdigest()[:12]


def meeting_page_url(doc_url, meeting_id):
    """Modern.gov meeting page, built from the document's own web address."""
    try:
        parts = urlsplit(doc_url)
        if parts.scheme and parts.netloc and meeting_id:
            return f"{parts.scheme}://{parts.netloc}/ieListDocuments.aspx?MId={meeting_id}"
    except Exception:
        pass
    return None


# Some index files have no (or the wrong) council name, so go by the website first.
COUNCIL_BY_HOST = {
    "councilmeetings.dublincity.ie": "Dublin City Council",
    "fingal.moderngov.co.uk": "Fingal County Council",
}


def council_from_url(url):
    try:
        return COUNCIL_BY_HOST.get(urlsplit(url).netloc.lower(), "")
    except Exception:
        return ""


def _index_key():
    files = sorted(glob.glob(INDEX_GLOB))
    return tuple((f, os.path.getmtime(f)) for f in files)


def load_documents():
    key = _index_key()
    with _cache_lock:
        if _cache["key"] == key:
            return _cache["docs"], _cache["by_id"]
        docs = []
        for index_file, _ in key:
            try:
                with open(index_file, encoding="utf-8") as f:
                    data = json.load(f)
            except Exception as e:
                print(f"Could not read {index_file}: {e}", flush=True)
                continue
            for d in data.get("documents", []):
                url = d.get("url", "") or ""
                council = council_from_url(url) or d.get("council", "") or ""
                title = d.get("title", "") or ""
                meeting_title = d.get("meeting_title", "") or ""
                docs.append({
                    "id": make_doc_id(d.get("council", "") or "", url, title),  # unchanged IDs
                    "title": title,
                    "council": council,
                    "meeting_title": meeting_title,
                    "committee": d.get("committee_name", "") or "",
                    "meeting_id": str(d.get("meeting_id", "") or ""),
                    "date": extract_date(meeting_title),
                    "source_url": url,
                    "txt_path": d.get("txt_path", "") or "",
                    "_council_l": council.lower(),
                    "_council_key": council_key(council),
                    "_meeting_l": (meeting_title + " " + (d.get("committee_name", "") or "")).lower(),
                })
        by_id = {d["id"]: d for d in docs}
        _cache.update(key=key, docs=docs, by_id=by_id)
        print(f"Loaded {len(docs)} documents from {len(key)} index file(s)", flush=True)
        return docs, by_id


def resolve_txt_path(doc):
    path = doc["txt_path"]
    if path and os.path.exists(path):
        return path
    fname = path.replace("\\", "/").split("/")[-1]
    if not fname:
        return None
    for data_dir in sorted(glob.glob(DATA_GLOB)):
        candidate = os.path.join(data_dir, f"meeting_{doc['meeting_id']}", fname)
        if os.path.exists(candidate):
            return candidate
    return None


def read_text(doc):
    path = resolve_txt_path(doc)
    if not path:
        return None
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except Exception:
        return None


def meeting_name(doc):
    """'5 Oct 2026 6.15 pm' plus committee -> 'City Council, 5 Oct 2026 6.15 pm'."""
    title, committee = doc["meeting_title"], doc["committee"]
    if committee and committee.lower() not in title.lower():
        return f"{committee}, {title}"
    return title


def public_fields(doc):
    return {
        "id": doc["id"],
        "title": doc["title"],
        "date": doc["date"] or None,
        "meeting": meeting_name(doc),
        "committee": doc["committee"] or None,
        "council": doc["council"],
        "source_url": doc["source_url"],
        "meeting_page_url": meeting_page_url(doc["source_url"], doc["meeting_id"]),
    }


# -------------------------------------------------------------------
# Search (same matching rules as the search page)
# -------------------------------------------------------------------
def council_key(name):
    """'Dublin City', 'DCC', 'dublin city council' -> 'dublin city'; 'Fingal CoCo' -> 'fingal'."""
    s = re.sub(r"[^a-z ]", " ", (name or "").lower())
    s = re.sub(r"\b(county|co|city and|council|coco|cc|the)\b", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    if s in ("dcc", "dublin", "dublin city", "dub") or s.startswith("dublin city"):
        return "dublin city"
    if s in ("fcc", "fingal", "fin") or s.startswith("fingal"):
        return "fingal"
    return s


def council_matches(doc, council):
    if not council or not council.strip():
        return True
    want = council_key(council)
    if not want:
        return True
    return want == doc["_council_key"] or want in doc["_council_l"]


def date_in_range(date_str, date_from, date_to):
    if not (date_from or date_to):
        return True
    if not date_str:
        return False
    if date_from and date_str < date_from.strip():
        return False
    if date_to and date_str > date_to.strip() + "-99":
        return False
    return True


def parse_query(query):
    phrases = [p for p in re.findall(r'"([^"]+)"', query) if p.strip()]
    remainder = re.sub(r'"[^"]*"', " ", query)
    terms = [t for t in remainder.split() if len(t) > 1]
    return phrases, terms


def make_snippets(text, needles, context=200, max_snippets=3):
    lower = text.lower()
    positions = []
    for n in needles:
        start = 0
        while len(positions) < 500:
            pos = lower.find(n, start)
            if pos == -1:
                break
            positions.append(pos)
            start = pos + 1
    positions.sort()
    chosen = []
    for pos in positions:
        if chosen and pos < chosen[-1] + context:
            continue
        chosen.append(pos)
        if len(chosen) >= max_snippets:
            break
    snippets = []
    for pos in chosen:
        s = text[max(0, pos - context):pos + context]
        snippets.append("…" + re.sub(r"\s+", " ", s).strip() + "…")
    return snippets


def run_search(query, council, date_from, date_to, meeting, sort, limit, offset):
    docs, _ = load_documents()
    phrases, terms = parse_query(query or "")
    if not phrases and not terms:
        return {"error": "Please give at least one search word (2+ letters) or a \"quoted phrase\"."}
    needles = [p.lower() for p in phrases] + [t.lower() for t in terms]
    meeting_l = (meeting or "").strip().lower()

    hits = []
    for doc in docs:
        if not council_matches(doc, council):
            continue
        if not date_in_range(doc["date"], date_from, date_to):
            continue
        if meeting_l and meeting_l not in doc["_meeting_l"]:
            continue
        text = read_text(doc)
        if text is None:
            continue
        lower = text.lower()
        if not all(n in lower for n in needles):
            continue
        score = sum(lower.count(p.lower()) * 3 for p in phrases) + sum(lower.count(t.lower()) for t in terms)
        hits.append((doc, score, text))

    if sort == "newest":
        hits.sort(key=lambda h: h[0]["date"], reverse=True)
    elif sort == "oldest":
        hits.sort(key=lambda h: h[0]["date"] or "9999")
    else:
        hits.sort(key=lambda h: h[1], reverse=True)

    page = hits[offset:offset + limit]
    results = []
    for doc, score, text in page:
        r = public_fields(doc)
        r["match_count"] = score
        r["snippets"] = make_snippets(text, needles)
        results.append(r)
    return {
        "query": query,
        "filters": {"council": council or None, "date_from": date_from or None,
                    "date_to": date_to or None, "meeting": meeting or None, "sort": sort},
        "total_matches": len(hits),
        "offset": offset,
        "returned": len(results),
        "next_offset": offset + len(results) if offset + len(results) < len(hits) else None,
        "results": results,
    }


# -------------------------------------------------------------------
# MCP server and tools
# -------------------------------------------------------------------
mcp = MCPServer(
    name="Council Document Search",
    instructions=(
        "Searches the full text of Dublin City Council and Fingal County Council meeting "
        "documents (agendas, minutes, reports). Use search_documents to find documents, "
        "get_document to read one in full, and list_recent_meetings to see what is new. "
        "Always cite the document title, meeting, date and source_url when using results."
    ),
)

READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False,
                            idempotent_hint=True, open_world_hint=False)


@mcp.tool(annotations=READ_ONLY)
async def search_documents(
    query: str,
    council: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    meeting: str | None = None,
    sort: str = "relevance",
    limit: int = 10,
    offset: int = 0,
) -> dict:
    """Keyword search across the full text of council documents.

    Every word must appear in the document; put "quote marks" around exact phrases.
    Filters (all optional):
      council   - e.g. "Dublin City" or "Fingal"
      date_from - start date: year "2020", month "2020-06" or day "2020-06-15"
      date_to   - end date, same formats (inclusive)
      meeting   - words in the meeting or committee name, e.g. "Planning" or "Central Area"
      sort      - "relevance" (default), "newest" or "oldest"
      limit     - results to return, 1-50 (default 10); offset - for further pages
    Each result has id (for get_document), title, date, meeting, committee, council,
    source_url (the original PDF), meeting_page_url and text snippets around the matches.
    """
    limit = max(1, min(int(limit or 10), MAX_SEARCH_RESULTS))
    offset = max(0, int(offset or 0))
    sort = sort if sort in ("relevance", "newest", "oldest") else "relevance"
    return await anyio.to_thread.run_sync(
        run_search, query, council, date_from, date_to, meeting, sort, limit, offset)


def _get_document(document_id, offset, max_chars):
    _, by_id = load_documents()
    doc = by_id.get((document_id or "").strip())
    if not doc:
        return {"error": f"No document with id '{document_id}'. Use an id from search_documents."}
    text = read_text(doc)
    if text is None:
        return {**public_fields(doc), "error": "The text file for this document is missing on the server."}
    part = text[offset:offset + max_chars]
    end = offset + len(part)
    return {
        **public_fields(doc),
        "total_characters": len(text),
        "offset": offset,
        "next_offset": end if end < len(text) else None,
        "text": part,
    }


@mcp.tool(annotations=READ_ONLY)
async def get_document(document_id: str, offset: int = 0, max_chars: int = DEFAULT_DOC_CHARS) -> dict:
    """Get the full extracted text of one document, by the id from search_documents.

    Long documents come in parts: if next_offset is not null, call again with
    offset=next_offset to read the next part. max_chars is at most 100000.
    """
    offset = max(0, int(offset or 0))
    max_chars = max(1000, min(int(max_chars or DEFAULT_DOC_CHARS), MAX_DOC_CHARS))
    return await anyio.to_thread.run_sync(_get_document, document_id, offset, max_chars)


def _list_recent_meetings(council, meeting, limit):
    docs, _ = load_documents()
    meeting_l = (meeting or "").strip().lower()
    meetings = {}
    for doc in docs:
        if not council_matches(doc, council):
            continue
        if meeting_l and meeting_l not in doc["_meeting_l"]:
            continue
        key = (doc["council"], doc["meeting_id"] or doc["meeting_title"])
        m = meetings.get(key)
        if m is None:
            m = meetings[key] = {
                "meeting": meeting_name(doc),
                "committee": doc["committee"] or None,
                "council": doc["council"],
                "date": doc["date"] or None,
                "meeting_page_url": meeting_page_url(doc["source_url"], doc["meeting_id"]),
                "document_count": 0,
                "documents": [],
            }
        m["document_count"] += 1
        if len(m["documents"]) < 15:
            m["documents"].append({"id": doc["id"], "title": doc["title"], "source_url": doc["source_url"]})
    ordered = sorted(meetings.values(), key=lambda m: m["date"] or "", reverse=True)
    return {
        "councils_available": sorted({d["council"] for d in docs if d["council"]}),
        "total_documents": len(docs),
        "returned": min(limit, len(ordered)),
        "meetings": ordered[:limit],
    }


@mcp.tool(annotations=READ_ONLY)
async def list_recent_meetings(council: str | None = None, meeting: str | None = None, limit: int = 20) -> dict:
    """List the most recent meetings in the archive, newest first.

    Optional: council (e.g. "Dublin City" or "Fingal"), meeting (words in the meeting
    or committee name), limit (1-100, default 20). Each meeting shows its date, name,
    committee, council, meeting_page_url and up to 15 of its documents (with ids).
    """
    limit = max(1, min(int(limit or 20), 100))
    return await anyio.to_thread.run_sync(_list_recent_meetings, council, meeting, limit)


# -------------------------------------------------------------------
# Secret-token check around the MCP app
# -------------------------------------------------------------------
def load_token():
    with open(TOKEN_FILE, encoding="utf-8") as f:
        token = f.read().strip()
    if len(token) < 32:
        raise SystemExit(f"The token in {TOKEN_FILE} is too short (need 32+ characters).")
    return token


class TokenGate:
    """Lets a request through only if it carries the secret token."""

    def __init__(self, app, token):
        self.app = app
        self.token = token.encode()

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path = scope.get("path", "")
        if path == "/health":
            return await self._send(send, 200, {"status": "ok"})
        if path == "/mcp" or path == "/mcp/":
            auth = dict(scope.get("headers") or []).get(b"authorization", b"")
            supplied = auth[7:].strip() if auth[:7].lower() == b"bearer " else b""
            if supplied and hmac.compare_digest(supplied, self.token):
                return await self.app({**scope, "path": "/mcp", "raw_path": b"/mcp"}, receive, send)
            return await self._send(send, 401, {"error": "unauthorized"})
        if path.startswith("/mcp/"):
            supplied = path[len("/mcp/"):].strip("/").encode()
            if hmac.compare_digest(supplied, self.token):
                return await self.app({**scope, "path": "/mcp", "raw_path": b"/mcp"}, receive, send)
            return await self._send(send, 401, {"error": "unauthorized"})
        return await self._send(send, 404, {"error": "not found"})

    @staticmethod
    async def _send(send, status, body):
        data = json.dumps(body).encode()
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", b"application/json"),
                                (b"content-length", str(len(data)).encode())]})
        await send({"type": "http.response.body", "body": data})


def build_app():
    inner = mcp.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,
        json_response=True,
        host=LISTEN_HOST,
        # Host/Origin checks are for servers on a user's own machine; this one listens only on
        # 127.0.0.1 behind Caddy, and every request must carry the secret token instead.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    return TokenGate(inner, load_token())


if __name__ == "__main__":
    load_documents()
    uvicorn.run(build_app(), host=LISTEN_HOST, port=LISTEN_PORT, proxy_headers=True,
                forwarded_allow_ips="127.0.0.1", log_level="info",
                access_log=False)  # access log off: it would record the secret token in the URL

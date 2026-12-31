#!/usr/bin/env python3
"""
recall — tool-agnostic semantic memory recall over a notes corpus + agent memory.

Engine : libSQL (native F32_BLOB vectors + brute-force vector_distance_cos) + FTS5.
Embed  : llama.cpp `llama serve` `embeddinggemma` (768-d, fully offline).
Recall : retrieval_mode config picks the default — "vector" (portable default) or
         "hybrid" (FTS5 + Reciprocal Rank Fusion). --vector/--hybrid override per query.
         FTS-only is the automatic fallback when the embedder is unreachable.
Output : each hit is tagged by which arm matched — [V+K] both, [V] semantic only (the
         grep-can't-find-it case), [K] keyword only (or the embedder-down fallback).

Usage:
  recall.py index            # incremental (only changed files) — run this before first query
  recall.py index --rebuild  # wipe + full reindex
  recall.py "query text"     # recall in the configured mode, prints citation:line + snippet
  recall.py "query" --hybrid # force RRF hybrid; --vector forces vector-only
  recall.py add "a durable fact" --title "short title" [--publish]
  recall.py add --stdin --title "short title"  # safest for shell-sensitive text
  recall.py publish          # writer-only: refresh the synced snapshot
  recall.py stats
Both Codex and Claude just shell out:  recall.py "how do I rebuild the index"
"""
import os, re, sys, json, hashlib, urllib.request, urllib.error, argparse, textwrap, sqlite3
from urllib.parse import quote, urlsplit

# ---- config -----------------------------------------------------------------
# The engine stays importable with no third-party deps (unit tests exercise
# config/corpus/formatting logic directly). `libsql` is imported lazily inside
# connect(); virtualenv selection is the launcher's job, not the engine's.
HOME      = os.path.expanduser("~")
DIM       = 768
CHUNK_MAX = 1100          # chars per chunk (soft)
RRF_K     = 60            # reciprocal-rank-fusion constant
# A search whose closest chunk has a lower cosine similarity than this prints a
# low-confidence note. Chosen 2026-12-11 from the golden cases (356 answerable,
# 25 no-answer) on a 5,352-chunk snapshot: the highest value that keeps at least
# 98% of answerable queries at or above it. There it flagged 21/25 no-answer and
# 7/356 answerable queries; on a 52,568-chunk copy, 20/25 and 5/356.
LOW_CONFIDENCE_SIM = 0.3641
SPLIT_FLOOR = 200         # chars; a rejected piece this short is not split further
# What the embedding server says when one input is over its token limit. Some
# llama.cpp builds send this with HTTP 500, so the status code cannot be trusted.
TOO_LONG_MARKERS = (b"too large to process", b"context size", b"context length")


class EmbedUnavailable(RuntimeError):
    """The local embedding service could not complete a request."""


class EmbedTooLong(EmbedUnavailable):
    """The embedding service refused one input as over its token limit."""


# Corpus + DB config is loaded at runtime, never hardcoded, so this file can be
# shared/published without leaking personal paths. Priority order:
#   1. ~/.recall/config.json  (gitignored; the owner's real paths)
#   2. env vars  (RECALL_SOURCES / RECALL_DB / RECALL_PUBLISH / RECALL_READONLY /
#                 RECALL_RETRIEVAL_MODE / RECALL_EMBED_URL / RECALL_EMBED_MODEL)
#   3. a generic built-in default (+ a one-line hint to create config.json)
# Copy config.example.json -> config.json and edit it to point at your corpus.
#
# config.json keys:
#   sources         [{label, path}]  corpus roots to index (markdown)
#   db_path         str   where THIS machine's DB lives (default ~/.recall/memory.db)
#   publish_path    str   writer-only: where `publish` writes the synced snapshot
#   read_only       bool  reader: open the DB read-only; refuse index/publish
#   inbox           str   where `add` writes new notes (default <first source>/_inbox)
#   retrieval_mode  str   "vector" (default, portable) or "hybrid" (RRF fusion)
#   exclude_files   [str] basenames never indexed (default ["MEMORY.md"])
#   exclude_dirs    [str] source-relative directory prefixes never indexed, e.g.
#                         ["00_inbox/_reports"]. Prunes the whole subtree. Matching
#                         is per path segment, so "_reports" never hits "_reportsmith".
#   include_dirs    [str] source-relative paths of `_archive` folders to index anyway,
#                         e.g. ["projects/acme/_archive"]. Exact paths only: other
#                         archives stay out, and exclude_dirs still wins.
#   embed_url       str   embeddings endpoint (OpenAI-compatible)
#   embed_model     str   embeddings model id
#   min_results     int   when a search asks for fewer, add short rows for notes not
#                         already shown until this many are listed (default 0: off).
#                         RECALL_MIN_RESULTS overrides it.
#   query_log       str|false  where each search is appended as one JSON line
#                         (default ~/.recall/logs/queries.jsonl; false turns it off).
#                         RECALL_QUERY_LOG overrides it ("off" disables).
CONFIG_PATH = os.path.join(HOME, ".recall", "config.json")
DEFAULT_SOURCES = [
    ("memory", os.path.join(HOME, "notes", "memory")),
    ("vault",  os.path.join(HOME, "notes", "vault")),
]

def _expand(path):
    return os.path.expanduser(path) if path else path

def _env(name):
    """An env override, with empty string treated as unset. Templated launchers
    (launchd, cron, wrappers) routinely export RECALL_* as "" — that must not
    silently override config.json (e.g. flipping a reader into a writer)."""
    value = os.environ.get(name)
    return value if value else None

def _boolean(value, field):
    if isinstance(value, bool):
        return value
    normalized = str(value).strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off", ""}:
        return False
    raise ValueError(f"{field} must be a boolean value")

def _count(value, field):
    if isinstance(value, bool) or not str(value).strip().isdecimal():
        raise ValueError(f"{field} must be a whole number, 0 or more")
    return int(value)

def _query_log_path(raw_value):
    """Resolve the query-log file, or None when logging is switched off."""
    value = _env("RECALL_QUERY_LOG")
    if value is None:
        value = raw_value
    if value is None:
        return os.path.join(HOME, ".recall", "logs", "queries.jsonl")
    if value is False or str(value).strip().lower() in {"0", "false", "no", "off"}:
        return None
    if not isinstance(value, str):
        raise ValueError("query_log must be a file path or false")
    return _expand(value)

def _string_list(value, default):
    if value is None:
        return list(default)
    if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
        raise ValueError("exclude_files must be a list of non-empty strings")
    return value

def _dir_prefix_list(value, key="exclude_dirs"):
    """Normalize source-relative directory prefixes into tuples of path segments.

    Accepts "a/b", "/a/b", "./a/b//", and OS-native separators alike. Segment
    tuples (rather than strings) make the match whole-segment by construction,
    so "00_inbox/_reports" cannot swallow a sibling "00_inbox/_reportsmith"."""
    if value is None:
        return set()
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError(f"{key} must be a list of relative directory paths")
    prefixes = set()
    for item in value:
        segments = tuple(
            part for part in item.strip().replace("\\", "/").split("/")
            if part not in ("", ".")
        )
        if not segments:
            raise ValueError(f"{key} entry is not a usable path: {item!r}")
        if ".." in segments:
            raise ValueError(f"{key} entry must stay inside the source: {item!r}")
        prefixes.add(segments)
    return prefixes


def _include_dir_list(value):
    """Parse `include_dirs`: exact paths the hard-coded name rule would prune but
    that should be indexed. Only REINCLUDABLE_DIRS names qualify, and an entry below
    another always-excluded folder could never take effect, so both are errors."""
    paths = _dir_prefix_list(value, "include_dirs")
    for segments in paths:
        shown = "/".join(segments)
        if segments[-1] not in REINCLUDABLE_DIRS:
            raise ValueError(
                f"include_dirs entry must end in {', '.join(sorted(REINCLUDABLE_DIRS))}: {shown!r}")
        if any(part in EXCLUDE_DIRS for part in segments[:-1]):
            raise ValueError(f"include_dirs entry sits under an always-excluded folder: {shown!r}")
    return paths


def _parse_sources(obj):
    """Turn a {"sources":[{"label","path"}]} JSON object into [(label, path)]."""
    raw_sources = obj.get("sources", [])
    if not isinstance(raw_sources, list):
        raise ValueError("sources must be a list of {label, path} objects")
    out = []
    for entry in raw_sources:
        if not isinstance(entry, dict):
            raise ValueError("each sources entry must be a {label, path} object")
        label = entry.get("label")
        path = entry.get("path")
        if label and path:
            out.append((label, os.path.expanduser(path)))
    return out

def load_config():
    raw = {}
    if os.path.exists(CONFIG_PATH):
        with open(CONFIG_PATH, encoding="utf-8") as handle:
            raw = json.load(handle)

    sources = _parse_sources(raw)
    if not sources:
        env_sources = os.environ.get("RECALL_SOURCES")
        sources = _parse_sources(json.loads(env_sources)) if env_sources else []
    if not sources:
        sources = [(label, _expand(path)) for label, path in DEFAULT_SOURCES]

    retrieval_mode = (
        _env("RECALL_RETRIEVAL_MODE") or raw.get("retrieval_mode") or "vector"
    ).strip().lower()
    if retrieval_mode not in {"vector", "hybrid"}:
        raise ValueError("retrieval_mode must be 'vector' or 'hybrid'")

    read_only_raw = _env("RECALL_READONLY")
    if read_only_raw is None:
        read_only_raw = raw.get("read_only", False)

    return {
        "sources": sources,
        "db_path": _expand(_env("RECALL_DB") or raw.get("db_path")
                           or os.path.join(HOME, ".recall", "memory.db")),
        "publish_path": _expand(_env("RECALL_PUBLISH") or raw.get("publish_path")),
        "read_only": _boolean(read_only_raw, "read_only"),
        "inbox": _expand(raw.get("inbox")) or os.path.join(sources[0][1], "_inbox"),
        "retrieval_mode": retrieval_mode,
        "exclude_files": set(_string_list(raw.get("exclude_files"), ["MEMORY.md"])),
        "exclude_dirs": _dir_prefix_list(raw.get("exclude_dirs")),
        "include_dirs": _include_dir_list(raw.get("include_dirs")),
        "embed_url": _env("RECALL_EMBED_URL") or raw.get("embed_url") or "http://localhost:8080/v1/embeddings",
        "embed_model": _env("RECALL_EMBED_MODEL") or raw.get("embed_model") or "ggml-org/embeddinggemma-300M-GGUF:Q8_0",
        "min_results": _count(_env("RECALL_MIN_RESULTS") or raw.get("min_results", 0),
                              "min_results"),
        "query_log": _query_log_path(raw.get("query_log")),
    }

# Hard constitution rules: never index these. `_recall` holds the published DB
# snapshot (inside the synced folder); excluding it keeps the walk from touching it.
EXCLUDE_DIRS = {"_scratch", "_archive", ".git", "node_modules", ".obsidian", "_recall"}
# The only hard-excluded name `include_dirs` may re-admit, and only at listed paths.
REINCLUDABLE_DIRS = {"_archive"}

try:
    CFG = load_config()
except (json.JSONDecodeError, OSError, ValueError) as error:
    if __name__ == "__main__":
        print(f"recall: invalid configuration: {error}", file=sys.stderr)
        raise SystemExit(2)
    raise

SOURCES       = CFG["sources"]
DB_PATH       = CFG["db_path"]
PUBLISH_PATH  = CFG["publish_path"]
READ_ONLY     = CFG["read_only"]
RETRIEVAL_MODE = CFG["retrieval_mode"]
EXCLUDE_FILES = CFG["exclude_files"]
EXCLUDE_DIR_PREFIXES = CFG["exclude_dirs"]
INCLUDE_DIR_PATHS = CFG["include_dirs"]
EMBED_URL     = CFG["embed_url"]
MODEL         = CFG["embed_model"]
MIN_RESULTS   = CFG["min_results"]
EXTRA_WIDTH   = 120                     # snippet width of the rows min_results adds
QUERY_LOG     = CFG["query_log"]
QUERY_LOG_MAX_BYTES = 5 * 1024 * 1024   # then the file rotates to queries.jsonl.1

# ---- embedding --------------------------------------------------------------
# A search makes one short attempt: cmd_recall falls back to keyword-only at once,
# so waiting out retries only delays the answer. Indexing keeps the long retries.
QUERY_EMBED_TIMEOUT = 5   # seconds


def embed(text, is_query, _tries=None):
    # EmbeddingGemma documented retrieval prompts
    prompt = (f"task: search result | query: {text}" if is_query
              else f"title: none | text: {text}")
    body = json.dumps({"model": MODEL, "input": prompt}).encode()
    if _tries is None:
        _tries = 1 if is_query else 5
    timeout = QUERY_EMBED_TIMEOUT if is_query else 120
    for attempt in range(_tries):
        try:
            req = urllib.request.Request(EMBED_URL, data=body,
                                         headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read()
            try:
                return json.loads(raw)["data"][0]["embedding"]
            except (KeyError, IndexError, TypeError, ValueError) as e:
                # a reply we cannot read will not improve on retry
                raise EmbedUnavailable(
                    f"embedder sent an unexpected reply: {raw[:200]!r}") from e
        except (urllib.error.URLError, ConnectionError, OSError) as e:
            if isinstance(e, urllib.error.HTTPError):
                detail = e.read(300)
                if any(marker in detail.lower() for marker in TOO_LONG_MARKERS):
                    # permanent for this text whatever the status code: no retry
                    raise EmbedTooLong(
                        f"embedder rejected input as too long ({e.code}): {detail!r}") from e
                if 400 <= e.code < 500:
                    # permanent client error (bad model name / bad request): no retry
                    raise EmbedUnavailable(
                        f"embedder rejected request ({e.code}): {detail!r}") from e
            if attempt == _tries - 1:
                raise EmbedUnavailable(str(e)) from e
            import time
            time.sleep(2 * (attempt + 1))   # backoff; rides out a server hiccup

# ---- markdown chunking (tracks start line for citations) --------------------
def chunk_md(text):
    lines = text.split("\n")
    chunks, buf, start = [], [], 1
    size = 0
    for i, ln in enumerate(lines, 1):
        if not buf:
            start = i
        buf.append(ln)
        size += len(ln) + 1
        # break on blank-line boundary once over target, or hard cap
        if (size >= CHUNK_MAX and ln.strip() == "") or size >= CHUNK_MAX * 2:
            body = "\n".join(buf).strip()
            if body:
                chunks.append((start, body))
            buf, size = [], 0
    body = "\n".join(buf).strip()
    if body:
        chunks.append((start, body))
    return chunks

# ---- db ---------------------------------------------------------------------
def connect(read_only=None):
    """Open the DB. Readers open the synced snapshot read-only and never create
    or alter schema; writers create the schema if missing and migrate the `rel`
    column idempotently by inspecting the table first (so a genuine database
    error still propagates instead of being swallowed by a blanket except)."""
    import libsql
    reader = READ_ONLY if read_only is None else read_only
    if reader:
        # quote the path: an unescaped '#' or '?' in DB_PATH would silently
        # truncate the URI and open (or miss) the wrong database.
        connection = libsql.connect(f"file:{quote(DB_PATH)}?mode=ro", _uri=True)
        return connection, connection.cursor()

    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    connection = libsql.connect(DB_PATH)
    cursor = connection.cursor()
    cursor.execute(f"""CREATE TABLE IF NOT EXISTS chunks(
        id INTEGER PRIMARY KEY, source TEXT, path TEXT, rel TEXT, line INTEGER,
        txt TEXT, emb F32_BLOB({DIM}))""")
    # `rel` (path relative to its source root) makes citations machine-portable;
    # older DBs predate it. Inspect the schema, then add the column only if it is
    # genuinely absent.
    columns = {row[1] for row in cursor.execute("PRAGMA table_info(chunks)").fetchall()}
    if "rel" not in columns:
        cursor.execute("ALTER TABLE chunks ADD COLUMN rel TEXT")
    # No ANN index: corpus is small (<10k chunks), so a brute-force
    # vector_distance_cos scan is exact, sub-ms, and keeps the DB ~5MB
    # instead of ~155MB (DiskANN stores ~50 raw neighbor vectors/node).
    cursor.execute("""CREATE VIRTUAL TABLE IF NOT EXISTS fts
        USING fts5(txt, content='chunks', content_rowid='id')""")
    cursor.execute("CREATE TABLE IF NOT EXISTS files(path TEXT PRIMARY KEY, hash TEXT)")
    connection.commit()
    return connection, cursor


def _chunks_has_rel(cursor):
    return "rel" in {row[1] for row in cursor.execute("PRAGMA table_info(chunks)").fetchall()}


def _chunk_select_columns(cursor):
    return "source,path,rel,line,txt" if _chunks_has_rel(cursor) else "source,path,NULL AS rel,line,txt"

def _relative_segments(directory, root):
    relative = os.path.relpath(directory, root)
    if relative == os.curdir:
        return ()
    return tuple(part for part in relative.split(os.sep) if part not in ("", os.curdir))


def _is_excluded_dir(segments):
    return any(segments[:len(prefix)] == prefix for prefix in EXCLUDE_DIR_PREFIXES)


def iter_files():
    for source, root in SOURCES:
        if not os.path.isdir(root):
            continue
        # os.walk otherwise suppresses traversal failures and makes an unreadable
        # subtree look deleted. Abort instead; stale-file pruning must only run
        # after a complete corpus walk.
        def raise_walk_error(error):
            raise error
        for directory, dirs, files in os.walk(root, onerror=raise_walk_error):
            here = _relative_segments(directory, root)
            dirs[:] = [name for name in dirs
                       if (name not in EXCLUDE_DIRS or here + (name,) in INCLUDE_DIR_PATHS)
                       and ".sync-conflict-" not in name
                       and not _is_excluded_dir(here + (name,))]
            for name in sorted(files):
                if (name.endswith(".md") and name not in EXCLUDE_FILES
                        and ".sync-conflict-" not in name):
                    yield source, root, os.path.join(directory, name)

# ---- commands ---------------------------------------------------------------
def _refuse_if_readonly(action):
    if READ_ONLY:
        print(f"recall: this machine is read_only; refusing to {action}. "
              f"(Only the writer indexes/writes the shared DB.)", file=sys.stderr)
        raise SystemExit(2)


def _require_reader_snapshot():
    """Guard the query path on a reader: the db is a synced snapshot the writer
    publishes. If it has not landed yet (fresh reader, unmounted sync volume,
    writer never published) libsql opening `mode=ro` surfaces an opaque driver
    error; give a clear message instead. Standalone/writer machines create the
    db on demand, so they skip this. `stats` deliberately does not call this —
    it is the diagnostic you run to discover the snapshot is missing."""
    if READ_ONLY and not os.path.exists(DB_PATH):
        print(f"recall: no synced snapshot at {DB_PATH}. This is a reader; the "
              f"writer must publish a snapshot (and file-sync must finish) "
              f"before queries work.", file=sys.stderr)
        raise SystemExit(2)


def _validate_source_roots():
    """A missing configured root (e.g. an unmounted synced volume) must abort
    before any stale-file deletion, not be silently treated as an empty corpus."""
    missing = [(label, root) for label, root in SOURCES if not os.path.isdir(root)]
    if missing:
        for label, root in missing:
            print(f"recall: source root missing for {label}: {root}", file=sys.stderr)
        raise SystemExit(2)


def _require_indexed_inbox(inbox):
    """Require intake notes to land somewhere the corpus walker can index."""
    inbox = os.path.abspath(inbox)
    for _, configured_root in SOURCES:
        root = os.path.abspath(configured_root)
        if not os.path.isdir(root):
            continue
        try:
            relative = os.path.relpath(inbox, root)
        except ValueError:  # different drives on platforms that support them
            continue
        if relative == os.pardir or relative.startswith(os.pardir + os.sep):
            continue
        parts = () if relative == os.curdir else relative.split(os.sep)
        if any(part in EXCLUDE_DIRS for part in parts):
            continue
        # os.walk does not follow directory symlinks below a source root. Reject
        # such an inbox rather than writing a note the next index cannot see.
        candidate = root
        if any(os.path.islink(candidate := os.path.join(candidate, part))
               for part in parts):
            continue
        return
    print(f"recall: inbox is not walkable from an indexed source (source missing, "
          f"outside it, symlinked, or excluded): {inbox}", file=sys.stderr)
    raise SystemExit(2)


def _sql_literal(value):
    return "'" + value.replace("'", "''") + "'"


def _yaml_scalar(value):
    """JSON strings are valid YAML scalars, so this safely quotes frontmatter
    values that contain colons, quotes, or leading punctuation."""
    return json.dumps(str(value), ensure_ascii=False)


def _citation(source, path, rel):
    """Machine-portable citation: source-relative when the row has `rel`, else a
    home-relative fallback for pre-migration rows."""
    return f"{source}/{rel}" if rel else os.path.relpath(path, HOME)


def _split_near_middle(text):
    """Cut text in two at the line end nearest the middle, else the nearest
    space, else the exact middle. Only a cut in the middle half is accepted, so
    neither part is tiny."""
    mid = len(text) // 2
    for sep in ("\n", " "):
        cuts = [i for i in (text.rfind(sep, 0, mid + 1), text.find(sep, mid))
                if len(text) // 4 <= i <= len(text) * 3 // 4]
        if cuts:
            cut = min(cuts, key=lambda i: abs(i - mid))
            return text[:cut], text[cut + 1:]
    return text[:mid], text[mid:]


def _embed_pieces(body):
    """Embed one chunk. If the embedder says it is too long, halve it and embed
    the halves instead. Returns a list of (text, vector). Raises EmbedTooLong
    only when a piece at or under SPLIT_FLOOR chars is still refused."""
    try:
        return [(body, embed(body, is_query=False))]
    except EmbedTooLong:
        if len(body) <= SPLIT_FLOOR:
            raise
    pieces = []
    for half in _split_near_middle(body):
        half = half.strip()
        if half:
            pieces.extend(_embed_pieces(half))
    return pieces


def _index_one_file(cur, source, root, path, raw, h):
    """(Re)embed a single changed file. Returns the number of chunks embedded,
    or None when the file was skipped because the embedder refused part of it
    even after splitting. A skipped file keeps the rows it had before."""
    cur.execute("SAVEPOINT index_file")
    try:
        n_chunks = _replace_file_rows(cur, source, root, path, raw, h)
    except EmbedTooLong as e:
        cur.execute("ROLLBACK TO index_file")
        cur.execute("RELEASE index_file")
        print(f"  SKIPPED {os.path.relpath(path, HOME)}: {e}", file=sys.stderr)
        return None
    cur.execute("RELEASE index_file")
    return n_chunks


def _replace_file_rows(cur, source, root, path, raw, h):
    rel = os.path.relpath(path, root)
    cur.execute("SELECT id FROM chunks WHERE path=?", (path,))
    for (cid,) in cur.fetchall():
        cur.execute("DELETE FROM fts WHERE rowid=?", (cid,))
    cur.execute("DELETE FROM chunks WHERE path=?", (path,))
    n_chunks = 0
    for start, body in chunk_md(raw):
        # pieces of a split chunk all cite the chunk's start line
        for piece, v in _embed_pieces(body):
            cur.execute(
                "INSERT INTO chunks(source,path,rel,line,txt,emb) VALUES (?,?,?,?,?,vector32(?))",
                (source, path, rel, start, piece, str(v)))
            cid = cur.lastrowid
            cur.execute("INSERT INTO fts(rowid,txt) VALUES (?,?)", (cid, piece))
            n_chunks += 1
    cur.execute("INSERT OR REPLACE INTO files(path,hash) VALUES (?,?)", (path, h))
    return n_chunks


def _index_all_files(con, cur, commit_each):
    """Walk the corpus, (re)index changed files, prune vanished ones.
    Returns the count of changed files. When commit_each is true an incremental
    run may commit after each changed file; a rebuild passes false so the caller
    owns one atomic transaction."""
    seen, changed, n_chunks, skipped = set(), 0, 0, 0
    # Adding `rel` to an older database leaves existing rows null. Backfill those
    # paths during an ordinary incremental run; no expensive re-embedding is
    # needed, and counting the metadata update ensures `index --publish` ships it.
    cur.execute("SELECT DISTINCT path FROM chunks WHERE rel IS NULL")
    missing_rel = {path for (path,) in cur.fetchall()}
    for source, root, path in iter_files():
        seen.add(path)
        with open(path, encoding="utf-8", errors="replace") as handle:
            raw = handle.read()
        h = hashlib.sha1(raw.encode()).hexdigest()
        cur.execute("SELECT hash FROM files WHERE path=?", (path,))
        row = cur.fetchall()
        if row and row[0][0] == h:
            if path in missing_rel:
                rel = os.path.relpath(path, root)
                cur.execute("UPDATE chunks SET rel=? WHERE path=? AND rel IS NULL", (rel, path))
                missing_rel.discard(path)
                changed += 1
                if commit_each:
                    con.commit()
                print(f"  upgraded path metadata for {os.path.relpath(path, HOME)}",
                      file=sys.stderr)
            continue                       # unchanged -> skip embedding
        n_file = _index_one_file(cur, source, root, path, raw, h)
        if n_file is None:
            skipped += 1               # warned above; retried on the next run
            continue
        changed += 1
        n_chunks += n_file
        if commit_each:
            con.commit()
        print(f"  indexed {os.path.relpath(path, HOME)}", file=sys.stderr)
    # Drop files that disappeared. Deletions are changes too: callers use the
    # return value to decide whether `index --publish` must refresh readers.
    cur.execute("SELECT path FROM files")
    for (p,) in cur.fetchall():
        if p not in seen:
            cur.execute("SELECT id FROM chunks WHERE path=?", (p,))
            for (cid,) in cur.fetchall():
                cur.execute("DELETE FROM fts WHERE rowid=?", (cid,))
            cur.execute("DELETE FROM chunks WHERE path=?", (p,))
            cur.execute("DELETE FROM files WHERE path=?", (p,))
            changed += 1
            if commit_each:
                con.commit()
            print(f"  removed {os.path.relpath(p, HOME)}", file=sys.stderr)
    print(f"done. {changed} files changed, {n_chunks} chunks (re)embedded.", file=sys.stderr)
    if skipped:
        print(f"WARNING: {skipped} files skipped; the embedder refused part of each.",
              file=sys.stderr)
    return changed


def cmd_index(rebuild=False):
    _refuse_if_readonly("index")
    _validate_source_roots()
    con, cur = connect()
    if rebuild:
        # One explicit transaction: an embedding, filesystem, or database
        # interruption during a rebuild restores the previous index rather than
        # leaving it half-wiped.
        cur.execute("BEGIN IMMEDIATE")
        try:
            cur.execute("INSERT INTO fts(fts) VALUES (?)", ("delete-all",))
            cur.execute("DELETE FROM chunks")
            cur.execute("DELETE FROM files")
            changed = _index_all_files(con, cur, commit_each=False)
            con.commit()
        except BaseException:
            con.rollback()
            raise
        return changed
    changed = _index_all_files(con, cur, commit_each=True)
    con.commit()
    return changed


def _snapshot_needs_publish():
    """Detect an unpublished writer DB after a prior publish failure."""
    if not PUBLISH_PATH or not os.path.exists(PUBLISH_PATH):
        return True
    if os.path.exists(PUBLISH_PATH + ".tmp"):
        return True
    try:
        return os.stat(DB_PATH).st_mtime_ns > os.stat(PUBLISH_PATH).st_mtime_ns
    except OSError:
        return True


def cmd_publish():
    """Publish a clean, WAL-free snapshot of the DB for Syncthing to replicate.
    VACUUM INTO writes a fresh single file; os.replace makes it appear atomically
    so readers (and Syncthing) never observe a half-written database. A failed
    VACUUM INTO leaves the current published snapshot untouched."""
    _refuse_if_readonly("publish")
    if not PUBLISH_PATH:
        print("recall: no publish_path configured. Set it in config.json on the "
              "writer to enable shared-snapshot publishing.", file=sys.stderr)
        raise SystemExit(2)
    os.makedirs(os.path.dirname(PUBLISH_PATH), exist_ok=True)
    temporary = PUBLISH_PATH + ".tmp"
    if os.path.exists(temporary):
        os.remove(temporary)               # VACUUM INTO requires a non-existent target
    connection, cursor = connect()
    cursor.execute(f"VACUUM INTO {_sql_literal(temporary)}")
    connection.commit()
    connection.close()
    os.replace(temporary, PUBLISH_PATH)     # atomic publish
    print(f"published snapshot -> {PUBLISH_PATH} "
          f"({os.path.getsize(PUBLISH_PATH)//1024} KB)", file=sys.stderr)

def cmd_add(text, source="cli", title=None, publish=False):
    """Write a new memory as a markdown note into the synced corpus, then (on a
    writer) index it. Writes are plain text — Syncthing merges them safely — so
    ANY machine, reader or writer, may add. On a reader the note simply syncs to
    the writer, which indexes it on its next pass. Provenance lives in YAML
    frontmatter, quoted through `_yaml_scalar` so colons/quotes stay valid."""
    text = (text or "").strip()
    if not text:
        print("recall: nothing to add (empty text).", file=sys.stderr)
        raise SystemExit(2)
    from datetime import datetime
    inbox = CFG["inbox"]
    _require_indexed_inbox(inbox)
    os.makedirs(inbox, exist_ok=True)
    now = datetime.now()
    h = hashlib.sha1((text + now.isoformat()).encode()).hexdigest()[:6]
    fp = os.path.join(inbox, f"{now:%Y%m%d-%H%M%S}-{h}.md")
    fm = ["---", f"added: {now.isoformat(timespec='seconds')}",
          f"source: {_yaml_scalar(source)}"]
    if title:
        fm.append(f"title: {_yaml_scalar(title)}")
    fm.append("---")
    body = "\n".join(fm) + "\n\n" + (f"# {title}\n\n" if title else "") + text + "\n"
    # Always persist the note before touching the index: a later embed/schema
    # failure must never lose the capture.
    with open(fp, "w", encoding="utf-8") as handle:
        handle.write(body)
    shown = os.path.relpath(fp, HOME) if fp.startswith(HOME) else fp
    print(f"added {shown}", file=sys.stderr)
    if READ_ONLY:
        print("recall: reader machine — note written to the synced corpus; the "
              "writer indexes it on its next reindex.", file=sys.stderr)
    else:
        indexed = False
        try:
            cmd_index()
            indexed = True
        except EmbedUnavailable as e:
            print(f"recall: note saved; indexing deferred (embed unavailable: {e})",
                  file=sys.stderr)
        if publish:
            # Only publish once the note is actually in the index. Publishing a
            # deferred-index db would ship a snapshot that omits the note we
            # just added; re-run `index --publish` once the embedder is back.
            if indexed:
                cmd_publish()
            else:
                print("recall: publish skipped — index was deferred; run "
                      "'index --publish' once the embedder is reachable.",
                      file=sys.stderr)
    print(fp)                                 # stdout: the path, for callers/agents
    return fp

def _query_tokens(q):
    """The alphanumeric words of a query that the keyword arm searches for."""
    toks = ["".join(c for c in t if c.isalnum()) for t in q.split()]
    return [t for t in toks if len(t) > 1]

def fts_query(q):
    # safe FTS5: quote each alnum token, OR them
    return " OR ".join(f'"{t}"' for t in _query_tokens(q)) or '""'

# Words too common to be a useful snippet anchor. Used only for display.
SNIPPET_STOPWORDS = frozenset("""
    about after all also an and any are as at be been but by can could did do does
    for from had has have how if in into is it its me my no not of on or our should
    so than that the their them then there these they this to us was we were what
    when where which who why will with would you your
""".split())

def _first_match(flat, tokens):
    """(start, length) of the earliest whole-word, case-insensitive occurrence of
    any token in flat, or None."""
    found = []
    for tok in tokens:
        # whole word: not touching another letter or digit on either side
        m = re.search(rf"(?<![^\W_]){re.escape(tok)}(?![^\W_])", flat, re.IGNORECASE)
        if m:
            found.append((m.start(), len(m.group())))
    return min(found) if found else None

def _snippet(txt, query, width=280):
    """The chunk as one display line: its head, as before, unless the first query
    word it contains lies past the head; then a window of about `width` chars that
    shows that word, with … where text is cut."""
    head = textwrap.shorten(txt.replace("\n", " "), width=width, placeholder=" …")
    flat = " ".join(txt.split())          # the same whitespace folding as shorten
    if len(flat) <= width:
        return head                       # the whole chunk is already shown
    tokens = _query_tokens(query)
    content = [t for t in tokens if t.lower() not in SNIPPET_STOPWORDS]
    found = _first_match(flat, content) or _first_match(flat, tokens)
    if found is None:
        return head
    pos, length = found
    if pos + length <= len(head) - len(" …"):
        return head                       # the match is inside the head
    # start a quarter-width before the match, or earlier near the end so the
    # window stays full, then move forward to the next word start
    start = max(0, min(pos - width // 4, len(flat) - (width - 2)))
    if start > 0:
        space = flat.find(" ", start - 1, pos)
        start = space + 1 if space != -1 else pos
    prefix = "… " if start else ""
    window = prefix + textwrap.shorten(flat[start:], width=width - len(prefix),
                                       placeholder=" …")
    if flat[pos:pos + length] not in window:
        return head                       # a word too long to fit around the match
    return window

def _fts_ids(cur, q, pool):
    """Keyword recall that survives a damaged FTS5 rank: try ranked, then
    unranked, then give up cleanly. FTS auxiliary metadata can be corrupted
    independently of the postings; keyword recall should degrade, not crash.
    Entries whose chunk no longer exists are left out: there is nothing to show.
    That check is EXISTS on purpose: `rowid IN (SELECT ...)` took seconds, not ms.

    Both `ValueError` and `sqlite3.DatabaseError` are caught on purpose: the
    libsql build raises `ValueError` for DB-level errors, stock sqlite3 raises
    `DatabaseError`. Do not narrow this to one of them."""
    try:
        cur.execute("SELECT rowid FROM fts WHERE fts MATCH ? "
                    "AND EXISTS (SELECT 1 FROM chunks WHERE id = fts.rowid) ORDER BY rank LIMIT ?",
                    (fts_query(q), pool))
        return [r[0] for r in cur.fetchall()]
    except (ValueError, sqlite3.DatabaseError) as e:
        print(f"recall: keyword ranking unavailable ({e}); using unranked keywords.",
              file=sys.stderr)
    try:
        cur.execute("SELECT rowid FROM fts WHERE fts MATCH ? "
                    "AND EXISTS (SELECT 1 FROM chunks WHERE id = fts.rowid) LIMIT ?",
                    (fts_query(q), pool))
        return [r[0] for r in cur.fetchall()]
    except (ValueError, sqlite3.DatabaseError) as e:
        print(f"recall: keyword arm unavailable ({e}); semantic-only.", file=sys.stderr)
        return []

def _caller_label(caller=None):
    """Who ran this search: --caller, then RECALL_CALLER, else "unknown".
    This is attribution for the log, not authentication: any caller can set it."""
    label = (caller or _env("RECALL_CALLER") or "unknown").strip()
    return label[:64] or "unknown"

def _log_query(record):
    """Append one search to the local query log. The log is a debugging aid:
    any failure here is reported on stderr and never fails the search."""
    if not QUERY_LOG:
        return
    try:
        os.makedirs(os.path.dirname(QUERY_LOG), exist_ok=True)
        if os.path.exists(QUERY_LOG) and os.path.getsize(QUERY_LOG) >= QUERY_LOG_MAX_BYTES:
            os.replace(QUERY_LOG, QUERY_LOG + ".1")
        fd = os.open(QUERY_LOG, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError as error:
        print(f"recall: query log unavailable ({error}).", file=sys.stderr)

def cmd_recall(q, k=5, pool=20, mode=None, caller=None):
    import time
    started = time.time()
    _require_reader_snapshot()
    con, cur = connect()
    mode = (mode or RETRIEVAL_MODE)
    record = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(started)),
        "caller": _caller_label(caller), "query": q, "k": k, "mode": mode, "hits": [],
    }
    # vector ranking: exact brute-force cosine scan (libSQL native fn). If the
    # embedder is unreachable, degrade to keyword-only instead of crashing.
    vec_ids, best_sim = [], None
    try:
        qv = str(embed(q, is_query=True))
        cur.execute("""SELECT id, vector_distance_cos(emb, vector32(?)) AS d FROM chunks
                       ORDER BY d LIMIT ?""", (qv, pool))
        rows = cur.fetchall()
        vec_ids = [r[0] for r in rows]
        if rows:
            best_sim = 1 - rows[0][1]     # cosine similarity of the closest chunk
    except EmbedUnavailable as e:
        print(f"recall: embedder unavailable ({e}); falling back to keyword-only.",
              file=sys.stderr)
    record["best_sim"] = round(best_sim, 4) if best_sim is not None else None
    # keyword ranking is always computed: V+K tagging, hybrid fusion, and the sole
    # signal when the embedder is down.
    fts_ids = _fts_ids(cur, q, pool)
    if mode == "hybrid" or not vec_ids:
        # reciprocal rank fusion (or keyword-only when the embedder is down)
        scores = {}
        for rank, cid in enumerate(vec_ids):
            scores[cid] = scores.get(cid, 0) + 1.0 / (RRF_K + rank)
        for rank, cid in enumerate(fts_ids):
            scores[cid] = scores.get(cid, 0) + 1.0 / (RRF_K + rank)
        ranked = sorted(scores, key=scores.get, reverse=True)
    else:
        # vector mode: cosine order is authoritative
        ranked = vec_ids
    top = ranked[:k]
    if not top:
        print("(no matches)")
        record["ms"] = round((time.time() - started) * 1000)
        _log_query(record)
        return
    if best_sim is not None and best_sim < LOW_CONFIDENCE_SIM:
        print(f"note: low confidence (best match {best_sim:.2f}); "
              f"the answer may not be in the index.")
    cols = _chunk_select_columns(cur)
    shown = set()
    for position, cid in enumerate(ranked):
        # past the caller's own k: only fill up to MIN_RESULTS, one short row per new note
        extra = position >= len(top)
        if extra and len(record["hits"]) >= MIN_RESULTS:
            break
        cur.execute(f"SELECT {cols} FROM chunks WHERE id=?", (cid,))
        source, path, rel, line, txt = cur.fetchall()[0]
        cite = _citation(source, path, rel)
        if extra and path in shown:     # by path: two sources may share a label
            continue
        shown.add(path)
        snippet = _snippet(txt, q, width=EXTRA_WIDTH) if extra else _snippet(txt, q)
        tag = "V+K" if cid in vec_ids and cid in fts_ids else ("V" if cid in vec_ids else "K")
        print(f"[{tag}] {cite}:{line}\n    {snippet}\n")
        record["hits"].append({
            "cite": f"{cite}:{line}", "tag": tag,
            "vec_rank": vec_ids.index(cid) + 1 if cid in vec_ids else None,
            "fts_rank": fts_ids.index(cid) + 1 if cid in fts_ids else None,
            **({"extra": True} if extra else {}),
        })
    record["ms"] = round((time.time() - started) * 1000)
    _log_query(record)

def _display_endpoint(url):
    """Sanitized embedder endpoint for `stats`: scheme://host[:port]/path only.
    Drops userinfo, query strings, and fragments so tokens never surface."""
    parsed = urlsplit(url)
    host = parsed.hostname or "unknown"
    port = f":{parsed.port}" if parsed.port else ""
    return f"{parsed.scheme}://{host}{port}{parsed.path}"

def cmd_stats():
    role = "reader" if READ_ONLY else "writer"
    print(f"db={DB_PATH}")
    print(f"role={role}")
    print(f"retrieval_mode={RETRIEVAL_MODE}")
    print(f"embedder={_display_endpoint(EMBED_URL)}")
    if READ_ONLY and not os.path.exists(DB_PATH):
        print("snapshot=missing (the writer must publish and file-sync must finish)")
        print("files=unavailable chunks=unavailable size=0KB")
        return
    con, cur = connect()
    cur.execute("SELECT COUNT(*),COUNT(DISTINCT path) FROM chunks")
    c, f = cur.fetchall()[0]
    sz = os.path.getsize(DB_PATH) if os.path.exists(DB_PATH) else 0
    print(f"files={f} chunks={c} size={sz/1024:.0f}KB")
    if PUBLISH_PATH:
        pub_sz = os.path.getsize(PUBLISH_PATH) if os.path.exists(PUBLISH_PATH) else 0
        print(f"publish_path={PUBLISH_PATH} ({pub_sz/1024:.0f}KB)")

# ---- cli --------------------------------------------------------------------
def _cli(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd_or_query")
    ap.add_argument("rest", nargs="*")
    ap.add_argument("-k", type=int, default=5)
    ap.add_argument("--rebuild", action="store_true")
    ap.add_argument("--vector", action="store_true",
                    help="force vector-only ranking for this query")
    ap.add_argument("--hybrid", action="store_true",
                    help="force RRF hybrid (vector+keyword) ranking for this query")
    ap.add_argument("--publish", action="store_true")
    ap.add_argument("--source", default="cli")
    ap.add_argument("--title")
    ap.add_argument("--caller",
                    help="label written to the query log (default: $RECALL_CALLER)")
    ap.add_argument("--stdin", action="store_true",
                    help="read add text from standard input")
    args = ap.parse_args(argv)
    if args.vector and args.hybrid:
        ap.error("--vector and --hybrid are mutually exclusive")
    if args.stdin and args.cmd_or_query != "add":
        ap.error("--stdin is only valid with add")
    mode = "vector" if args.vector else ("hybrid" if args.hybrid else None)

    if args.cmd_or_query == "index":
        changed = cmd_index(rebuild=args.rebuild)
        if args.publish and (changed > 0 or args.rebuild or _snapshot_needs_publish()):
            cmd_publish()
    elif args.cmd_or_query == "publish":
        cmd_publish()
    elif args.cmd_or_query == "add":
        if args.stdin and args.rest:
            ap.error("add --stdin does not accept positional text")
        text = sys.stdin.read() if args.stdin else " ".join(args.rest)
        cmd_add(text, source=args.source, title=args.title, publish=args.publish)
    elif args.cmd_or_query == "stats":
        cmd_stats()
    else:
        extra = {"caller": args.caller} if args.caller else {}
        cmd_recall(" ".join([args.cmd_or_query, *args.rest]), k=args.k, mode=mode, **extra)


if __name__ == "__main__":
    _cli()

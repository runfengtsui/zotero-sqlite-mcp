#!/usr/bin/env python3
"""Read-only MCP server for a local Zotero SQLite library.

Never writes to the Zotero database. Reads use a private snapshot of
zotero.sqlite (+ WAL when present) so a stale lock or a running Zotero
cannot break reads. Full text is extracted from local PDF/HTML attachments.
"""

from __future__ import annotations

import hashlib
import html as html_lib
import importlib.util
import os
import re
import shutil
import sqlite3
import tempfile
import time
from contextlib import closing, contextmanager

from mcp.server.fastmcp import FastMCP

def _default_data_dir() -> str:
    """Find the Zotero data directory across common platform layouts."""
    home = os.path.expanduser("~")
    candidates = [
        os.environ.get("ZOTERO_DATA_DIR"),
        os.path.join(home, "Zotero"),
        os.path.join(home, "snap", "zotero-snap", "common", "Zotero"),
        os.path.join(os.environ.get("APPDATA", ""), "Zotero"),
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Zotero"),
    ]
    for path in candidates:
        if path and os.path.isfile(os.path.join(path, "zotero.sqlite")):
            return path
    return candidates[1]


DATA_DIR = _default_data_dir()
ZOTERO_DB = os.path.join(DATA_DIR, "zotero.sqlite")
STORAGE_DIR = os.path.join(DATA_DIR, "storage")
FULLTEXT_CACHE = os.path.join(
    os.environ.get("XDG_CACHE_HOME")
    or os.environ.get("LOCALAPPDATA")
    or os.path.join(os.path.expanduser("~"), ".cache"),
    "zotero-sqlite-mcp",
    "fulltext",
)
SNAPSHOT_MIN_INTERVAL = float(os.environ.get("ZOTERO_SNAPSHOT_MIN_INTERVAL", "5"))

mcp = FastMCP("Zotero Local")

_snapshot_state: dict[str, tuple[float, int, int, str]] = {}


@contextmanager
def _read_db(path: str):
    """Yield a read-only connection to a private snapshot of the database.

    A private copy avoids "database is locked" from stale -shm locks left by
    Zotero, and still sees committed WAL data. Refresh at most every N seconds.
    """
    if not os.path.isfile(path):
        raise RuntimeError(f"Database not found: {path}")
    now = time.time()
    mtime = os.path.getmtime(path)
    size = os.path.getsize(path)
    st = _snapshot_state.get(path)
    need_refresh = (
        st is None
        or (now - st[0]) >= SNAPSHOT_MIN_INTERVAL
        or st[1] != size
        or st[2] != mtime
    )
    if need_refresh:
        tmpdir = tempfile.mkdtemp(prefix="zotero-mcp-")
        dst = os.path.join(tmpdir, "zotero.sqlite")
        shutil.copyfile(path, dst)
        for suffix in ("-wal", "-shm"):
            side = path + suffix
            if os.path.isfile(side) and os.path.getsize(side) > 0:
                try:
                    shutil.copyfile(side, dst + suffix)
                except OSError:
                    pass
        old = st[3] if st else None
        _snapshot_state[path] = (now, size, mtime, tmpdir)
        if old and old != tmpdir:
            shutil.rmtree(old, ignore_errors=True)
    con = sqlite3.connect(
        f"file:{_snapshot_state[path][3]}/zotero.sqlite?mode=ro", uri=True, timeout=5
    )
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA query_only=ON")
    try:
        yield con
    finally:
        con.close()


def _strip_html(text: str | None) -> str:
    text = html_lib.unescape(re.sub(r"<[^>]+>", " ", text or ""))
    return re.sub(r"\s+", " ", text).strip()


def _item_row(con: sqlite3.Connection, item_key: str) -> sqlite3.Row | None:
    return con.execute(
        """
        SELECT i.itemID, i.key, it.typeName, i.dateAdded, i.dateModified
        FROM items i
        JOIN itemTypes it ON it.itemTypeID = i.itemTypeID
        WHERE i.key = ? AND i.libraryID = 1
        """,
        (item_key,),
    ).fetchone()


def _fields(con: sqlite3.Connection, item_id: int) -> dict[str, str]:
    rows = con.execute(
        """
        SELECT f.fieldName AS name, dv.value AS value
        FROM itemData d
        JOIN fields f ON f.fieldID = d.fieldID
        JOIN itemDataValues dv ON dv.valueID = d.valueID
        WHERE d.itemID = ?
        ORDER BY f.fieldName
        """,
        (item_id,),
    ).fetchall()
    return {r["name"]: r["value"] for r in rows}


def _creators(con: sqlite3.Connection, item_id: int) -> list[str]:
    rows = con.execute(
        """
        SELECT c.firstName, c.lastName, ct.creatorType
        FROM itemCreators ic
        JOIN creators c ON c.creatorID = ic.creatorID
        LEFT JOIN creatorTypes ct ON ct.creatorTypeID = ic.creatorTypeID
        WHERE ic.itemID = ?
        ORDER BY ic.orderIndex
        """,
        (item_id,),
    ).fetchall()
    result = []
    for r in rows:
        if r["lastName"] and r["firstName"]:
            name = f"{r['lastName']}, {r['firstName']}"
        else:
            name = r["lastName"] or r["firstName"] or "Unknown"
        result.append(f"{name} [{r['creatorType'] or 'creator'}]")
    return result


def _tags(con: sqlite3.Connection, item_id: int) -> list[str]:
    return [
        r[0]
        for r in con.execute(
            """
            SELECT t.name FROM itemTags it
            JOIN tags t ON t.tagID = it.tagID
            WHERE it.itemID = ? ORDER BY t.name
            """,
            (item_id,),
        )
    ]


def _collections(con: sqlite3.Connection, item_id: int) -> list[str]:
    return [
        r[0]
        for r in con.execute(
            """
            SELECT c.collectionName FROM collectionItems ci
            JOIN collections c ON c.collectionID = ci.collectionID
            WHERE ci.itemID = ? ORDER BY c.collectionName
            """,
            (item_id,),
        )
    ]


def _attachment_rows(con: sqlite3.Connection, item_id: int) -> list[sqlite3.Row]:
    return con.execute(
        """
        SELECT i.key, i.itemID, ia.path, ia.contentType, ia.linkMode
        FROM itemAttachments ia
        JOIN items i ON i.itemID = ia.itemID
        WHERE ia.parentItemID = ?
        ORDER BY (ia.contentType = 'application/pdf') DESC, ia.linkMode DESC
        """,
        (item_id,),
    ).fetchall()


def _resolve_path(path: str, att_key: str | None = None) -> str | None:
    """Resolve a Zotero attachment path to a real local file.

    Zotero 7 layout is storage/<attachmentKey>/<filename>; older/synced
    libraries sometimes use storage/<filename>. Try both.
    """
    path = (path or "").strip()
    if not path:
        return None
    if path.startswith("http"):
        return None
    if path.startswith("storage:"):
        path = path[len("storage:") :]
    candidates = []
    if att_key:
        candidates.append(os.path.join(STORAGE_DIR, att_key, os.path.basename(path)))
    candidates.append(os.path.join(STORAGE_DIR, path))
    candidates.append(path)
    for c in candidates:
        if os.path.isfile(c):
            return c
    return candidates[0] if candidates else None


def _attachments(con: sqlite3.Connection, item_id: int) -> list[str]:
    result = []
    for r in _attachment_rows(con, item_id):
        path = r["path"] or ""
        local = _resolve_path(path, r["key"])
        if local and os.path.isfile(local):
            result.append(f"{local} ({r['contentType'] or 'file'}, key={r['key']})")
        else:
            result.append(f"{path} ({r['contentType'] or 'link'}, key={r['key']})")
    return result


def _notes(con: sqlite3.Connection, item_id: int) -> list[str]:
    rows = con.execute(
        "SELECT title, note FROM itemNotes WHERE parentItemID = ? ORDER BY title",
        (item_id,),
    ).fetchall()
    return [f"{_strip_html(r['title']) or 'Note'}: {_strip_html(r['note'])}" for r in rows]


def _format_item(
    con: sqlite3.Connection,
    item_key: str,
    abstract_limit: int | None = None,
) -> str:
    row = _item_row(con, item_key)
    if row is None:
        return f"No local item found with key: {item_key}"

    fields = _fields(con, row["itemID"])
    lines = [
        f"Title: {fields.get('title', 'Untitled')}",
        f"Key: {row['key']}",
        f"Type: {row['typeName']}",
        f"Date: {fields.get('date', 'No date')}",
    ]

    creators = _creators(con, row["itemID"])
    if creators:
        lines.append("Authors: " + "; ".join(creators))

    for label, keys in (
        ("Publication", ("publicationTitle", "proceedingsTitle", "bookTitle", "university")),
        ("Volume/Issue/Pages", ("volume", "issue", "pages")),
        ("DOI", ("DOI",)),
        ("URL", ("url",)),
    ):
        values = [fields[k] for k in keys if fields.get(k)]
        if values:
            lines.append(f"{label}: " + " | ".join(values))

    abstract = fields.get("abstractNote", "")
    if abstract:
        if abstract_limit and len(abstract) > abstract_limit:
            abstract = abstract[:abstract_limit].rstrip() + " …"
        lines.append(f"Abstract: {abstract}")

    tags = _tags(con, row["itemID"])
    if tags:
        lines.append("Tags: " + ", ".join(tags))

    collections = _collections(con, row["itemID"])
    if collections:
        lines.append("Collections: " + " / ".join(collections))

    attachments = _attachments(con, row["itemID"])
    if attachments:
        lines.append("Attachments:\n  - " + "\n  - ".join(attachments))

    notes = _notes(con, row["itemID"])
    if notes:
        lines.append("Notes:\n  - " + "\n  - ".join(notes))

    return "\n".join(lines)


def _search(con, query: str, mode: str, limit: int) -> tuple[list[str], int]:
    tokens = [t for t in re.split(r"\s+", query.strip()) if t]
    if not tokens:
        return [], 0
    clauses: list[str] = []
    params: list[str] = []
    for token in tokens:
        p = f"%{token}%"
        if mode == "titleCreatorYear":
            clauses.append("""(
              EXISTS (SELECT 1 FROM itemData d JOIN itemDataValues dv ON dv.valueID=d.valueID JOIN fields f ON f.fieldID=d.fieldID
                      WHERE d.itemID=i.itemID AND f.fieldName IN ('title','date','publicationTitle','proceedingsTitle','bookTitle') AND dv.value LIKE ?)
              OR EXISTS (SELECT 1 FROM itemCreators ic JOIN creators c ON c.creatorID=ic.creatorID
                      WHERE ic.itemID=i.itemID AND (c.lastName LIKE ? OR c.firstName LIKE ?))
            )""")
            params.extend([p] * 3)
        else:
            clauses.append("""(
              EXISTS (SELECT 1 FROM itemData d JOIN itemDataValues dv ON dv.valueID=d.valueID WHERE d.itemID=i.itemID AND dv.value LIKE ?)
              OR EXISTS (SELECT 1 FROM itemCreators ic JOIN creators c ON c.creatorID=ic.creatorID WHERE ic.itemID=i.itemID AND (c.lastName LIKE ? OR c.firstName LIKE ?))
              OR EXISTS (SELECT 1 FROM itemTags it JOIN tags t ON t.tagID=it.tagID WHERE it.itemID=i.itemID AND t.name LIKE ?)
              OR EXISTS (SELECT 1 FROM itemNotes n WHERE n.parentItemID=i.itemID AND n.note LIKE ?)
            )""")
            params.extend([p] * 5)
    where = ("i.libraryID=1 AND it.typeName NOT IN ('attachment','annotation','note','feedItem') AND "
             + " AND ".join(clauses))
    total = con.execute(f"SELECT COUNT(*) FROM items i JOIN itemTypes it ON it.itemTypeID=i.itemTypeID WHERE {where}", params).fetchone()[0]
    rows = con.execute(f"""SELECT i.key FROM items i JOIN itemTypes it ON it.itemTypeID=i.itemTypeID
        WHERE {where} ORDER BY i.dateModified DESC, i.dateAdded DESC LIMIT ?""", [*params, limit]).fetchall()
    return [r["key"] for r in rows], total


def _clean_text(text: str) -> str:
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffd]", "", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _extract_pdf_inspector(path: str) -> str:
    """Fast Rust parser: classification + structured Markdown, no OCR/models."""
    import pdf_inspector
    result = pdf_inspector.process_pdf(path)
    if not result.markdown:
        raise RuntimeError(f"pdf-inspector produced no text (type={result.pdf_type})")
    return _clean_text(result.markdown)


def _extract_pdf_pymupdf(path: str) -> str:
    """PyMuPDF layout-preserving text with page markers and TOC when present."""
    import pymupdf
    doc = pymupdf.open(path)
    try:
        parts = []
        toc = doc.get_toc()
        if toc:
            lines = ["Document outline:"]
            for level, title, page in toc[:80]:
                lines.append(f"{'  ' * (level - 1)}- {title} (p.{page})")
            parts.append("\n".join(lines))
        for i, page in enumerate(doc, 1):
            parts.append(f"\n<!-- Page {i} -->\n{page.get_text('text')}")
        return _clean_text("\n".join(parts))
    finally:
        doc.close()


def _looks_cjk(path: str, sample_pages: int = 3) -> bool:
    """Quick check whether a PDF likely contains Chinese text (via PyMuPDF)."""
    try:
        import pymupdf
        doc = pymupdf.open(path)
        try:
            sample = "".join(doc[i].get_text("text") for i in range(min(sample_pages, len(doc))))
            return len(re.findall(r"[一-鿿]", sample)) > 20
        finally:
            doc.close()
    except Exception:
        return False


def _quality_ok(text: str) -> bool:
    """Reject extractions that are empty or severely garbled."""
    if len(text.strip()) < 50:
        return False
    return text.count("\ufffd") < len(text) * 0.02


def _extract_pdf(path: str, engine: str = "auto") -> tuple[str, str]:
    """Extract PDF text with quality-checked fallback. Returns (text, engine_used).

    auto chooses by content:
      - CJK-heavy PDFs: pymupdf only
      - other PDFs: inspector -> pymupdf
    A candidate is rejected if empty/blank or >2% replacement characters.
    """
    if engine == "auto":
        order = ["pymupdf"] if _looks_cjk(path) else ["inspector", "pymupdf"]
    else:
        order = {
            "inspector": ["inspector"],
            "pymupdf": ["pymupdf"],
        }.get(engine, ["pymupdf", "inspector"])
    errors = []
    candidates = []
    for name in order:
        try:
            text = _extract_pdf_inspector(path) if name == "inspector" else _extract_pdf_pymupdf(path)
            if _quality_ok(text):
                return text, name
            candidates.append((len(text), text))
            errors.append(f"{name}: low quality (len={len(text)}, garbled={text.count(chr(0xfffd))})")
        except Exception as e:
            errors.append(f"{name}: {str(e)[:120]}")
    if candidates:
        best = max(candidates, key=lambda x: x[0])
        return best[1], "degraded"
    raise RuntimeError("; ".join(errors))


def _extract_html(path: str) -> str:
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        raw = f.read()
    raw = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", raw)
    raw = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</h[1-6]>", "\n", raw)
    text = html_lib.unescape(re.sub(r"<[^>]+>", " ", raw))
    return re.sub(r"[ \t]+", " ", re.sub(r"\n{3,}", "\n\n", text)).strip()


def _cached_fulltext(item_key: str, att_key: str, path: str, content_type: str, engine: str = "auto") -> tuple[str, str]:
    """Return (text, engine_used), cached separately per engine."""
    os.makedirs(FULLTEXT_CACHE, exist_ok=True)
    stat = os.stat(path)
    sig = hashlib.sha1(f"{att_key}|{path}|{stat.st_size}|{int(stat.st_mtime)}".encode()).hexdigest()[:16]
    cache_file = os.path.join(FULLTEXT_CACHE, f"{item_key}-{sig}-{engine}.txt")
    meta_file = cache_file + ".engine"
    if os.path.isfile(cache_file):
        used = engine
        if os.path.isfile(meta_file):
            with open(meta_file, "r", encoding="utf-8") as f:
                used = f.read().strip()
        with open(cache_file, "r", encoding="utf-8") as f:
            return f.read(), used
    if "pdf" in (content_type or "").lower() or path.lower().endswith(".pdf"):
        text, used = _extract_pdf(path, engine)
    else:
        text, used = _extract_html(path), "html"
    with open(cache_file, "w", encoding="utf-8") as f:
        f.write(text)
    with open(meta_file, "w", encoding="utf-8") as f:
        f.write(used)
    return text, used


@mcp.tool()
def zotero_search_items(query: str, mode: str = "everything", limit: int = 20) -> str:
    """Search the local Zotero library; results include title, authors and abstract excerpt.

    mode='titleCreatorYear' searches titles, dates, publications and creators.
    mode='everything' also searches abstracts, tags and notes. limit capped at 100.
    """
    if mode not in ("titleCreatorYear", "everything"):
        return "mode must be 'titleCreatorYear' or 'everything'"
    try:
        limit = max(1, min(int(limit), 100))
    except (TypeError, ValueError):
        limit = 20
    with _read_db(ZOTERO_DB) as con:
        keys, total = _search(con, query, mode, limit)
        blocks = [_format_item(con, k, abstract_limit=300) for k in keys]
    if not blocks:
        return f"No local Zotero items found for {query!r}."
    return f"Found {total} local match(es); showing {len(blocks)}.\n\n" + "\n\n---\n\n".join(blocks)


@mcp.tool()
def zotero_item_metadata(item_key: str) -> str:
    """Get complete metadata, abstract, tags, collections and attachment paths for one item."""
    with _read_db(ZOTERO_DB) as con:
        return _format_item(con, item_key.strip())


@mcp.tool()
def zotero_get_fulltext(
    item_key: str,
    start: int = 1,
    limit: int = 0,
    engine: str = "auto",
) -> str:
    """Read full text of a paper's local PDF/HTML attachment (for summarization).

    engine='auto' (default) uses PyMuPDF for Chinese PDFs, pdf-inspector for others.
    Use 'inspector' / 'pymupdf' to force one for quality comparison.
    start/limit select chunks of about 12000 characters; limit=0 returns all.
    The response states which engine produced the text.
    """
    try:
        start = max(1, int(start))
        limit = max(0, int(limit))
    except (TypeError, ValueError):
        start, limit = 1, 0
    if engine not in ("auto", "inspector", "pymupdf"):
        return "engine must be one of: auto, inspector, pymupdf"
    with _read_db(ZOTERO_DB) as con:
        row = _item_row(con, item_key.strip())
        if row is None:
            return f"No local item found with key: {item_key}"
        atts = con.execute(
            """SELECT i.key AS k, ia.path, ia.contentType
               FROM itemAttachments ia JOIN items i ON i.itemID=ia.itemID
               WHERE ia.parentItemID=? ORDER BY (ia.contentType LIKE '%pdf%') DESC""",
            (row["itemID"],),
        ).fetchall()
    if not atts:
        return f"No attachments found for {item_key}."
    diagnostics: list[str] = []
    for att in atts:
        path = att["path"] or ""
        if path.strip().startswith("http"):
            diagnostics.append(f"linked URL (not a local file): {path}")
            continue
        full = _resolve_path(path, att["k"])
        if not full or not os.path.isfile(full):
            diagnostics.append(f"file not downloaded: {os.path.basename(path)}")
            continue
        try:
            text, used_engine = _cached_fulltext(
                item_key.strip(), att["k"], full, att["contentType"] or "", engine
            )
        except Exception as e:
            diagnostics.append(f"extraction failed for {os.path.basename(full)}: {e}")
            continue
        if not text:
            diagnostics.append(f"empty text: {os.path.basename(full)}")
            continue
        total = len(text)
        if limit:
            chunk = 12000
            begin = (start - 1) * chunk
            text = text[begin:begin + limit * chunk]
            header = (f"Full text from {os.path.basename(full)} — engine={used_engine} — "
                      f"chars {begin+1}-{min(begin+len(text), total)} of {total}\n\n")
        else:
            header = (f"Full text from {os.path.basename(full)} — engine={used_engine} — "
                      f"{total} chars\n\n")
        return header + text
    return "No readable local attachment found for " + item_key + ".\n" + "\n".join(diagnostics)


@mcp.tool()
def zotero_list_attachments(item_key: str) -> str:
    """List local attachment file paths for one item, with keys usable for reading."""
    with _read_db(ZOTERO_DB) as con:
        row = _item_row(con, item_key.strip())
        if row is None:
            return f"No local item found with key: {item_key}"
        lines = _attachments(con, row["itemID"])
    if not lines:
        return f"No attachments for {item_key}."
    return f"Attachments for {item_key}:\n  - " + "\n  - ".join(lines)


@mcp.tool()
def zotero_library_status() -> str:
    """Report local library statistics and fulltext cache status."""
    with _read_db(ZOTERO_DB) as con:
        total = con.execute("SELECT COUNT(*) FROM items WHERE libraryID=1").fetchone()[0]
        regular = con.execute("""SELECT COUNT(*) FROM items i JOIN itemTypes it ON it.itemTypeID=i.itemTypeID
            WHERE i.libraryID=1 AND it.typeName NOT IN ('attachment','annotation','note')""").fetchone()[0]
        abstracts = con.execute("""SELECT COUNT(*) FROM itemData d JOIN fields f ON f.fieldID=d.fieldID
            WHERE f.fieldName='abstractNote'""").fetchone()[0]
        pdfs = con.execute("SELECT COUNT(*) FROM itemAttachments WHERE contentType LIKE '%pdf%'").fetchone()[0]
    cached = len([f for f in os.listdir(FULLTEXT_CACHE) if f.endswith('.txt')]) if os.path.isdir(FULLTEXT_CACHE) else 0
    engines = ["inspector" if importlib.util.find_spec("pdf_inspector") else None,
               "pymupdf" if importlib.util.find_spec("pymupdf") else None]
    engines = [e for e in engines if e]
    return (f"Local Zotero database: {ZOTERO_DB}\nItems: {total} ({regular} regular)\n"
            f"Abstracts: {abstracts}\nPDF attachments: {pdfs}\nCached full texts: {cached}\n"
            f"PDF engines available: {', '.join(engines)} (auto: CJK papers -> pymupdf, others -> inspector)\n"
            f"Read-only: yes (snapshot + PRAGMA query_only=ON)")


if __name__ == "__main__":
    mcp.run()

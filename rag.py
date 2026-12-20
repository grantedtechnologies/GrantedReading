"""Local hybrid RAG over Azure Blob (`RAG_CONTAINER`) PDFs.

Downloads PDFs from `RAG_CONTAINER` (cached in `.rag_cache/` by ETag), parses
each known PDF with a document-specific parser, and builds a zero-API-cost
hybrid index (local DistilBERT embeddings + BM25 with Reciprocal Rank Fusion).

Usage:
  python rag.py --build
  python rag.py --build --rebuild
  python rag.py --query "Grade 4 narrative fluency passage"
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import re
import threading
from collections import Counter
from pathlib import Path
from typing import Any

import pymupdf
from dotenv import load_dotenv

try:
    import numpy as np
except ImportError:
    np = None  # slim prod image: fall back to pure-Python BM25

from reading_level.score import lexile_to_grade

load_dotenv(override=True)

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent
CACHE_DIR = PROJECT_ROOT / ".rag_cache"
PDF_DIR = CACHE_DIR / "pdfs"
MANIFEST_PATH = CACHE_DIR / "manifest.json"
CHUNKS_PATH = CACHE_DIR / "chunks.json"
EMBEDDINGS_PATH = CACHE_DIR / "embeddings.npy"

EMBED_MODEL_NAME = "distilbert-base-uncased"
RRF_K = 60
GRADE_BOOST = 0.04  # RRF boost so grade-matched passages beat generic cover pages

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_GRADE_QUERY_RE = re.compile(
    r"\b(?:grade\s*(\d{1,2}|k)|(\d{1,2})(?:st|nd|rd|th)\s+grade|kindergarten)\b",
    re.IGNORECASE,
)

# In-memory singletons so repeated LLM calls don't reload the index or model.
_state_lock = threading.Lock()
_cached_chunks: list[dict[str, Any]] | None = None
_cached_embeddings: np.ndarray | None = None
_cached_bm25: dict[str, Any] | None = None
_embed_tokenizer = None
_embed_model = None


# ---------------------------------------------------------------------------
# 1. AZURE BLOB SYNC (ETag-cached)
# ---------------------------------------------------------------------------

def _get_container_client():
    from azure.storage.blob import BlobServiceClient

    conn_str = (os.getenv("AZURE_STORAGE_CONNECTION_STRING") or "").strip()
    container = (os.getenv("RAG_CONTAINER") or "").strip()
    if not conn_str or not container:
        raise RuntimeError(
            "RAG requires AZURE_STORAGE_CONNECTION_STRING and RAG_CONTAINER in .env"
        )
    service = BlobServiceClient.from_connection_string(conn_str)
    return service.get_container_client(container)


def sync_blobs(*, force: bool = False) -> tuple[list[Path], bool]:
    """Sync blobs from RAG_CONTAINER into .rag_cache/pdfs/.

    Returns (local_paths, changed) where `changed` is True if any file was
    added, updated, or removed since the last manifest.
    """
    PDF_DIR.mkdir(parents=True, exist_ok=True)
    old_manifest: dict[str, str] = {}
    if MANIFEST_PATH.is_file() and not force:
        try:
            old_manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            old_manifest = {}

    container = _get_container_client()
    new_manifest: dict[str, str] = {}
    local_paths: list[Path] = []
    changed = force

    for blob in container.list_blobs():
        name = blob.name
        etag = str(blob.etag or blob.last_modified or "")
        new_manifest[name] = etag
        dest = PDF_DIR / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        local_paths.append(dest)

        if force or old_manifest.get(name) != etag or not dest.is_file():
            logger.info("Downloading RAG blob: %s", name)
            data = container.download_blob(name).readall()
            dest.write_bytes(data)
            changed = True

    if set(old_manifest.keys()) != set(new_manifest.keys()):
        changed = True

    MANIFEST_PATH.write_text(
        json.dumps(new_manifest, indent=2, sort_keys=True),
        encoding="utf-8",
    )
    return sorted(local_paths), changed


# ---------------------------------------------------------------------------
# 2. DOCUMENT-SPECIFIC PDF PARSERS
# ---------------------------------------------------------------------------

def _clean_whitespace(text: str) -> str:
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _chunk_text_words(text: str, *, max_words: int = 240, overlap: int = 40) -> list[str]:
    words = text.split()
    if len(words) <= max_words:
        return [text.strip()] if text.strip() else []
    chunks = []
    step = max(1, max_words - overlap)
    for start in range(0, len(words), step):
        piece = " ".join(words[start : start + max_words]).strip()
        if piece:
            chunks.append(piece)
        if start + max_words >= len(words):
            break
    return chunks


def _parse_practice_passages(pdf_path: Path) -> list[dict[str, Any]]:
    """Parser for `Practice Passages by Lexile Level.pdf`.

    Splits on `Lexile: NNN` headers, strips Texas fluency footers and page
    numbers, and attaches lexile + derived grade metadata.
    """
    doc = pymupdf.open(pdf_path)
    full_lines: list[str] = []
    for page in doc:
        for line in page.get_text("text").splitlines():
            s = line.strip()
            if not s:
                continue
            if re.search(r"Texas Middle School Fluency", s, re.I):
                continue
            if re.match(r"^\d+$", s):
                continue
            if "........" in s:  # TOC dotted leaders
                continue
            full_lines.append(s)

    chunks: list[dict[str, Any]] = []
    lexile_re = re.compile(r"^Lexile:\s*(\d+)\s*$", re.I)
    i = 0
    while i < len(full_lines):
        m = lexile_re.match(full_lines[i])
        if not m:
            i += 1
            continue
        lexile = int(m.group(1))
        grade = round(lexile_to_grade(lexile))

        # Look 1-2 lines above for Title / TCLD Title.
        title = ""
        for back in (1, 2):
            if i - back >= 0:
                cand = full_lines[i - back]
                if cand.lower().startswith("tcld title:"):
                    title = cand.split(":", 1)[1].strip()
                    break
                if len(cand) < 80 and not cand.endswith("."):
                    title = cand

        # Collect body lines until the next Lexile header.
        j = i + 1
        body_lines: list[str] = []
        while j < len(full_lines) and not lexile_re.match(full_lines[j]):
            line = full_lines[j]
            if line.lower().startswith(("source:", "tcld title:")):
                j += 1
                continue
            body_lines.append(line)
            j += 1

        # Trim trailing title of the next passage if it got pulled in.
        if j < len(full_lines) and body_lines and len(body_lines[-1]) < 80 and not body_lines[-1].endswith("."):
            body_lines.pop()

        body = _clean_whitespace(" ".join(body_lines))
        if len(body.split()) >= 30:
            for idx, piece in enumerate(_chunk_text_words(body, max_words=260, overlap=30)):
                chunks.append(
                    {
                        "source": pdf_path.name,
                        "doc_type": "passage",
                        "title": title or f"Lexile {lexile} passage",
                        "lexile": lexile,
                        "grade": grade,
                        "grade_min": grade,
                        "grade_max": grade,
                        "text": f"[{title or 'Practice Passage'} | Lexile {lexile} | Grade {grade}] {piece}",
                        "part": idx,
                    }
                )
        i = j
    return chunks


def _parse_powerup_fluency(pdf_path: Path) -> list[dict[str, Any]]:
    """Parser for `PowerUp_Fluency_Passage_Pack_Grade-Level.pdf`.

    Groups multi-page passages by title, strips running line-by-line word-count
    numbers and boilerplate headers, and attaches grade range metadata.
    """
    doc = pymupdf.open(pdf_path)
    grade_re = re.compile(r"^GRADE\s+(\d+)(?:\s*[-–]\s*(\d+))?$", re.I)
    wc_re = re.compile(r"^WORD COUNT:\s*\d+$", re.I)
    boilerplate = {
        "grade-level | fluency",
        "oral reading passages",
        "continued on next page",
    }

    passages: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None

    for page_idx in range(4, len(doc)):  # pages 1-4 are cover + TOC
        lines = [ln.strip() for ln in doc[page_idx].get_text("text").splitlines() if ln.strip()]
        if not lines:
            continue

        page_title = None
        g_min = g_max = None
        body_lines: list[str] = []

        for idx, line in enumerate(lines):
            low = line.lower()
            if low in boilerplate or wc_re.match(line):
                continue
            if re.match(r"^\d+$", line):  # running word counts & page numbers
                continue
            gm = grade_re.match(line)
            if gm:
                g_min = int(gm.group(1))
                g_max = int(gm.group(2) or gm.group(1))
                # Title is usually the all-caps line right before GRADE X-Y.
                if idx > 0 and lines[idx - 1].isupper() and len(lines[idx - 1]) > 2:
                    page_title = lines[idx - 1].title()
                continue
            if line.isupper() and len(line) < 70 and idx + 1 < len(lines) and grade_re.match(lines[idx + 1]):
                continue
            body_lines.append(line)

        if not body_lines:
            continue

        if page_title and (current is None or current["title"] != page_title):
            if current is not None:
                passages.append(current)
            current = {
                "title": page_title,
                "grade_min": g_min,
                "grade_max": g_max,
                "lines": list(body_lines),
            }
        elif current is not None:
            current["lines"].extend(body_lines)

    if current is not None:
        passages.append(current)

    chunks: list[dict[str, Any]] = []
    for p in passages:
        body = _clean_whitespace(" ".join(p["lines"]))
        if len(body.split()) < 30:
            continue
        g_min = p["grade_min"]
        g_max = p["grade_max"]
        g_mid = round((g_min + g_max) / 2) if g_min is not None and g_max is not None else None
        grade_label = f"Grades {g_min}-{g_max}" if g_min != g_max else f"Grade {g_min}"
        for idx, piece in enumerate(_chunk_text_words(body, max_words=260, overlap=30)):
            chunks.append(
                {
                    "source": pdf_path.name,
                    "doc_type": "passage",
                    "title": p["title"],
                    "grade": g_mid,
                    "grade_min": g_min,
                    "grade_max": g_max,
                    "text": f"[{p['title']} | PowerUp Fluency | {grade_label}] {piece}",
                    "part": idx,
                }
            )
    return chunks


def _parse_lexile_map(pdf_path: Path) -> list[dict[str, Any]]:
    """Parser for `Lexile-Map-for-Reading_8.5x11.pdf`.

    Splits sample texts by `NNNL` markers and attaches Lexile + derived grade.
    """
    doc = pymupdf.open(pdf_path)
    chunks: list[dict[str, Any]] = []
    entry_re = re.compile(r"(?=\b\d{3,4}L\b)")

    for page_num, page in enumerate(doc, start=1):
        text = _clean_whitespace(page.get_text("text"))
        if not text:
            continue
        parts = [p.strip() for p in entry_re.split(text) if len(p.strip().split()) >= 15]
        for idx, part in enumerate(parts):
            m = re.match(r"^(\d{3,4})L\b", part)
            lexile = int(m.group(1)) if m else None
            grade = round(lexile_to_grade(lexile)) if lexile is not None else None
            chunks.append(
                {
                    "source": pdf_path.name,
                    "doc_type": "lexile_map",
                    "title": f"Lexile Map p.{page_num}",
                    "lexile": lexile,
                    "grade": grade,
                    "grade_min": grade,
                    "grade_max": grade,
                    "text": f"[Lexile Map p.{page_num}] {part}",
                    "part": idx,
                }
            )
    return chunks


def _parse_phrase_list(pdf_path: Path) -> list[dict[str, Any]]:
    """Parser for `Accessible-21st-Century-Phrase-List.pdf`."""
    doc = pymupdf.open(pdf_path)
    chunks: list[dict[str, Any]] = []
    for page_num, page in enumerate(doc, start=1):
        text = _clean_whitespace(page.get_text("text"))
        if not text:
            continue
        for idx, piece in enumerate(_chunk_text_words(text, max_words=220, overlap=30)):
            chunks.append(
                {
                    "source": pdf_path.name,
                    "doc_type": "phrase_list",
                    "title": f"21st Century Phrase List p.{page_num}",
                    "grade": None,
                    "grade_min": 1,
                    "grade_max": 12,
                    "text": f"[21st Century Phrase List p.{page_num}] {piece}",
                    "part": idx,
                }
            )
    return chunks


def _parse_tier2_vocab(pdf_path: Path) -> list[dict[str, Any]]:
    """Parser for `Tier-2-vocab-K-12.pdf`.

    Extracts text by grade heading if a text layer exists; falls back to
    pytesseract OCR if installed, or logs a clear warning for image-only PDFs.
    """
    doc = pymupdf.open(pdf_path)
    page_texts = [p.get_text("text").strip() for p in doc]
    if not any(page_texts):
        try:
            import pytesseract
            from PIL import Image
            import io

            page_texts = []
            for p in doc:
                pix = p.get_pixmap(dpi=200)
                img = Image.open(io.BytesIO(pix.tobytes("png")))
                page_texts.append(pytesseract.image_to_string(img).strip())
        except Exception:
            logger.warning(
                "Skipping %s: image-only PDF with no text layer and pytesseract unavailable.",
                pdf_path.name,
            )
            return []

    chunks: list[dict[str, Any]] = []
    grade_heading = re.compile(r"\b(?:kindergarten|grade\s*(\d{1,2}))\b", re.I)
    for page_num, raw in enumerate(page_texts, start=1):
        text = _clean_whitespace(raw)
        if not text:
            continue
        m = grade_heading.search(text[:200])
        grade = None
        if m:
            grade = 0 if "kindergarten" in m.group(0).lower() else int(m.group(1))
        for idx, piece in enumerate(_chunk_text_words(text, max_words=220, overlap=25)):
            chunks.append(
                {
                    "source": pdf_path.name,
                    "doc_type": "vocab",
                    "title": f"Tier 2 Vocab p.{page_num}",
                    "grade": grade,
                    "grade_min": grade,
                    "grade_max": grade,
                    "text": f"[Tier 2 Vocab p.{page_num}] {piece}",
                    "part": idx,
                }
            )
    return chunks


def _parse_generic(path: Path) -> list[dict[str, Any]]:
    """Fallback parser for any future PDF or TXT added to RAG_CONTAINER."""
    chunks: list[dict[str, Any]] = []
    if path.suffix.lower() == ".pdf":
        doc = pymupdf.open(path)
        pages = [(i + 1, p.get_text("text")) for i, p in enumerate(doc)]
    else:
        pages = [(1, path.read_text(encoding="utf-8", errors="ignore"))]

    for page_num, raw in pages:
        text = _clean_whitespace(raw)
        if not text:
            continue
        for idx, piece in enumerate(_chunk_text_words(text, max_words=240, overlap=40)):
            chunks.append(
                {
                    "source": path.name,
                    "doc_type": "reference",
                    "title": f"{path.stem} p.{page_num}",
                    "grade": None,
                    "grade_min": None,
                    "grade_max": None,
                    "text": f"[{path.name} p.{page_num}] {piece}",
                    "part": idx,
                }
            )
    return chunks


def parse_file(path: Path) -> list[dict[str, Any]]:
    """Dispatch to the document-specific parser for known ragdata PDFs."""
    name = path.name.lower()
    if "practice passages by lexile" in name:
        return _parse_practice_passages(path)
    if "powerup_fluency" in name:
        return _parse_powerup_fluency(path)
    if "lexile-map" in name:
        return _parse_lexile_map(path)
    if "phrase-list" in name:
        return _parse_phrase_list(path)
    if "tier-2-vocab" in name:
        return _parse_tier2_vocab(path)
    return _parse_generic(path)


# ---------------------------------------------------------------------------
# 3. LOCAL EMBEDDINGS (DistilBERT) + BM25 HYBRID INDEX
# ---------------------------------------------------------------------------

def _tokenize(text: str) -> list[str]:
    return _TOKEN_RE.findall(text.lower())


def _get_embedder():
    global _embed_tokenizer, _embed_model
    if _embed_model is not None:
        return _embed_tokenizer, _embed_model
    import torch
    from transformers import AutoModel, AutoTokenizer

    _embed_tokenizer = AutoTokenizer.from_pretrained(EMBED_MODEL_NAME)
    _embed_model = AutoModel.from_pretrained(EMBED_MODEL_NAME)
    _embed_model.eval()
    return _embed_tokenizer, _embed_model


def _embed_texts(texts: list[str], *, batch_size: int = 16):
    """Mean-pooled, L2-normalized DistilBERT embeddings, or None if ML libs absent."""
    if np is None:
        return None
    try:
        import torch
        tokenizer, model = _get_embedder()
    except ImportError:
        return None

    vectors = []
    with torch.no_grad():
        for start in range(0, len(texts), batch_size):
            batch = texts[start : start + batch_size]
            enc = tokenizer(
                batch,
                padding=True,
                truncation=True,
                max_length=256,
                return_tensors="pt",
            )
            out = model(**enc).last_hidden_state
            mask = enc["attention_mask"].unsqueeze(-1).float()
            pooled = (out * mask).sum(dim=1) / mask.sum(dim=1).clamp(min=1e-9)
            arr = pooled.cpu().numpy().astype(np.float32)
            norms = np.linalg.norm(arr, axis=1, keepdims=True)
            arr = arr / np.clip(norms, 1e-9, None)
            vectors.append(arr)
    return np.vstack(vectors) if vectors else np.zeros((0, 768), dtype=np.float32)


def _build_bm25(chunks: list[dict[str, Any]]) -> dict[str, Any]:
    doc_tfs: list[dict[str, int]] = []
    doc_lens: list[int] = []
    df: Counter[str] = Counter()
    for ch in chunks:
        toks = _tokenize(ch["text"])
        tf = Counter(toks)
        doc_tfs.append(dict(tf))
        doc_lens.append(len(toks))
        for term in tf:
            df[term] += 1
    avgdl = (sum(doc_lens) / len(doc_lens)) if doc_lens else 1.0
    n = len(chunks)
    idf = {
        term: math.log((n - count + 0.5) / (count + 0.5) + 1.0)
        for term, count in df.items()
    }
    return {"doc_tfs": doc_tfs, "doc_lens": doc_lens, "avgdl": avgdl, "idf": idf}


def _bm25_scores(query: str, bm25: dict[str, Any], k1: float = 1.5, b: float = 0.75) -> list[float]:
    q_terms = _tokenize(query)
    doc_tfs = bm25["doc_tfs"]
    doc_lens = bm25["doc_lens"]
    avgdl = bm25["avgdl"]
    idf = bm25["idf"]
    scores = [0.0] * len(doc_tfs)
    for i, tf in enumerate(doc_tfs):
        dl = doc_lens[i]
        s = 0.0
        for term in q_terms:
            freq = tf.get(term, 0)
            if not freq:
                continue
            denom = freq + k1 * (1.0 - b + b * (dl / avgdl))
            s += idf.get(term, 0.0) * (freq * (k1 + 1.0)) / denom
        scores[i] = s
    return scores


def build_index(*, force: bool = False) -> dict[str, int]:
    """Sync blobs from RAG_CONTAINER and (re)build the local hybrid index."""
    global _cached_chunks, _cached_embeddings, _cached_bm25
    paths, changed = sync_blobs(force=force)
    if not changed and CHUNKS_PATH.is_file():
        chunks = json.loads(CHUNKS_PATH.read_text(encoding="utf-8"))
        return Counter(ch["source"] for ch in chunks)

    all_chunks: list[dict[str, Any]] = []
    for path in paths:
        parsed = parse_file(path)
        logger.info("Parsed %s -> %d chunk(s)", path.name, len(parsed))
        all_chunks.extend(parsed)

    embeddings = _embed_texts([ch["text"] for ch in all_chunks])
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    CHUNKS_PATH.write_text(json.dumps(all_chunks, indent=2), encoding="utf-8")
    if embeddings is not None and np is not None:
        np.save(EMBEDDINGS_PATH, embeddings)

    with _state_lock:
        _cached_chunks = all_chunks
        _cached_embeddings = embeddings
        _cached_bm25 = _build_bm25(all_chunks)

    return Counter(ch["source"] for ch in all_chunks)


def _load_index():
    global _cached_chunks, _cached_embeddings, _cached_bm25
    with _state_lock:
        if _cached_chunks is not None and _cached_bm25 is not None:
            return _cached_chunks, _cached_embeddings, _cached_bm25

    if not CHUNKS_PATH.is_file():
        build_index(force=False)

    chunks = json.loads(CHUNKS_PATH.read_text(encoding="utf-8"))
    embeddings = (
        np.load(EMBEDDINGS_PATH)
        if (np is not None and EMBEDDINGS_PATH.is_file())
        else None
    )
    bm25 = _build_bm25(chunks)
    with _state_lock:
        _cached_chunks = chunks
        _cached_embeddings = embeddings
        _cached_bm25 = bm25
    return chunks, embeddings, bm25


# ---------------------------------------------------------------------------
# 4. RETRIEVAL & PROMPT FORMATTING
# ---------------------------------------------------------------------------

def _detect_grade(query: str) -> int | None:
    m = _GRADE_QUERY_RE.search(query or "")
    if not m:
        return None
    if "kindergarten" in m.group(0).lower():
        return 0
    raw = m.group(1) or m.group(2)
    if not raw:
        return None
    return 0 if raw.lower() == "k" else int(raw)


def retrieve(
    query: str,
    *,
    top_k: int = 5,
    grade: int | None = None,
) -> list[dict[str, Any]]:
    """Hybrid dense + BM25 Reciprocal Rank Fusion retrieval."""
    chunks, embeddings, bm25 = _load_index()
    if not chunks:
        return []

    target_grade = grade if grade is not None else _detect_grade(query)

    rrf = [0.0] * len(chunks)

    # Dense cosine similarity when local DistilBERT embeddings are available.
    if embeddings is not None and np is not None:
        q_vecs = _embed_texts([query])
        if q_vecs is not None and len(q_vecs):
            dense_scores = embeddings @ q_vecs[0]
            dense_order = np.argsort(-dense_scores)
            for rank, idx in enumerate(dense_order):
                rrf[int(idx)] += 1.0 / (RRF_K + rank + 1)

    # Sparse BM25 ranking (always available, zero ML deps).
    sparse_scores = _bm25_scores(query, bm25)
    sparse_order = sorted(range(len(chunks)), key=lambda i: -sparse_scores[i])
    for rank, idx in enumerate(sparse_order):
        if sparse_scores[idx] > 0:
            rrf[idx] += 1.0 / (RRF_K + rank + 1)

    if target_grade is not None:
        for idx, ch in enumerate(chunks):
            g_min = ch.get("grade_min")
            g_max = ch.get("grade_max")
            if g_min is not None and g_max is not None and g_min <= target_grade <= g_max:
                # Exact/narrow grade passages get the full boost; K-12 tables do not.
                if g_max - g_min <= 1:
                    rrf[idx] += GRADE_BOOST

    top_indices = sorted(range(len(chunks)), key=lambda i: -rrf[i])[:top_k]
    results = []
    for idx in top_indices:
        item = dict(chunks[idx])
        item["score"] = round(float(rrf[idx]), 5)
        results.append(item)
    return results


def build_rag_context(
    query: str,
    *,
    top_k: int = 5,
    grade: int | None = None,
    max_chars: int = 3500,
) -> str:
    """Retrieve top chunks and format them as a reference block for the LLM."""
    hits = retrieve(query, top_k=top_k, grade=grade)
    if not hits:
        return ""

    parts = [
        "REFERENCE MATERIAL (retrieved from Granted Reading curriculum library; "
        "use for grade-level style, vocabulary, and Lexile alignment):"
    ]
    used = len(parts[0])
    for i, hit in enumerate(hits, start=1):
        block = f"\n--- Reference {i} ({hit['source']}, {hit['doc_type']}) ---\n{hit['text']}"
        if used + len(block) > max_chars:
            break
        parts.append(block)
        used += len(block)
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# 5. CLI
# ---------------------------------------------------------------------------

def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    parser = argparse.ArgumentParser(description="Build or query the local RAG index.")
    parser.add_argument("--build", action="store_true", help="Sync RAG_CONTAINER and build index")
    parser.add_argument("--rebuild", action="store_true", help="Force re-download and rebuild")
    parser.add_argument("--query", type=str, help="Run a test retrieval query")
    parser.add_argument("--top-k", type=int, default=5, help="Number of chunks to return")
    parser.add_argument("--grade", type=int, default=None, help="Optional target grade")
    args = parser.parse_args()

    if args.build or args.rebuild:
        counts = build_index(force=args.rebuild)
        print("Indexed chunks per file:")
        for src, cnt in sorted(counts.items()):
            print(f"  {src:<50} {cnt:>5}")

    if args.query:
        hits = retrieve(args.query, top_k=args.top_k, grade=args.grade)
        print(f"\nTop {len(hits)} hits for: {args.query!r}\n")
        for i, h in enumerate(hits, start=1):
            print(f"{i}. [{h['score']:.5f}] {h['source']} ({h['doc_type']}, grade={h.get('grade')})")
            print(f"   {h['text'][:240]}...\n")


if __name__ == "__main__":
    main()

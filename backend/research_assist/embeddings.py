"""Local sentence embeddings (fastembed BAAI/bge-small-en-v1.5) and the paper vector store.

* The model (~65 MB quantized ONNX) is cached in config.models_dir and loaded lazily, once, behind a lock.
  Request paths only load it from the local cache (`available()`); the 'embed' job is what downloads
  it the first time (`available(allow_download=True)`). If the model can't load, or the user turned
  `semantic_search` off, available() is False and search falls back to keywords.
* Vectors are float32, L2-normalised, stored as raw bytes in `embeddings` with text_hash =
  sha1(paper_text). All vectors of the current model are cached in memory (invalidated when the row
  count / newest created_at change, or on any write from this process).
* match_cutoff(): when a cosine similarity counts as a semantic *match* (search.py). It is calibrated per
  model, because a model like bge-small gives unrelated text a high baseline similarity.
* Tests: set_backend(fn_docs, fn_query) swaps in a deterministic embedder (e.g. hashed_bow_embed);
  reset_backend() restores fastembed. Under pytest the real model is never loaded unless
  RA_ALLOW_MODEL_IN_TESTS=1, so unit tests can't trigger a download by accident.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import threading
import time
import warnings
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from . import db
from .config import get_config

log = logging.getLogger(__name__)

MODEL_NAME = "BAAI/bge-small-en-v1.5"
MODEL_DIM = 384
BATCH_SIZE = 32
# Heat. ONNX Runtime uses every core by default, and minutes of that can push a small, passively cooled
# machine (a mini PC, a NUC) into its thermal limit, which may throttle it hard or reset it. So inference
# uses one thread (RA_EMBED_THREADS overrides it; a query still takes milliseconds), and bulk embedding
# (embed_texts: the embed / passages_embed jobs) waits for the CPU to cool below COOL_RESUME_C whenever it
# is at COOL_PAUSE_C or more (Linux hwmon sensors; elsewhere there is no reading and nothing waits).
EMBED_THREADS = max(1, int(os.environ.get("RA_EMBED_THREADS") or 1))
COOL_PAUSE_C = 75.0
COOL_RESUME_C = 62.0
COOL_MAX_WAIT_S = 600.0
_HWMON = Path("/sys/class/hwmon")
_CPU_SENSORS = ("k10temp", "zenpower", "coretemp")   # AMD Tctl / Intel package: temp1_input
_sensor: Path | None | bool = False                   # False: not looked up yet; None: no sensor
_sleep = time.sleep
_LOCAL_RETRY_S = 60.0  # after a failed cache-only load, don't retry for this long
_REQUEST_WAIT_S = 5.0  # how long a request waits for another thread that is loading the model

EmbedFn = Callable[[list[str]], Any]


class EmbeddingsUnavailable(RuntimeError):
    """The embedding model is disabled or could not be loaded."""


@dataclass(frozen=True)
class MatchCutoff:
    """When a query-paper cosine similarity counts as a semantic match (calibrated per model).

    A paper matches when its similarity is at least `floor`, within `margin` of the best candidate, and
    at least `above_median` above the median similarity of the whole library to the query, i.e. it
    stands out from the typical paper. That last test never asks for more than `median_cap`, so when
    most of the library is about the query its papers still match; it is skipped for libraries of fewer
    than `min_reference` vectors, where a median says little. None disables a test.
    """

    floor: float
    margin: float | None = None
    above_median: float | None = None
    median_cap: float | None = None
    min_reference: int = 30


# bge-small gives unrelated text a high baseline. Measured on 216 arXiv abstracts from 18 topics, plus
# ML-only (168), LLM-only (72) and one-topic-majority (18) subsets: off-topic queries ("zebra", "tax
# law reform", author names) peak at 0.50-0.66, the library median for any query is 0.45-0.65, and
# on-topic papers score 0.65-0.88. This cutoff keeps about 75% of the on-topic papers at about 80%
# precision (paraphrased queries: about 60%), and every known-item title search; off-topic queries
# average under 0.3 matches, and queries about topics missing from the library 1-3.
BGE_SMALL_CUTOFF = MatchCutoff(floor=0.62, margin=0.10, above_median=0.08, median_cap=0.70)
# Bag-of-words test embedders score 0 unless a word is shared.
TEST_CUTOFF = MatchCutoff(floor=0.1)

_model: Any = None
_model_lock = threading.Lock()
_infer_lock = threading.Lock()
_local_fail_until = 0.0
_last_error: str | None = None
_backend: tuple[EmbedFn, EmbedFn, str, MatchCutoff] | None = None

_cache_lock = threading.Lock()
_cache_key: tuple[Any, ...] | None = None
_cache_ids: list[str] = []
_cache_index: dict[str, int] = {}
_cache_matrix: np.ndarray = np.zeros((0, MODEL_DIM), dtype=np.float32)
_generation = 0


# ------------------------------------------------------------------------------------------------
# Test seam
# ------------------------------------------------------------------------------------------------
def set_backend(
    fn_docs: EmbedFn, fn_query: EmbedFn, name: str = "test-embedder", *, cutoff: MatchCutoff = TEST_CUTOFF,
) -> None:
    """Use custom embedding functions (list[str] -> array (n, d)) instead of fastembed.

    `cutoff` is the backend's match calibration (the default suits bag-of-words embedders).
    """
    global _backend
    _backend = (fn_docs, fn_query, name, cutoff)
    _invalidate()


def reset_backend() -> None:
    global _backend
    _backend = None
    _invalidate()


def hashed_bow_embed(texts: list[str], dim: int = 256) -> np.ndarray:
    """Deterministic bag-of-words embedder for tests: each lowercase word hashes to one dimension."""
    out = np.zeros((len(texts), dim), dtype=np.float32)
    for i, t in enumerate(texts):
        for w in re.findall(r"[a-z0-9]+", t.lower()):
            out[i, int(hashlib.md5(w.encode()).hexdigest(), 16) % dim] += 1.0
    return out


# ------------------------------------------------------------------------------------------------
# Model
# ------------------------------------------------------------------------------------------------
def model_name() -> str:
    return _backend[2] if _backend else MODEL_NAME


def match_cutoff() -> MatchCutoff:
    """The current model's calibration of what counts as a semantic match."""
    return _backend[3] if _backend else BGE_SMALL_CUTOFF


def last_error() -> str | None:
    """Why the model could not be loaded the last time it was tried (None if it loaded)."""
    return _last_error


def _blocked_in_tests() -> bool:
    return "PYTEST_CURRENT_TEST" in os.environ and os.environ.get("RA_ALLOW_MODEL_IN_TESTS") != "1"


def _model_files_present() -> bool:
    d = get_config().models_dir
    return any(d.glob("**/*.onnx"))


def _load_model(allow_download: bool) -> Any:
    """The fastembed model, loading it if needed. Raises EmbeddingsUnavailable."""
    if _model is not None:
        return _model
    # Request paths wait briefly; while the 'embed' job downloads the model they fall back to keywords.
    if not _model_lock.acquire(timeout=-1 if allow_download else _REQUEST_WAIT_S):
        raise EmbeddingsUnavailable("embedding model is still loading")
    try:
        return _model if _model is not None else _load_model_locked(allow_download)
    finally:
        _model_lock.release()


def _quiet_model_hub(models_dir: Path) -> None:
    """Keep the first model download quiet and inside the models dir. Values the user set win; this runs
    before huggingface_hub is imported (it reads them then).

    Hugging Face Hub's warnings (a notice about unauthenticated requests, a Windows symlink warning) and its
    progress bars read like errors in the server log, or bury the next lines; the log says itself what is
    happening. fastembed tries to turn the bars back on after each download, which only warns while the
    environment variable is set: that warning is dropped too. HF_HOME under the models dir keeps the Hub's
    own files (hf_xet's download logs and cache, a settings file) out of the user's ~/.cache."""
    for name, value in (("HF_HUB_DISABLE_SYMLINKS_WARNING", "1"), ("HF_HUB_VERBOSITY", "error"),
                        ("HF_HUB_DISABLE_PROGRESS_BARS", "1"), ("HF_HOME", str(models_dir / "huggingface"))):
        os.environ.setdefault(name, value)
    warnings.filterwarnings("ignore", message="Cannot enable progress bars", category=UserWarning)


def _load_model_locked(allow_download: bool) -> Any:
    global _model, _local_fail_until, _last_error
    if _blocked_in_tests():
        raise EmbeddingsUnavailable("real embedding model disabled under pytest (use set_backend)")
    if not allow_download and time.monotonic() < _local_fail_until:
        raise EmbeddingsUnavailable(_last_error or "embedding model not available")
    cache_dir = get_config().models_dir
    if not allow_download and not _model_files_present():
        # Not downloaded yet (the 'embed' job does that); skip fastembed's noisy cache probe.
        _last_error = "embedding model not downloaded yet (run the 'embed' job)"
        _local_fail_until = time.monotonic() + _LOCAL_RETRY_S
        raise EmbeddingsUnavailable(_last_error)
    try:
        _quiet_model_hub(cache_dir)
        from fastembed import TextEmbedding

        if allow_download and not _model_files_present():
            log.info("downloading embedding model %s (~65 MB, first run only) to %s", MODEL_NAME, cache_dir)
        started = time.monotonic()
        _model = TextEmbedding(MODEL_NAME, cache_dir=str(cache_dir), threads=EMBED_THREADS,
                               local_files_only=not allow_download)
        log.info("loaded embedding model %s in %.1fs", MODEL_NAME, time.monotonic() - started)
        _last_error = None
        return _model
    except Exception as e:  # noqa: BLE001 - any load failure means "unavailable"
        _last_error = f"{type(e).__name__}: {e}"[:500]
        if not allow_download:
            _local_fail_until = time.monotonic() + _LOCAL_RETRY_S
        log.warning("embedding model unavailable: %s", _last_error)
        raise EmbeddingsUnavailable(_last_error) from e


def model_loaded() -> bool:
    return _backend is not None or _model is not None


def available(*, allow_download: bool = False) -> bool:
    """True if semantic search is enabled and the model is (or can be) loaded.

    Without allow_download only a locally cached model is loaded, so this never blocks on a download.
    """
    try:
        if not db.get_settings().semantic_search:
            return False
    except Exception:  # noqa: BLE001
        return False
    if _backend is not None:
        return True
    try:
        _load_model(allow_download)
        return True
    except EmbeddingsUnavailable:
        return False


def _normalize(m: Any) -> np.ndarray:
    arr = np.asarray(m, dtype=np.float32)
    if arr.ndim == 1:
        arr = arr.reshape(1, -1)
    norms = np.linalg.norm(arr, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    return (arr / norms).astype(np.float32, copy=False)


def cpu_temperature() -> float | None:
    """The CPU temperature in °C (AMD Tctl / Intel package sensor), or None when there is none."""
    global _sensor
    if _sensor is False:
        _sensor = None
        for d in sorted(_HWMON.glob("hwmon*")):
            try:
                if (d / "name").read_text(encoding="utf-8").strip() in _CPU_SENSORS and (d / "temp1_input").exists():
                    _sensor = d / "temp1_input"
                    break
            except OSError:
                continue
    if not isinstance(_sensor, Path):
        return None
    try:
        return int(_sensor.read_text(encoding="utf-8").strip()) / 1000.0
    except (OSError, ValueError):
        return None


def wait_until_cool() -> None:
    """Before a bulk inference: if the CPU is at COOL_PAUSE_C or more, wait until it is under COOL_RESUME_C.
    Raises EmbeddingsUnavailable when it stays hot for COOL_MAX_WAIT_S (the job fails and runs again later)."""
    t = cpu_temperature()
    if t is None or t < COOL_PAUSE_C:
        return
    waited = 0.0
    while t is not None and t >= COOL_RESUME_C:
        if waited >= COOL_MAX_WAIT_S:
            raise EmbeddingsUnavailable(
                f"the CPU stayed at {t:.0f} °C for {COOL_MAX_WAIT_S / 60:.0f} minutes; embedding paused to keep "
                "the server from overheating (check its cooling)"
            )
        _sleep(5.0)
        waited += 5.0
        t = cpu_temperature()
    log.info("CPU cooled down after %.0f s; embedding resumes", waited)


def embed_texts(texts: list[str]) -> np.ndarray:
    """Document embeddings, shape (n, d), float32, L2-normalised. Raises EmbeddingsUnavailable.

    For bulk work (jobs): waits for the CPU to cool first (wait_until_cool)."""
    if not texts:
        return np.zeros((0, MODEL_DIM if _backend is None else 0), dtype=np.float32)
    if _backend is not None:
        return _normalize(_backend[0](list(texts)))
    model = _load_model(allow_download=False)
    wait_until_cool()
    with _infer_lock:
        vecs = list(model.passage_embed(list(texts), batch_size=BATCH_SIZE))
    return _normalize(np.stack(vecs))


def embed_queries(texts: list[str]) -> np.ndarray:
    """Query embeddings (bge query instruction), shape (n, d), L2-normalised."""
    if not texts:
        return np.zeros((0, MODEL_DIM if _backend is None else 0), dtype=np.float32)
    if _backend is not None:
        return _normalize(_backend[1](list(texts)))
    model = _load_model(allow_download=False)
    with _infer_lock:
        vecs = list(model.query_embed(list(texts)))
    return _normalize(np.stack(vecs))


def embed_query(text: str) -> np.ndarray:
    """One query embedding, shape (d,)."""
    return embed_queries([text])[0]


# ------------------------------------------------------------------------------------------------
# Paper vectors
# ------------------------------------------------------------------------------------------------
def paper_text(row: Any) -> str:
    """What gets embedded for a paper: title + abstract."""
    title = (row["title"] or "").strip()
    abstract = (row["abstract"] or "").strip()
    return f"{title}\n\n{abstract}" if abstract else title


def text_hash(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def _invalidate() -> None:
    global _generation, _cache_key
    with _cache_lock:
        _generation += 1
        _cache_key = None


def ensure_paper_embeddings(
    paper_ids: Sequence[str] | None = None,
    *,
    progress: Callable[[str], None] | None = None,
    allow_download: bool = True,
) -> int:
    """(Re)embed papers whose vector is missing, stale (text changed) or from another model.

    Returns how many were embedded; 0 when embeddings are unavailable.
    """
    if not available(allow_download=allow_download):
        return 0
    model = model_name()
    c = db.conn()
    sql = (
        "SELECT p.id, p.title, p.abstract, e.text_hash, e.model FROM papers p "
        "LEFT JOIN embeddings e ON e.paper_id = p.id"
    )
    if paper_ids is not None:
        ids = list(dict.fromkeys(paper_ids))
        rows = []
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            rows += c.execute(f"{sql} WHERE p.id IN ({','.join('?' * len(chunk))})", chunk).fetchall()
    else:
        rows = c.execute(sql).fetchall()
    todo: list[tuple[str, str, str]] = []
    for r in rows:
        text = paper_text(r)
        if not text:
            continue
        h = text_hash(text)
        if r["text_hash"] != h or r["model"] != model:
            todo.append((r["id"], text, h))
    if not todo:
        return 0
    done = 0
    for start in range(0, len(todo), BATCH_SIZE):
        batch = todo[start:start + BATCH_SIZE]
        vecs = embed_texts([t for _, t, _ in batch])
        now = db.now_iso()
        with db.transaction() as tx:
            for (pid, _, h), v in zip(batch, vecs, strict=True):
                tx.execute(
                    "INSERT INTO embeddings(paper_id, model, dim, vector, text_hash, created_at) "
                    "SELECT ?, ?, ?, ?, ?, ? WHERE EXISTS (SELECT 1 FROM papers WHERE id = ?) "
                    "ON CONFLICT(paper_id) DO UPDATE SET model = excluded.model, dim = excluded.dim, "
                    "vector = excluded.vector, text_hash = excluded.text_hash, created_at = excluded.created_at",
                    (pid, model, int(v.shape[0]), v.astype(np.float32).tobytes(), h, now, pid),
                )
        done += len(batch)
        _invalidate()
        if progress is not None:
            progress(f"embedded {done}/{len(todo)} papers")
    return done


def indexed_count() -> int:
    row = db.conn().execute("SELECT count(*) FROM embeddings WHERE model = ?", (model_name(),)).fetchone()
    return int(row[0])


def _load_all() -> tuple[list[str], dict[str, int], np.ndarray]:
    global _cache_key, _cache_ids, _cache_index, _cache_matrix
    model = model_name()
    c = db.conn()
    n, newest = c.execute(
        "SELECT count(*), max(created_at) FROM embeddings WHERE model = ?", (model,)
    ).fetchone()
    with _cache_lock:
        key = (str(get_config().db_path), model, n, newest, _generation)
        if key != _cache_key:
            ids: list[str] = []
            vecs: list[np.ndarray] = []
            dim: int | None = None
            for r in c.execute("SELECT paper_id, dim, vector FROM embeddings WHERE model = ?", (model,)):
                v = np.frombuffer(r["vector"], dtype=np.float32)
                if v.shape[0] != r["dim"] or (dim is not None and v.shape[0] != dim):
                    continue
                dim = v.shape[0]
                ids.append(r["paper_id"])
                vecs.append(v)
            _cache_ids = ids
            _cache_index = {pid: i for i, pid in enumerate(ids)}
            _cache_matrix = np.vstack(vecs) if vecs else np.zeros((0, dim or MODEL_DIM), dtype=np.float32)
            _cache_key = key
        return _cache_ids, _cache_index, _cache_matrix


def vectors(paper_ids: Iterable[str] | None = None) -> tuple[list[str], np.ndarray]:
    """Stored vectors of the current model: (ids, matrix (n, d)). Ids without a vector are omitted."""
    ids, index, matrix = _load_all()
    if paper_ids is None:
        return list(ids), matrix
    sel = [index[p] for p in dict.fromkeys(paper_ids) if p in index]
    return [ids[i] for i in sel], matrix[sel]

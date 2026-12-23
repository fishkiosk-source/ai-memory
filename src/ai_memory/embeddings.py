"""Pluggable embedders. Hash (offline) | sentence-transformers | ollama."""
from __future__ import annotations
import hashlib
import math
import re


DIM_DEFAULT = 384  # all-MiniLM-L6-v2 native dim; vec tables sized to this
# all-MiniLM-L6-v2 silently truncates at 256 wordpieces (~850 chars on prod
# text; measured 265-451 wordpieces for the 9 facts over doctor's 800-char
# flag). Texts longer than this are embedded in chunks and mean-pooled so
# the tail stays in the vector instead of being dropped. 512 chars lands
# ~160 wordpieces even on path/code-heavy text — safely under the cap.
CHUNK_CHARS = 512


def _word_split(text: str, max_chars: int) -> list[str]:
    pieces: list[str] = []
    cur = ""
    for word in text.split():
        while len(word) > max_chars:  # one huge token (URL/path): hard-slice
            if cur:
                pieces.append(cur)
                cur = ""
            pieces.append(word[:max_chars])
            word = word[max_chars:]
        if cur and len(cur) + 1 + len(word) > max_chars:
            pieces.append(cur)
            cur = word
        else:
            cur = f"{cur} {word}" if cur else word
    if cur:
        pieces.append(cur)
    return pieces


def text_chunks(text: str, max_chars: int = CHUNK_CHARS) -> list[str]:
    """Sentence-packed chunks of at most ``max_chars`` (oversize sentences
    fall back to word packing). Short text returns a single chunk."""
    text = (text or "").strip()
    if len(text) <= max_chars:
        return [text] if text else []
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", text) if s.strip()]
    chunks: list[str] = []
    cur = ""
    for sent in sentences:
        pieces = [sent] if len(sent) <= max_chars else _word_split(sent, max_chars)
        for piece in pieces:
            if cur and len(cur) + 1 + len(piece) > max_chars:
                chunks.append(cur)
                cur = piece
            else:
                cur = f"{cur} {piece}" if cur else piece
    if cur:
        chunks.append(cur)
    return chunks


def mean_pool(vecs: list[list[float]]) -> list[float]:
    """Average chunk vectors and L2-renormalize (one row per doc, as before)."""
    if not vecs:
        return []
    dim = len(vecs[0])
    avg = [sum(v[i] for v in vecs) / len(vecs) for i in range(dim)]
    norm = math.sqrt(sum(x * x for x in avg))
    return [x / norm for x in avg] if norm > 0 else avg


class HashEmbedder:
    """Char-trigram hash into L2-normalized vec. Weak semantics, offline fallback."""

    dim = DIM_DEFAULT

    def __init__(self, dim: int = DIM_DEFAULT):
        self.dim = dim

    def embed(self, text: str) -> list[float]:
        v = [0.0] * self.dim
        t = f" {text.lower()} "
        for i in range(len(t) - 2):
            h = int(hashlib.md5(t[i:i + 3].encode()).hexdigest(), 16)
            v[h % self.dim] += 1.0
        n = math.sqrt(sum(x * x for x in v)) or 1.0
        return [x / n for x in v]


class STEmbedder:
    """sentence-transformers all-MiniLM-L6-v2, L2-normalized, 384-dim."""

    dim = DIM_DEFAULT

    def __init__(self, model: str = "all-MiniLM-L6-v2"):
        from sentence_transformers import SentenceTransformer  # type: ignore

        self.model = SentenceTransformer(model)

    def embed(self, text: str) -> list[float]:
        chunks = text_chunks(text)
        if len(chunks) <= 1:  # short text: exactly the pre-chunking vector
            v = self.model.encode(chunks[0] if chunks else "", normalize_embeddings=True)
            return list(map(float, v))
        vs = self.model.encode(chunks, normalize_embeddings=True)
        return mean_pool([list(map(float, v)) for v in vs])


class OllamaEmbedder:
    """Ollama local server (e.g. nomic-embed-text). Requires `ollama serve`."""

    def __init__(self, model: str = "nomic-embed-text",
                 host: str = "http://localhost:11434", dim: int = DIM_DEFAULT):
        import urllib.request, json  # stdlib only

        self.model, self.host, self.dim = model, host, dim
        self._req, self._json = urllib.request, json

    def embed(self, text: str) -> list[float]:
        req = self._req.Request(
            f"{self.host}/api/embeddings",
            data=self._json.dumps({"model": self.model, "prompt": text}).encode(),
            headers={"Content-Type": "application/json"},
        )
        with self._req.urlopen(req, timeout=30) as r:
            out = self._json.loads(r.read().decode())
        v = out["embedding"]
        n = math.sqrt(sum(x * x for x in v)) or 1.0
        return [x / n for x in v[: self.dim]]


def get_embedder(provider: str = "hash", dim: int = DIM_DEFAULT):
    provider = (provider or "hash").lower()
    if provider in ("st", "sentence-transformers", "miniLM"):
        return STEmbedder()
    if provider in ("ollama", "nomic"):
        return OllamaEmbedder(dim=dim)
    return HashEmbedder(dim)


def cosine(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b))

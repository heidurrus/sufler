"""Sentence embeddings. Default: fastembed (ONNX, in-process, no server)."""
from __future__ import annotations

import hashlib
import pickle
from pathlib import Path

import numpy as np

BGE_QUERY_PREFIX = "Represent this sentence for searching relevant passages: "


def _norm(a: np.ndarray) -> np.ndarray:
    a = np.asarray(a, dtype=np.float32)
    n = np.linalg.norm(a, axis=1, keepdims=True)
    return a / np.maximum(n, 1e-9)


class Embedder:
    """embed(texts) -> L2-normalised matrix, with an on-disk cache for the index build."""

    def __init__(self, model: str, models_dir: Path, cache_dir: Path):
        self.model = model
        self.query_prefix = ""
        if model == "wordllama":                      # tiny bundled model, used for offline tests
            from wordllama import WordLlama
            self._wl = WordLlama.load()
            self._fn = lambda texts: np.asarray(self._wl.embed(texts))
        elif model.startswith("onnx:"):               # a local folder with model.onnx + tokenizer.json (mean pooling)
            import onnxruntime as ort
            from tokenizers import Tokenizer
            d = Path(model[5:]).expanduser()
            tok = Tokenizer.from_file(str(d / "tokenizer.json"))
            tok.enable_padding()
            tok.enable_truncation(256)
            sess = ort.InferenceSession(str(d / "model.onnx"), providers=["CPUExecutionProvider"])
            names = {i.name for i in sess.get_inputs()}

            def run(texts):
                enc = tok.encode_batch(texts)
                ids = np.array([e.ids for e in enc], dtype=np.int64)
                mask = np.array([e.attention_mask for e in enc], dtype=np.int64)
                feed = {"input_ids": ids, "attention_mask": mask}
                if "token_type_ids" in names:
                    feed["token_type_ids"] = np.zeros_like(ids)
                out = sess.run(None, feed)[0]
                if out.ndim == 2:
                    return out
                m = mask[..., None].astype(np.float32)
                return (out * m).sum(1) / np.maximum(m.sum(1), 1)
            self._fn = lambda texts: np.vstack([run(texts[i:i + 32]) for i in range(0, len(texts), 32)])
        else:
            from fastembed import TextEmbedding
            self._fe = TextEmbedding(model_name=model, cache_dir=str(models_dir / "embeddings"))
            self._fn = lambda texts: np.vstack(list(self._fe.embed(texts, batch_size=32)))
            if "bge" in model.lower():
                self.query_prefix = BGE_QUERY_PREFIX
        cache_dir.mkdir(parents=True, exist_ok=True)
        tag = hashlib.sha1(model.encode()).hexdigest()[:10]
        self._cache_path = cache_dir / f"emb_{tag}.pkl"
        self._cache: dict[str, np.ndarray] = {}
        if self._cache_path.exists():
            try:
                self._cache = pickle.loads(self._cache_path.read_bytes())
            except Exception:
                self._cache = {}

    def embed(self, texts: list[str]) -> np.ndarray:
        if not texts:
            return np.zeros((0, self.dim), dtype=np.float32)
        return _norm(self._fn(list(texts)))

    def embed_cached(self, texts: list[str]) -> np.ndarray:
        keys = [hashlib.sha1(t.encode("utf-8")).hexdigest() for t in texts]
        missing = [(k, t) for k, t in dict(zip(keys, texts)).items() if k not in self._cache]
        if missing:
            vecs = self.embed([t for _, t in missing])
            for (k, _), v in zip(missing, vecs):
                self._cache[k] = v
            self._cache_path.write_bytes(pickle.dumps(self._cache))
        if not keys:
            return np.zeros((0, self.dim), dtype=np.float32)
        return np.vstack([self._cache[k] for k in keys])

    @property
    def dim(self) -> int:
        if not hasattr(self, "_dim"):
            self._dim = int(self.embed(["x"]).shape[1])
        return self._dim

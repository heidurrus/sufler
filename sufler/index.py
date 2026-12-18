"""Build the search index: cards -> anticipated questions (local LLM, cached) -> embeddings + BM25."""
from __future__ import annotations

import json
import math
import re
from collections import Counter
from pathlib import Path

import numpy as np

from .cards import Card
from .embed import Embedder
from .llm import Ollama

PROMPT_VERSION = "q3"

STOP = set("""a an the and or but if so of to in on at by for with from into about as is are was were be been being
do does did have has had i you he she it we they me my your our their this that these those there here what which
who whom whose when where why how can could would should will shall may might must not no yes ok okay um uh well
just like really actually basically kind sort thing things stuff tell know think mean say said going go get got
also then than too very more most some any all each please let lets us im ive id its thats youre theyre dont
doesnt""".split())


def tokenize(text: str) -> list[str]:
    out = []
    for w in re.findall(r"[a-z0-9]+", text.lower().replace("'", "")):
        if w in STOP or len(w) < 2:
            continue
        if len(w) > 4:
            if w.endswith("ies"):
                w = w[:-3] + "y"
            elif w.endswith("sses"):
                w = w[:-2]
            elif w.endswith("ing") and len(w) > 6:
                w = w[:-3]
            elif w.endswith("ed") and len(w) > 5:
                w = w[:-2]
            elif w.endswith("s") and not w.endswith("ss"):
                w = w[:-1]
        out.append(w)
    return out


class BM25:
    def __init__(self, docs: list[list[str]], k1: float = 1.4, b: float = 0.6):
        self.k1, self.b = k1, b
        self.tf = [Counter(d) for d in docs]
        self.len = np.array([len(d) for d in docs], dtype=np.float32)
        self.avg = float(self.len.mean()) if len(docs) else 1.0
        df = Counter(t for d in docs for t in set(d))
        n = len(docs)
        self.idf = {t: math.log(1 + (n - c + 0.5) / (c + 0.5)) for t, c in df.items()}

    def scores(self, query: list[str]) -> np.ndarray:
        s = np.zeros(len(self.tf), dtype=np.float32)
        for t in set(query):
            idf = self.idf.get(t)
            if idf is None:
                continue
            for i, tf in enumerate(self.tf):
                f = tf.get(t, 0)
                if f:
                    s[i] += idf * f * (self.k1 + 1) / (f + self.k1 * (1 - self.b + self.b * self.len[i] / self.avg))
        return s


Q_SYSTEM = """You prepare a coach for a stakeholder role-play. The coach plays a client-side stakeholder; a trainee \
consultant interviews them to discover facts. You get ONE fact card from the scenario. Write the questions a trainee \
might ask out loud whose answer is on this card.

Rules:
- Spoken English, the way people really ask in a call: short, sometimes vague or indirect.
- Vary the wording a lot. Most questions must NOT reuse the card's own key terms: use synonyms, everyday words, \
the trainee's consulting jargon, or ask about the consequence or the cause instead of the fact itself.
- Include direct questions, open questions ("walk me through..."), assumption checks ("so I guess you...?") and \
short follow-ups.
- Every question must be answerable from this card only. Do not put the answer in the question.
- Also give "summary": one line, max 18 words, saying what facts the card holds."""

Q_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "questions": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["summary", "questions"],
}


class Index:
    def __init__(self, cards: list[Card]):
        self.cards = cards
        self.q_text: list[str] = []
        self.q_owner = np.zeros(0, dtype=np.int32)
        self.q_vecs = np.zeros((0, 1), dtype=np.float32)
        self.p_vecs = np.zeros((0, 1), dtype=np.float32)
        self.bm25: BM25 | None = None
        self.s_hi, self.s_lo = 0.8, 0.6          # calibrated in build()
        self.has_llm_questions = False

    # ---------------------------------------------------------------- questions
    @staticmethod
    def generate_questions(cards: list[Card], llm: Ollama | None, cache_dir: Path, n: int,
                           progress=print, force: bool = False, mix: bool = False) -> int:
        cache_dir.mkdir(parents=True, exist_ok=True)
        path = cache_dir / "questions.json"
        cache: dict = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        # a card the model failed on is not retried on every start, only with --rebuild
        # hand-written questions win: the LLM only fills cards that have none, unless `mix` is on
        wanted = [c for c in cards if not c.fallback and (mix or not c.manual)]
        todo = [c for c in wanted if force or f"{PROMPT_VERSION}:{c.key}" not in cache]
        made = 0
        if todo and llm is not None and llm.ok:
            progress(f"  generating anticipated questions for {len(todo)} cards with {llm.model} "
                     f"(one-off, cached afterwards)...")
            for i, c in enumerate(todo, 1):
                user = (f"Scenario: {c.scenario_title}\nSection: {c.crumb}\n\nCARD:\n{c.plain()[:2500]}\n\n"
                        f"Write {n} questions.")
                res = llm.chat_json(Q_SYSTEM, user, Q_SCHEMA, max_tokens=60 * n + 120, temperature=0.7, timeout=180)
                if not res or not isinstance(res.get("questions"), list):
                    # small models sometimes loop inside a strict schema ("token repeat limit reached"):
                    # try once more in plain JSON mode with fewer questions
                    res = llm.chat_json(Q_SYSTEM + '\nReply with one compact JSON object: {"summary": "...", "questions": ["...", "..."]}',
                                        user.replace(f"Write {n} questions.", f"Write {max(6, n // 2)} questions."),
                                        "json", max_tokens=40 * n + 120, temperature=0.9, timeout=180)
                if not res or not isinstance(res.get("questions"), list):
                    progress(f"  [{i}/{len(todo)}] {c.id}: the model gave no usable answer twice ({llm.reason or 'bad JSON'}) — "
                             f"keeping the hand-written questions only")
                    cache[f"{PROMPT_VERSION}:{c.key}"] = {"questions": [], "summary": "", "failed": True}
                    continue
                qs, seen = [], set()
                for q in res["questions"]:
                    q = re.sub(r"\s+", " ", str(q)).strip()
                    if 3 <= len(q.split()) <= 40 and q.lower() not in seen:
                        seen.add(q.lower())
                        qs.append(q)
                cache[f"{PROMPT_VERSION}:{c.key}"] = {"questions": qs[: n + 4],
                                                      "summary": str(res.get("summary", "")).strip()[:200]}
                made += 1
                if i % 5 == 0 or i == len(todo):
                    progress(f"  [{i}/{len(todo)}] cards done")
                    path.write_text(json.dumps(cache, ensure_ascii=False, indent=1), encoding="utf-8")
            path.write_text(json.dumps(cache, ensure_ascii=False, indent=1), encoding="utf-8")
        for c in cards:
            hit = cache.get(f"{PROMPT_VERSION}:{c.key}")
            c.questions = list(c.manual)
            if hit and not c.fallback and (mix or not c.manual):
                have = {q.lower() for q in c.questions}
                c.questions += [q for q in hit["questions"] if q.lower() not in have]
            if hit:
                c.summary = hit.get("summary", "")
            if not c.summary:
                c.summary = " ".join(c.plain().split()[:18])
        return made

    # ---------------------------------------------------------------- vectors
    def build(self, emb: Embedder) -> "Index":
        q_text, owner = [], []
        for i, c in enumerate(self.cards):
            base = re.sub(r"\s*\(\d+/\d+\)$", "", c.title)
            # always-available matches on the heading (a bare "Overview" would match everything)
            pseudo = [] if base == "Overview" else [base, f"Tell me about {base.lower()}"]
            if not pseudo and not c.questions:
                pseudo = [f"{c.scenario_title} overview"]
            for q in pseudo + c.questions:
                q_text.append(q)
                owner.append(i)
            if c.questions:
                self.has_llm_questions = True
        self.q_text, self.q_owner = q_text, np.array(owner, dtype=np.int32)
        self.q_vecs = emb.embed_cached(q_text)
        self.p_vecs = emb.embed_cached([f"{c.crumb}\n{' '.join(c.plain().split()[:300])}" for c in self.cards])
        self.bm25 = BM25([tokenize(c.crumb) * 2 + tokenize(c.plain()) + tokenize(" ".join(c.questions))
                          for c in self.cards])
        self._calibrate()
        return self

    def _calibrate(self) -> None:
        """Model-agnostic thresholds: how similar are two questions about the SAME card vs. DIFFERENT cards."""
        if not self.has_llm_questions or len(self.cards) < 3:
            return
        same, other = [], []
        scen = np.array([c.scenario for c in self.cards])
        sims = self.q_vecs @ self.q_vecs.T
        np.fill_diagonal(sims, -1)
        for i in range(len(self.q_text)):
            o = self.q_owner[i]
            mine = self.q_owner == o
            others = (~mine) & (scen[self.q_owner] == scen[o])
            if mine.sum() > 3 and others.any():
                same.append(sims[i, mine].max())
                other.append(sims[i, others].max())
        if len(same) > 10:
            hi, lo = float(np.median(same)), float(np.median(other))
            if hi - lo < 0.04:
                lo = hi - 0.12
            self.s_hi, self.s_lo = hi, lo

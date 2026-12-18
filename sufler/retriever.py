"""Find the card for what the mentee just said: hybrid search first, local LLM as the referee."""
from __future__ import annotations

import re
import threading
from dataclasses import dataclass

import numpy as np

from .embed import Embedder
from .index import Index, tokenize
from .llm import Ollama

FILLER = re.compile(r"^((ok(ay)?|right|so|well|um+|uh+|yeah|yes|alright|great|got it|i see|and|but)[,.\s]+)+", re.I)
FOLLOW_UP = re.compile(r"^(what about|how about|why|how come|which|who|whose|is that|was that|does that|do they|did they|"
                       r"can they|is it|was it|does it|it|that|they|those|these|he|she|any|how (many|much|often|long|big))\b",
                       re.I)
ASKING = re.compile(r"^(what|who|whom|whose|when|where|why|how|which|is|are|was|were|do|does|did|can|could|would|will|"
                    r"have|has|had|any|tell|walk|talk|explain|describe)\b", re.I)


PROPOSAL = re.compile(
    r"\b(we('d| would| could| can| should| will| are going to| plan to| propose| suggest| recommend)|what if|how about|"
    r"why not|let's|let us|our (idea|plan|approach|proposal|solution|recommendation|thinking)|"
    r"i('d| would) (suggest|propose|recommend)|i (suggest|propose|recommend)|"
    r"the (agent|system|model|ai|bot|assistant|solution|tool) (would|will|could|can|should|decides?|makes?|handles?))\b", re.I)


SMALL_TALK = re.compile(
    r"\b((can|could|do) (you|everyone|everybody|you all|you guys) (hear|see) (me|us|my|this|that|it|the screen)|"
    r"am i (audible|on mute|muted|sharing)|is (my|the) (audio|mic|microphone|sound|screen|video|camera)|"
    r"(shall|should|can|could) (we|i) (start|begin|get started|kick off|move on|continue|wrap|go ahead|go next|jump in)|"
    r"ready to (start|begin|go)|how are you|how('s| is) it going|how('s| is) your (day|week)|"
    r"do(es)? (that|this|it) make sense|does that answer|is (that|this) (ok|okay|fine|clear|alright)|"
    r"any(thing| questions| other questions| more questions)? (else|from|so far)|"
    r"who (wants|would like|is going) to (go|ask|start|take)|(do you|you) want to (go|take|ask) (next|first|this|that)|"
    r"(can|could) you (repeat|say that again|say it again)|say (that|it) again|what did you say|what was that|"
    r"where were we|one (sec|second|moment|minute)|thank you|thanks)\b", re.I)


def classify(text: str) -> str:
    """'question', 'proposal' (a statement that pitches a solution) or 'other' (chatter, thanks, thinking aloud)."""
    core = FILLER.sub("", text.strip())
    if SMALL_TALK.search(core) and len(core.split()) < 14:
        return "other"
    if "?" in text or ASKING.match(core):
        return "question"
    return "proposal" if PROPOSAL.search(core) else "other"


UNFINISHED = re.compile(r"(\b(um+|uh+|er+|and|so|but|or|the|a|an|to|of|for|with|about|like|that|which|if)[,]?|,)$", re.I)


def looks_unfinished(text: str) -> bool:
    """The speaker paused mid-sentence: no closing punctuation, or a trailing filler / connective."""
    t = text.strip().rstrip("\"')")
    return not t.endswith((".", "?", "!")) or bool(UNFINISHED.search(t.rstrip(".?!")))


def is_follow_up(text: str) -> bool:
    """A short question that leans on the previous one ("and next year?", "how big is his team?")."""
    core = FILLER.sub("", text.strip())
    asking = "?" in text or bool(ASKING.match(core))
    return asking and (len(core.split()) < 8 or bool(FOLLOW_UP.match(core)))


@dataclass
class Hit:
    idx: int
    card_id: str
    score: float           # fused rank score
    conf: float            # 0..1-ish: how sure we are this utterance is about that card
    matched: str = ""      # the anticipated question that matched best
    via: str = "search"    # "search" | "llm"
    sim: float = 0.0       # raw similarity to that question (1.0 = said almost word for word)


def _z(x: np.ndarray) -> np.ndarray:
    if len(x) < 2:
        return np.zeros_like(x)
    return (x - x.mean()) / max(float(x.std()), 1e-3)


def focus_text(text: str, max_words: int = 45) -> str:
    """Long turns: keep the question sentences, else the tail."""
    text = re.sub(r"\s+", " ", text).strip()
    if len(text.split()) <= max_words:
        return text
    sents = re.split(r"(?<=[.?!])\s+", text)
    qs = [s for s in sents if s.endswith("?")]
    picked = " ".join(qs[-2:]) if qs else " ".join(sents[-2:])
    return " ".join(picked.split()[-max_words:])


class Retriever:
    def __init__(self, index: Index, emb: Embedder, llm: Ollama | None, show_thr: float, hint_thr: float):
        self.index, self.emb, self.llm = index, emb, llm
        self.show_thr, self.hint_thr = show_thr, hint_thr
        self.route_timeout = 6.0       # a live call cannot wait longer; after that the plain search decides
        self.active = np.ones(len(index.cards), dtype=bool)
        self._lock = threading.Lock()
        self._router_system = ""
        self.set_active(None)

    # ------------------------------------------------------------- scenario selection
    def set_active(self, scenarios: list[str] | None) -> None:
        cards = self.index.cards
        in_scope = np.array([scenarios is None or c.scenario in scenarios for c in cards], dtype=bool)
        if not in_scope.any():
            in_scope[:] = True
        fallbacks = [i for i, c in enumerate(cards) if c.fallback and in_scope[i]]
        scen = {cards[i].scenario for i in np.flatnonzero(in_scope)}
        # the "not in the script" card of the selected scenario; ambiguous when several scenarios are active
        self.fallback_idx = fallbacks[0] if fallbacks and len(scen) == 1 else None
        self.scope = in_scope
        self.active = in_scope & np.array([not c.fallback for c in cards], dtype=bool)
        if not self.active.any():
            self.active = in_scope.copy()
        self.active_idx = np.flatnonzero(self.active)
        self._pos = {int(ci): n for n, ci in enumerate(self.active_idx)}      # card index -> short number
        lines = []
        for n, ci in enumerate(self.active_idx):
            c = cards[ci]
            eg = "; ".join(c.questions[:3])
            lines.append(f"[{n + 1}] {c.crumb} — {c.summary}" + (f" | asked like: {eg}" if eg else ""))
        self._router_system = (
            "You assist a coach who is role-playing a client stakeholder in a live call. A trainee asks questions. "
            "Decide what the trainee's LAST message is and which scenario fact card(s) answer it. "
            "The trainee rarely uses the card's wording, so match on meaning.\n\nCARDS:\n" + "\n".join(lines) +
            "\n\nReply with JSON {\"kind\": ..., \"ids\": [...]}.\n"
            "- kind \"card\": a card answers it. ids = up to 2 card numbers, best first.\n"
            "- kind \"off_script\": a real question or pitch about the client's business, but no card answers it. ids = [].\n"
            "- kind \"small_talk\": greeting, audio check, thanks, thinking aloud, trainees talking to each other. ids = [].")
        self.last_route_kind = ""

    # ------------------------------------------------------------- fast path
    def search(self, text: str, prev: str = "", k: int = 3) -> list[Hit]:
        ix = self.index
        text = focus_text(text)
        if not text or not len(self.active_idx):
            return []
        queries = [text]
        follow = bool(prev) and is_follow_up(text)
        if follow:
            queries.append(focus_text(prev, 30) + " " + text)
        if self.emb.query_prefix:
            queries.append(self.emb.query_prefix + queries[-1])
        with self._lock:
            qv = self.emb.embed(queries)
        n_plain = len(queries) - (1 if self.emb.query_prefix else 0)

        act = self.active_idx
        qmask = self.active[ix.q_owner]
        sims = qv[:n_plain] @ ix.q_vecs[qmask].T                       # (variants, questions)
        if n_plain > 1:
            sims[1] -= 0.02                                            # the bare utterance wins ties
        best = sims.max(axis=0)
        owners = ix.q_owner[qmask]
        q_card = np.full(len(ix.cards), -1.0, dtype=np.float32)
        np.maximum.at(q_card, owners, best)
        q_card = q_card[act]
        # mean of a card's 3 best questions: steadier than a single lucky match
        q3_card = np.array([np.sort(best[owners == ci])[-3:].mean() for ci in act], dtype=np.float32)
        p_card = (qv[-1] @ ix.p_vecs[act].T)
        b_card = ix.bm25.scores(tokenize(queries[n_plain - 1]))[act]

        wq, w3, wp, wb = (0.3, 0.3, 0.3, 0.1) if ix.has_llm_questions else (0.15, 0.1, 0.5, 0.25)
        fused = wq * _z(q_card) + w3 * _z(q3_card) + wp * _z(p_card) + wb * _z(b_card)
        order = np.argsort(-fused)[:k]

        hits = []
        qtexts = [t for t, m in zip(ix.q_text, qmask) if m]
        for rank, o in enumerate(order):
            ci = int(act[o])
            if ix.has_llm_questions:
                conf = (float(q_card[o]) - ix.s_lo) / max(ix.s_hi - ix.s_lo, 1e-3)
                if rank == 0 and q_card[o] < q_card.max():
                    conf -= 0.15                                        # another card has the single best match
            else:                                                       # no anticipated questions: relative only
                conf = (float(fused[o]) - 1.0) / 2.0
            own = np.flatnonzero(owners == ci)
            m = qtexts[int(own[np.argmax(best[own])])] if len(own) else ""
            hits.append(Hit(ci, ix.cards[ci].id, float(fused[o]), float(conf), m, "search", float(q_card[o])))
        return hits

    def level(self, hits: list[Hit]) -> str:
        """'show' -> replace the main card, 'hint' -> only suggest, 'none' -> ignore the utterance."""
        if not hits:
            return "none"
        c = hits[0].conf
        if c >= self.show_thr:
            return "show"
        return "hint" if c >= self.hint_thr else "none"

    # ------------------------------------------------------------- slow path (referee)
    def route(self, turns: list[tuple[str, str]]) -> list[int] | None:
        """turns: [(speaker, text)], latest last. Returns card indexes, [] for 'not about the scenario',
        None when the LLM is unavailable."""
        if not self.llm or not self.llm.ok:
            return None
        convo = "\n".join(f"{'TRAINEE' if s == 'mentee' else 'COACH'}: {focus_text(t, 60)}" for s, t in turns[-5:])
        res = self.llm.chat_json(self._router_system,
                                 f"Conversation, latest last:\n{convo}\n\nClassify the trainee's last message.",
                                 {"type": "object",
                                  "properties": {"kind": {"type": "string", "enum": ["card", "off_script", "small_talk"]},
                                                 "ids": {"type": "array", "items": {"type": "integer"}}},
                                  "required": ["kind", "ids"]}, max_tokens=40, timeout=self.route_timeout)
        if res is None or not isinstance(res.get("ids"), list):
            return None
        self.last_route_kind = str(res.get("kind", ""))
        out = []
        for n in res["ids"][:2]:
            if isinstance(n, int) and 1 <= n <= len(self.active_idx):
                ci = int(self.active_idx[n - 1])
                if ci not in out:
                    out.append(ci)
        return out

    def warm_up(self) -> None:
        self.route([("mentee", "Hello, can you hear me?")])

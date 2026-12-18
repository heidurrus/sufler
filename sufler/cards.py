"""Cut scenario .md files into small 'cards' — one topic each."""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path

ASK = re.compile(r"<!--\s*ask:(.*?)-->", re.S | re.I)
FALLBACK = re.compile(r"<!--\s*fallback\s*-->", re.I)
COMMENT = re.compile(r"<!--.*?-->", re.S)
HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
FENCE = re.compile(r"^\s*(```|~~~)")
MAX_WORDS = 170          # a card longer than this is split at paragraph boundaries
MIN_WORDS = 4


@dataclass
class Card:
    id: str
    scenario: str                 # file stem
    scenario_title: str
    path: list[str]               # heading breadcrumbs above the card
    title: str
    text: str                     # markdown body
    questions: list[str] = field(default_factory=list)
    summary: str = ""
    manual: list[str] = field(default_factory=list)    # questions written by hand in <!-- ask: ... --> blocks
    fallback: bool = False        # shown when a question has no answer in the scenario; never matched itself

    @property
    def key(self) -> str:
        h = hashlib.sha1()
        h.update((" > ".join(self.path) + "\n" + self.title + "\n" + self.text).encode("utf-8"))
        return h.hexdigest()

    @property
    def crumb(self) -> str:
        return " › ".join(self.path + [self.title]) if self.path else self.title

    def plain(self) -> str:
        """Body without markdown noise, for embeddings and prompts."""
        t = re.sub(r"`{1,3}", "", self.text)
        t = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", t)
        t = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", t)
        t = re.sub(r"^\s*[-*+]\s+", "- ", t, flags=re.M)
        t = re.sub(r"[*_]{1,3}([^*_]+)[*_]{1,3}", r"\1", t)
        t = re.sub(r"^\s*\|?[\s:|-]{3,}\|?\s*$", "", t, flags=re.M)      # table rulers
        t = re.sub(r"^\s*>\s?", "", t, flags=re.M)
        return re.sub(r"\n{3,}", "\n\n", t).strip()


def _strip_front_matter(text: str) -> str:
    if text.startswith("---"):
        end = text.find("\n---", 3)
        if end != -1:
            return text[end + 4:]
    return text


def _blocks(body: str) -> list[str]:
    """Blank-line separated blocks; code fences stay in one block."""
    out, cur, fenced = [], [], False
    for line in body.split("\n"):
        if FENCE.match(line):
            fenced = not fenced
        if not line.strip() and not fenced:
            if cur:
                out.append("\n".join(cur))
                cur = []
        else:
            cur.append(line)
    if cur:
        out.append("\n".join(cur))
    return out


def _split_long(body: str) -> list[str]:
    if len(body.split()) <= MAX_WORDS:
        return [body]
    parts, cur, n = [], [], 0
    blocks = _blocks(body)
    for i, b in enumerate(blocks):
        w = len(b.split())
        # keep a lead-in line ("The main issues are:") with the list that follows it
        lead_in = cur and cur[-1].rstrip().endswith(":")
        if cur and n + w > MAX_WORDS and not lead_in:
            parts.append("\n\n".join(cur))
            cur, n = [], 0
        cur.append(b)
        n += w
    if cur:
        parts.append("\n\n".join(cur))
    # do not leave a tiny tail on its own
    if len(parts) > 1 and len(parts[-1].split()) < 25:
        parts[-2] += "\n\n" + parts.pop()
    return parts


def parse_file(path: Path) -> list[Card]:
    text = _strip_front_matter(path.read_text(encoding="utf-8", errors="replace"))
    scenario = path.stem
    sections: list[tuple[list[str], str, list[str]]] = []    # (breadcrumbs, title, lines)
    stack: list[tuple[int, str]] = []
    cur_title, cur_path, cur_lines = "", [], []
    fenced = False
    scenario_title = ""

    def flush():
        body = "\n".join(cur_lines).strip()
        if len(body.split()) >= MIN_WORDS:
            sections.append((list(cur_path), cur_title or "Overview", body.split("\n")))

    for line in text.split("\n"):
        if FENCE.match(line):
            fenced = not fenced
        m = None if fenced else HEADING.match(line)
        if m:
            flush()
            level, title = len(m.group(1)), re.sub(r"[*_`]", "", m.group(2)).strip()
            if level == 1 and not scenario_title:
                scenario_title = title
            while stack and stack[-1][0] >= level:
                stack.pop()
            cur_path = [t for lv, t in stack if not (lv == 1 and t == scenario_title)]
            stack.append((level, title))
            cur_title, cur_lines = title, []
        else:
            cur_lines.append(line)
    flush()

    scenario_title = scenario_title or scenario.replace("_", " ").replace("-", " ")
    cards: list[Card] = []
    for crumbs, title, lines in sections:
        if title == scenario_title:              # text right under the H1: the scenario brief
            title = "Overview"
        body = "\n".join(lines)
        manual = [q.strip(" -\t") for blk in ASK.findall(body) for q in blk.split("\n") if q.strip(" -\t")]
        fallback = bool(FALLBACK.search(body))
        body = COMMENT.sub("", body).strip()     # hand-written questions and other comments are never displayed
        if len(body.split()) < MIN_WORDS:
            continue
        parts = _split_long(body)
        for i, part in enumerate(parts):
            t = title if len(parts) == 1 else f"{title} ({i + 1}/{len(parts)})"
            cards.append(Card(id=f"{scenario}#{len(cards) + 1}", scenario=scenario,
                              scenario_title=scenario_title, path=crumbs, title=t, text=part, manual=list(manual),
                              fallback=fallback))
    return cards


def load_scenarios(folder: Path) -> dict[str, list[Card]]:
    out: dict[str, list[Card]] = {}
    for p in sorted(folder.rglob("*.md")):
        if p.name.startswith(("_", ".")) or p.name.lower() == "readme.md":
            continue
        cards = parse_file(p)
        if cards:
            name = p.stem
            if name in out:                       # same file name in two sub-folders
                name = "/".join(p.relative_to(folder).with_suffix("").parts)
                for c in cards:
                    c.id = c.id.replace(c.scenario + "#", name + "#", 1)
                    c.scenario = name
            out[name] = cards
    return out

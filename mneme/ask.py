"""Ask about this album: a short answer written only from the album's stored evidence, with citations.

The evidence keeps the same numbers as the album page's Sources list, so every [E#] in an answer
points at the source it came from. Answers without a valid citation, or with numbers the cited
evidence doesn't contain, are not shown.
"""

from __future__ import annotations

import re
import sqlite3
from typing import Any

from . import explorer, historian
from .clients.llm import LLMClient

MAX_CHARS = 5000
MAX_HITS = 14   # matching lines kept
BASICS = 4      # first facts always included (title, artist, date, label)
FALLBACK = 25   # when nothing matches the question's words
STOP = set("the a an and or of to in on at by for with from was were is are be been this that these those it its "
           "what who whom which when where why how did does do album record song track songs tracks about".split())
NOT_FOUND = "I couldn't find that in Mneme's sources for this album."

SYSTEM = (
    "You answer questions about one music album using ONLY the numbered evidence given. "
    "Cite every fact with its evidence number in square brackets, like [E4]. "
    "If the evidence does not contain the answer, reply exactly: NOT IN SOURCES. "
    "Answer in at most 4 sentences of plain prose. No headings, no lists, no speculation."
)


def words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9']{3,}", text.lower()) if w not in STOP}


def split_citations(text: str) -> str:
    """Models often group citations: "[E22, E23]" or "[E4; E9]" becomes "[E22][E23]"."""
    return re.sub(r"\[\s*(E\d+(?:\s*[,;]\s*E?\d+)+)\s*\]",
                  lambda m: "".join(f"[E{n}]" for n in re.findall(r"\d+", m.group(1))), text)


def score(question_words: set[str], line: str) -> int:
    """How many question words a line contains, loosely: "sax" finds "saxophone", "recorded" finds "recording"."""
    have = words(line)
    return sum(any(w.startswith(q[:6]) or q.startswith(w[:6]) for w in have if len(w) >= 3) for q in question_words)


def select(evidence: str, question: str, budget: int = MAX_CHARS) -> tuple[str, set[int]]:
    """A small, focused set of evidence: the lines that match the question, then a few basic facts.

    Small local models answer far better from ten relevant lines than from sixty loosely related ones."""
    lines = []
    for line in evidence.splitlines():
        m = re.match(r"^E(\d+) ", line)
        if m:
            lines.append((int(m.group(1)), line))
    want = words(question)
    scored = [(score(want, line), n, line) for n, line in lines]
    hits = sorted([x for x in scored if x[0] > 0], key=lambda x: (-x[0], x[1]))[:MAX_HITS]
    basics = [x for x in scored if x[1] <= BASICS and x[0] == 0]
    pool = hits + basics if hits else scored[:FALLBACK]
    chosen, used = [], 0
    for _, n, line in pool:
        if used + len(line) > budget:
            continue
        chosen.append((n, line))
        used += len(line)
    chosen.sort()
    return "\n".join(line for _, line in chosen), {n for n, _ in chosen}


async def answer(conn: sqlite3.Connection, llm: LLMClient, model: str, entity_id: int, question: str) -> dict[str, Any]:
    ent = conn.execute("SELECT name, year FROM entities WHERE id = ?", (entity_id,)).fetchone()
    evidence, mapping = historian.build_evidence(conn, entity_id)
    if not mapping:
        return {"ok": False, "html": f"<p>{NOT_FOUND}</p>"}
    text, allowed = select(evidence, question)
    texts = {n: conn.execute("SELECT statement FROM claims WHERE id = ?", (mapping[n],)).fetchone()[0] for n in allowed}
    user = (f"Album: {ent['name']}{f' ({ent[1]})' if ent[1] else ''}\n\nEvidence:\n{text}\n\n"
            f"Question: {question}\n/no_think")
    reply = historian.strip_thinking(await llm.chat(
        model, [{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}],
        temperature=0.1, num_ctx=8192))
    reply = split_citations(reply)
    reply = re.sub(r"\[E(\d+)\]", lambda m: m.group(0) if int(m.group(1)) in allowed else "", reply).strip()
    cited = {int(n) for n in historian.CITE.findall(reply)}
    if "NOT IN SOURCES" in reply.upper() or not cited:
        return {"ok": False, "html": f"<p>{NOT_FOUND}</p>"}
    if historian.unsupported_numbers(reply, texts, known=f"{ent['name']} {ent['year'] or ''}"):
        return {"ok": False, "html": "<p>The answer included details Mneme couldn't match to its sources, "
                                     "so it isn't shown. Try asking another way.</p>"}
    return {"ok": True, "html": explorer.render_notes(reply), "cited": sorted(cited)}

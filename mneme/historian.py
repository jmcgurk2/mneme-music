"""The Historian: writes album notes from stored evidence only, then checks them.

Evidence is numbered E1..En from the `claims` table. The model must cite [E#] for
facts. The checker rejects unknown citations and too many uncited paragraphs, and
asks once for a corrected draft before giving up.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from typing import Any
import re
import sqlite3
from dataclasses import dataclass, field

from .clients.llm import LLMClient

MAX_EVIDENCE_CHARS = 30000   # MusicBrainz and the album's own article
MAX_CONTEXT_CHARS = 12000    # the band's history, members' biographies and songs' articles (stories.py)
NUM_CTX = 14336  # evidence (~10.5K tokens at most) + instructions + the reply

SYSTEM = """You are a music historian writing liner notes for a private home music library.

Rules:
- Use ONLY facts found in the numbered evidence. Cite every factual sentence with [E#] markers, e.g. [E3] or [E3][E7].
- Never invent people, dates, places, quotes, chart positions or anecdotes. If the evidence doesn't say it, leave it out.
- Lead with the human story when the evidence has it: how the musicians came together, where they lived and worked,
  who influenced or taught whom, tensions and fallings-out, what inspired the songs, memorable moments in the making.
  Evidence labelled [Name — Section] comes from the band's, members' or songs' own articles: use what bears on this album.
- Separate fact from interpretation. Musical observations of your own go only in "What to listen for", written as suggestions.
- If sources disagree, say so.
- Plain, warm, precise English. No hype words ("iconic", "masterpiece", "legendary") unless quoting a cited critic.
- Return JSON only, no other text: {"short": "...", "full": "..."}
  - "short": 80-150 words, one paragraph, the essential story of the album, with [E#] citations.
  - "full": 600-1100 words of Markdown in two parts, sections only when the evidence supports them:
    1. The background stories, told like a friend who knows the history:
       "## The story" (200-450 words): the people and events behind the album: how the musicians came
       together, where they lived and worked, who influenced or taught whom, tensions and fallings-out,
       what inspired it, memorable moments in the making.
       "## The songs": the stories behind particular songs.
       Keep chart positions, sales figures and reviews out of these two sections.
    2. The notes, the official write-up: "## Recording", "## Who played", "## Reception", "## What to listen for".
    Leave out a section rather than pad it.
"""

ARTIST_SYSTEM = """You are a music historian writing the story of a band or musician for a private home music library.

Rules:
- Use ONLY facts found in the numbered evidence. Cite every factual sentence with [E#] markers, e.g. [E3] or [E3][E7].
- Never invent people, dates, places, quotes, chart positions or anecdotes. If the evidence doesn't say it, leave it out.
- Tell it as a story about people: where they grew up, how they met, who taught or inspired them, where they lived and
  worked, the breaks and setbacks, line-up changes, tensions and fallings-out, what drove the music.
  Evidence labelled [Name — Section] comes from the artist's or a member's own article.
- Separate fact from interpretation. If sources disagree, say so.
- Plain, warm, precise English. No hype words ("iconic", "masterpiece", "legendary") unless quoting a cited critic.
- Return JSON only, no other text: {"short": "...", "full": "..."}
  - "short": 80-150 words, one paragraph: who they are and what makes their story worth knowing, with [E#] citations.
  - "full": 500-1000 words of Markdown, sections only when the evidence supports them:
    "## The story": how it began, the people and the early years.
    "## Through the years": the career album by album, line-up changes, breakthroughs, hard times.
    "## Sound and influence": who shaped their music, and whom they shaped, as the evidence tells it.
    Keep sales figures to a sentence or two. Leave out a section rather than pad it.
"""


@dataclass
class Draft:
    short: str
    full: str
    cited: list[int] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems


def build_evidence(conn: sqlite3.Connection, entity_id: int) -> tuple[str, dict[int, int]]:
    """Numbered evidence text and a map from E-number to claim id. MusicBrainz facts first."""
    rows = conn.execute(
        "SELECT c.id, c.statement, s.kind FROM claims c JOIN sources s ON s.id = c.source_id "
        "WHERE c.entity_id = ? ORDER BY CASE s.kind WHEN 'musicbrainz' THEN 0 ELSE 1 END, c.id",
        (entity_id,),
    ).fetchall()
    lines, mapping, used, extra = [], {}, 0, 0
    for r in rows:
        context = r["kind"] == "wikipedia_context"
        line = f"E{len(mapping) + 1} ({'wikipedia' if context else r['kind']}): {r['statement']}"
        if context:  # its own budget, so a long album article doesn't crowd out the people's stories
            if extra + len(line) > MAX_CONTEXT_CHARS:
                continue
            extra += len(line)
        else:
            if used + len(line) > MAX_EVIDENCE_CHARS:
                continue
            used += len(line)
        mapping[len(mapping) + 1] = r["id"]
        lines.append(line)
    return "\n".join(lines), mapping


def strip_thinking(text: str) -> str:
    return re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()


def parse_json(text: str) -> dict:
    text = strip_thinking(text)
    text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M).strip()
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < start:
        raise ValueError("no JSON object in reply")
    return json.loads(text[start:end + 1])


CITE = re.compile(r"\[E(\d+)\]")


def blocks(text: str) -> list[str]:
    """Split Markdown into heading lines and paragraphs, even when a heading has no blank line after it."""
    out: list[str] = []
    for chunk in (text or "").split("\n\n"):
        para: list[str] = []
        for line in chunk.split("\n"):
            if line.strip().startswith("#") or re.match(r"[-*] ", line.strip()):  # headings and list items stand alone
                if para:
                    out.append(" ".join(para).strip())
                    para = []
                out.append(line.strip())
            elif line.strip():
                para.append(line.strip())
        if para:
            out.append(" ".join(para).strip())
    return [b for b in out if b]


WORDS = dict(enumerate("zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen "
                       "fifteen sixteen seventeen eighteen nineteen twenty".split()))
NUMBER = re.compile(r"(?<![\w\[])(\d[\d,]*(?:\.\d+)?)(?![\w\]])")
SENTENCE = re.compile(r"(?<=[.!?])\s+(?=[A-Z*'\"“‘(])")


def unsupported_numbers(text: str, evidence: dict[int, str], known: str = "") -> list[str]:
    """Numbers in a cited sentence that appear in none of the evidence it cites.

    `known` holds facts the model was given directly (album title and year), which need no citation."""
    out = []
    everywhere = " ".join(evidence.values())
    for sentence in SENTENCE.split(text.replace("\n", " ")):
        cites = [int(n) for n in CITE.findall(sentence)]
        if not cites:
            continue
        support = " ".join([known, *(evidence.get(n, "") for n in cites)]).replace(",", "")
        for num in NUMBER.findall(CITE.sub("", sentence)):
            num = num.rstrip(",")  # "in 1986, releasing…": the comma is punctuation, not part of the number
            if num.replace(",", "") in support:
                continue
            # "8-track" or "13 songs" where the source says "eight-track" or "thirteen songs"
            if num.isdigit() and int(num) in WORDS and re.search(rf"\b{WORDS[int(num)]}\b", support, re.I):
                continue
            # a year that's in the evidence, just not in the passage cited, is a citation slip, not an invention;
            # chart places, sales and other figures still have to be in the passage they cite
            if re.fullmatch(r"(19|20)\d\d", num) and re.search(rf"\b{num}\b", everywhere):
                continue
            out.append(f"{num} (in: {sentence.strip()[:90]})")
    return out


def check(short: str, full: str, valid: set[int], evidence: dict[int, str] | None = None,
          known: str = "") -> Draft:
    """Every citation must exist; most paragraphs must cite something; numbers and track titles must be in the
    cited evidence."""
    problems = []
    cited = sorted({int(n) for n in CITE.findall(short + "\n" + full)})
    unknown = [n for n in cited if n not in valid]
    if unknown:
        problems.append(f"cites evidence that doesn't exist: {', '.join(f'E{n}' for n in unknown)}")
    if not CITE.search(short):
        problems.append("the short note has no citations")
    paras = [p for p in blocks(full) if not p.startswith("#")]
    listen = full.split("## What to listen for")[0]
    factual = [p for p in paras if p in listen]
    uncited = [p for p in factual if not CITE.search(p)]
    if factual and len(uncited) > max(1, len(factual) // 4):
        problems.append(f"{len(uncited)} of {len(factual)} factual paragraphs have no citation")
    words = len(re.sub(CITE, "", short).split())
    if words > 190:
        problems.append(f"the short note is {words} words (limit 150)")
    if len(full.split()) < 150:
        problems.append("the full note is too short")
    if evidence:
        bad = unsupported_numbers(short + "\n" + full, evidence, known)
        if bad:
            problems.append("numbers not found in the evidence they cite: " + "; ".join(bad[:5]))
        tracks = unsupported_tracks(short + "\n" + full, evidence)
        if tracks:
            problems.append("tracks not named in the evidence they cite: " + "; ".join(tracks[:5]))
    return Draft(short, full, [n for n in cited if n in valid], problems)


def as_text(value: Any) -> str:
    """The model sometimes returns a note as sections ({"The story": "…"}) or a list of paragraphs: make it one
    markdown text with "## " headings, instead of saving Python's printout of the structure."""
    if isinstance(value, dict):
        parts = []
        for key, body in value.items():
            body = as_text(body).strip()
            if body.startswith("#"):
                parts.append(body)
            else:
                title = str(key).strip().lstrip("#").strip().replace("_", " ")
                parts.append(f"## {title[:1].upper() + title[1:]}\n\n{body}" if title else body)
        return "\n\n".join(p for p in parts if p)
    if isinstance(value, (list, tuple)):
        return "\n\n".join(as_text(v).strip() for v in value if as_text(v).strip())
    return "" if value is None else str(value)


# a quoted title: 'Peg', “Deacon Blues,” "Josie" (the comma or full stop may sit inside the quotes)
QUOTED = re.compile(r"(?:^|(?<=[\s(—–-]))['‘“\"]([^'’”\"\n]{1,80}?)[,.]?['’”\"](?=[\s,.;:!?)\]]|$)")


def _fold(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", text.lower())


def track_titles(evidence: Iterable[str]) -> set[str]:
    """The album's track titles, folded, from the 'Track list:' line of the evidence."""
    titles: set[str] = set()
    for text in evidence:
        if text.startswith("Track list:"):
            titles |= {_fold(t) for t in re.findall(r"(?:^Track list: |; )\d+\. ([^;]+)", text.rstrip("."))}
    titles.discard("")
    return titles


CREDIT = re.compile(r"^[^:\[\n]{2,80}: [^“\n]*\bon “")  # MusicBrainz: 'Larry Carlton: guitar on “Black Cow”, …'


def unsupported_tracks(text: str, evidence: dict[int, str]) -> list[str]:
    """Track titles named in a sentence that cites a track-by-track credit, where none of the evidence it cites
    mentions them: 'X played guitar on "Peg"' must cite a credit that has "Peg" in it. Sentences citing only
    articles are left alone ('the title track', 'songs like …' are the article's own words)."""
    titles = track_titles(evidence.values())
    if not titles:
        return []
    out = []
    for block in blocks(text):
        for sentence in SENTENCE.split(block):
            cites = [int(n) for n in CITE.findall(sentence)]
            if not any(CREDIT.match(evidence.get(n, "")) for n in cites):
                continue
            support = _fold(" ".join(evidence.get(n, "") for n in cites))
            for quoted in QUOTED.findall(CITE.sub("", sentence)):
                title = _fold(quoted)
                if title in titles and title not in support:
                    out.append(f"“{quoted.strip(' ,.')}” (in: {sentence.strip()[:90]})")
    return out


def known_facts(ent: sqlite3.Row, evidence: Iterable[str]) -> str:
    """What the model may state without a citation: the title, the year and how many tracks the album has."""
    known = f"{ent['name']} {ent['year'] or ''}"
    for text in evidence:
        if text.startswith("Track list:"):
            numbers = [int(n) for n in re.findall(r"(?:^Track list: |; )(\d+)\. ", text)]
            if numbers:
                known += f" {max(numbers)} tracks"
    return known


def plain_short(short: str) -> str:
    """The short note for other apps (Music Assistant, Jellyfin): citations removed, source line added."""
    text = re.sub(r"\s*\[E\d+\]", "", short).strip()
    return f"{text}\n\nNotes by Mneme (AI-written) from MusicBrainz and Wikipedia."


async def write_dossier(conn: sqlite3.Connection, llm: LLMClient, entity_id: int, model: str,
                        feedback: str | None = None) -> Draft:
    ent = conn.execute("SELECT name, year, kind FROM entities WHERE id = ?", (entity_id,)).fetchone()
    is_artist = ent["kind"] in ("artist", "person")
    evidence, mapping = build_evidence(conn, entity_id)
    texts = {n: conn.execute("SELECT statement FROM claims WHERE id = ?", (cid,)).fetchone()[0]
             for n, cid in mapping.items()}
    if not mapping:
        raise ValueError(f"no evidence for this {'artist' if is_artist else 'album'} yet")
    review = (f"A reviewer read the previous version and said: “{feedback}”. Fix that, still using only the evidence.\n\n"
              if feedback else "")
    subject = f"Artist: {ent['name']}" if is_artist else f"Album: {ent['name']}{f' ({ent[1]})' if ent[1] else ''}"
    user = f"{subject}\n\nEvidence:\n{evidence}\n\n{review}Write the JSON now. /no_think"
    messages = [{"role": "system", "content": ARTIST_SYSTEM if is_artist else SYSTEM}, {"role": "user", "content": user}]
    draft = None
    for attempt in range(2):
        reply = await llm.chat(model, messages, temperature=0.3, num_ctx=NUM_CTX)
        try:
            data = parse_json(reply)
            draft = check(as_text(data.get("short", "")), as_text(data.get("full", "")), set(mapping), texts,
                          known=known_facts(ent, texts.values()))
        except (ValueError, json.JSONDecodeError) as err:
            draft = Draft("", "", problems=[f"reply was not valid JSON: {err}"])
        if draft.ok:
            break
        messages += [{"role": "assistant", "content": reply},
                     {"role": "user", "content": "Fix these problems and return the full JSON again: "
                      + "; ".join(draft.problems) + " /no_think"}]
    if not draft.ok and conn.execute("SELECT 1 FROM dossiers WHERE entity_id = ? AND length = 'full' "
                                     "AND status IN ('draft', 'approved')", (entity_id,)).fetchone():
        return draft  # a failed rewrite keeps the story that's there; the problems are in the job log
    claim_ids = json.dumps([mapping[n] for n in draft.cited])
    status = "draft" if draft.ok else "rejected"
    for length, body in (("short", draft.short), ("full", draft.full)):
        conn.execute(
            "INSERT INTO dossiers (entity_id, length, body, claim_ids, model, status, problems) VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(entity_id, length) DO UPDATE SET body = excluded.body, claim_ids = excluded.claim_ids, "
            "model = excluded.model, status = excluded.status, problems = excluded.problems, created_at = datetime('now')",
            (entity_id, length, body, claim_ids, model, status, json.dumps(draft.problems)),
        )
    if draft.ok:
        conn.execute("DELETE FROM search_text WHERE entity_id = ? AND kind = 'dossier'", (entity_id,))
        conn.execute("INSERT INTO search_text (title, body, entity_id, kind) VALUES (?, ?, ?, 'dossier')",
                     (ent["name"], re.sub(CITE, "", draft.full), entity_id))
    return draft

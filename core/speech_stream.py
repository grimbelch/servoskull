"""Cut a reply into speakable sentences while it is still streaming in.

The model's text arrives in small deltas; SentenceCutter buffers them and hands
back complete sentences as soon as they end, so each one can be synthesized and
spoken while the rest of the reply is still being written. Pure text logic, no
audio or threads, so it can be unit-tested on its own.
"""

from __future__ import annotations

import re

# A sentence ends at . ! ? or … (optionally followed by a closing quote/bracket)
# and whitespace, or at a line break. Tag-only lines such as "[SPOTIFY: …]" end
# at the newline that follows them.
_BOUNDARY = re.compile(r"(?<=[.!?…])[\"'”’)\]]*\s+|\n+")
# Clause boundary for low-latency first-chunk splitting (never cuts numbers like "3, 2, 1").
_CLAUSE_BOUNDARY = re.compile(r"(?:(?<=[,;:])\s+(?!\d)|(?<=—)\s+)")
# A period after these is an abbreviation or an initial, not a sentence end.
_ABBREV = re.compile(r"(?:\b(?:mr|mrs|ms|dr|st|vs|e\.g|i\.e|etc|no|vol|approx)|\b[A-Za-z])\.$", re.I)


class SentenceCutter:
    """Feed text deltas in; get finished sentences out.

    Very short sentences ("Yes.") are held and merged with the next so playback
    isn't a string of tiny clips, and text after an unclosed "[" is never cut, so
    a bracketed command spanning several deltas stays whole.

    When `first_min_chars` / `first_clause_chars` are set (e.g. for live voice
    streaming), only the *first* emitted chunk uses the tighter threshold and
    may break on a clause boundary (, ; : —) once buffered text reaches
    `first_clause_chars`, shaving time-to-first-audio without fragmenting the
    rest of the reply.
    """

    def __init__(
        self,
        min_chars: int = 25,
        *,
        first_min_chars: int | None = None,
        first_clause_chars: int = 0,
    ):
        self.min_chars = min_chars
        self.first_min_chars = first_min_chars
        self.first_clause_chars = max(0, int(first_clause_chars or 0))
        self._buf = ""
        self._pending = ""
        self._emitted_any = False

    def feed(self, delta: str) -> list[str]:
        self._buf += delta or ""
        out: list[str] = []
        while True:
            sentence = self._take_sentence()
            if sentence is None:
                break
            merged = f"{self._pending} {sentence}".strip()
            need = (
                self.first_min_chars
                if (not self._emitted_any and self.first_min_chars is not None)
                else self.min_chars
            )
            if len(merged) >= need:
                out.append(merged)
                self._pending = ""
                self._emitted_any = True
            else:
                self._pending = merged
        if not self._emitted_any and self.first_clause_chars > 0:
            clause = self._take_first_clause()
            if clause is not None:
                out.append(clause)
                self._emitted_any = True
        return out

    def flush(self) -> list[str]:
        """Return whatever is left (call once the stream has ended)."""
        rest = f"{self._pending} {self._buf}".strip()
        self._pending = ""
        self._buf = ""
        if rest:
            self._emitted_any = True
            return [rest]
        return []

    def _safe_limit(self) -> int:
        limit = len(self._buf)
        open_idx = self._buf.rfind("[")
        if open_idx != -1 and self._buf.find("]", open_idx) == -1:
            limit = open_idx  # don't cut inside an unclosed [tag]
        return limit

    def _take_sentence(self) -> str | None:
        limit = self._safe_limit()
        pos = 0
        while True:
            m = _BOUNDARY.search(self._buf, pos, limit)
            if m is None:
                return None
            candidate = self._buf[:m.start()].rstrip()
            if m.group().startswith("\n") or not _ABBREV.search(candidate):
                sentence = self._buf[:m.end()].strip()
                self._buf = self._buf[m.end():]
                return sentence
            pos = m.end()  # "Dr. " – keep looking for the real end

    @staticmethod
    def _inside_protected_span(text: str, idx: int) -> bool:
        """True if `idx` sits inside `[...]` or an open `*...*` / `_..._` stage direction."""
        in_bracket = 0
        in_star = False
        in_under = False
        for ch in text[:idx]:
            if ch == "[":
                in_bracket += 1
            elif ch == "]" and in_bracket > 0:
                in_bracket -= 1
            elif ch == "*" and not in_bracket:
                in_star = not in_star
            elif ch == "_" and not in_bracket:
                in_under = not in_under
        return in_bracket > 0 or in_star or in_under

    def _take_first_clause(self) -> str | None:
        limit = self._safe_limit()
        prefix_len = len(self._pending) + (1 if self._pending else 0)
        if prefix_len + limit < self.first_clause_chars:
            return None
        min_clause = max(20, self.first_min_chars or 0)
        pos = 0
        while True:
            m = _CLAUSE_BOUNDARY.search(self._buf, pos, limit)
            if m is None:
                return None
            if self._inside_protected_span(self._buf, m.start()):
                pos = m.end()
                continue
            head = self._buf[:m.end()].strip()
            merged = f"{self._pending} {head}".strip()
            if len(merged) >= min_clause:
                self._pending = ""
                self._buf = self._buf[m.end():]
                return merged
            pos = m.end()

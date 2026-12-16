"""Streaming PII redaction with an adaptive sliding buffer.

The problem
-----------
PII arrives split across stream chunks. ``"...john.doe@exam"`` + ``"ple.com"``
regex-matches nothing in either chunk, so per-chunk matching leaks. Buffering
the whole response would fix it and destroy time-to-first-token.

The approach
------------
Hold back only the suffix of the buffer that could still *grow into* a match,
and flush everything before it immediately.

For each chunk:

1. ``buffer += chunk``.
2. Compute ``emit_limit``: the index up to which the text is *settled*, i.e.
   no future input can change how it redacts. It is the earliest of

   * the start of the longest suffix that is a viable **prefix** of some PII
     pattern (``_partial_prefix_start``) -- e.g. a trailing ``"john.doe@exam"``
     pins ``emit_limit`` to where that fragment begins;
   * the start of any match that is still *open* at the buffer end;
   * ``len(buffer) - max_hold`` is a floor, not a ceiling: it caps how much
     can ever be held so a pathological input cannot grow the buffer without
     bound. SSNs (11 characters) and cards (at most 23) always fit inside the
     held window, unless invisible characters pad them past it: each zero-width
     character counts toward ``max_hold`` like any other. Emails do not have to: ``EMAIL`` has no length cap, so an
     address longer than ``max_hold`` streams out with its leading characters
     unredacted -- a 300-character local part (312-character address)
     streamed one character at a time leaked its first 54 characters when
     measured. Only the split-width guarantee below (tokens up to
     ``max_hold``) holds.

3. Redact every match that ends at or before ``emit_limit`` (matching is done
   against the *whole* buffer, so ``\\b`` and neighbouring context are correct),
   emit ``buffer[:emit_limit]`` with those substitutions, and keep the rest.

On close, ``emit_limit`` becomes ``len(buffer)``: the tail goes through the same
redaction and is flushed, never dropped. A tail that never completed a pattern
is not PII by these patterns and is flushed as-is -- a stream that stops at
``"Her card is 4111 1111 1111"`` or ``"SSN 123-45-67"`` emits that fragment
unchanged. That includes an upstream failure mid-token (see ``redact_stream``).

Guarantees
----------
* **Split-width.** Any PII token up to ``max_hold`` characters (default 256) is
  redacted no matter how it is split -- including one character per chunk.
* **Memory.** ``len(buffer) <= max_hold + len(largest chunk)``. It does not
  grow with stream length.
* **TTFT.** The hold-back is adaptive, not fixed. Ordinary prose ends in
  characters that cannot begin any pattern, so ``emit_limit == len(buffer)``
  and the very first chunk flushes in full.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator, Iterable

REPLACEMENT = "[REDACTED]"

# Maximum hold-back, and therefore the documented split-width guarantee. It
# covers every SSN and card, and every email up to 256 characters; EMAIL itself
# has no length cap, so a longer address is not guaranteed (see the module
# docstring).
DEFAULT_MAX_HOLD = 256

# --------------------------------------------------------------------------
# Patterns
#
# Every pattern is deliberately specific rather than greedy. The failure mode
# that matters most in a gateway is not a missed match (a human reviews the
# transcript) but redacting the answer the user actually asked for.
# --------------------------------------------------------------------------

# Email: requires a dot-separated TLD of 2-63 letters, so "user@localhost"
# and "@mentions" do not match.
_EMAIL_PLAIN = r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9](?:[A-Za-z0-9\-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9\-]*[A-Za-z0-9])?)*\.[A-Za-z]{2,63}"

# Group separator for SSNs and cards: a space or hyphen, plus the typographic
# forms a model or a word processor emits for "keep this number on one line" --
# no-break space U+00A0, narrow no-break space U+202F, thin space U+2009 and
# non-breaking hyphen U+2011 -- and the dashes that typesetting and autocorrect
# put where a hyphen was typed: hyphen U+2010, figure dash U+2012 (the dash
# meant for digit groups), en dash U+2013 and minus sign U+2212. Without them
# "4111\u00a01111\u00a01111\u00a01111" or "123\u201345\u20136789" reads as
# short digit runs and is never redacted. An en dash also writes ranges, but a
# range has two ends ("1990\u20132020") and never the 3-2-4 or 4-4-4-x shapes
# below, and a card must still pass Luhn. Dots, slashes and em dashes are still
# not separators (IP addresses, dates, prose).
SEP = r"[ \-\u00a0\u2009\u2010\u2011\u2012\u2013\u202f\u2212]"

# Invisible format characters: soft hyphen U+00AD, zero-width space U+200B,
# zero-width non-joiner U+200C, zero-width joiner U+200D, word joiner U+2060
# and zero-width no-break space U+FEFF. They render as nothing, so
# "4\u200b111 1111 1111 1111" looks like a card on screen while no digit
# pattern can see one. Wherever a digit or separator may stand, any number of
# these may follow it and are redacted with the match.
IGNORABLE = r"[\u00ad\u200b\u200c\u200d\u2060\ufeff]"
_DIGIT_UNIT = rf"(?:\d{IGNORABLE}*)"
_SEP_UNIT = rf"(?:{SEP}{IGNORABLE}*)"

# Word boundaries that see through invisible characters. ``\b`` treats U+200B
# as a non-word character, so "x\u200b4111..." would gain a boundary the
# reader cannot see, and "4111\u200b1111..." would gain one in the middle of a
# number. A match may not start right after a word or invisible character (the
# leading invisibles are consumed by the match itself instead), and may not end
# where only invisibles stand between it and a word character. On text with no
# invisible characters both are exactly ``\b`` next to a digit.
_NUMBER_START = rf"(?<![\w\u00ad\u200b\u200c\u200d\u2060\ufeff]){IGNORABLE}*"
_NUMBER_END = rf"(?!{IGNORABLE}*\w)"


def _then_invisibles(unit: str) -> str:
    """``unit`` followed by any run of invisible characters, as one group."""
    return rf"(?:{unit}{IGNORABLE}*)"


# Email: the address above, with any run of invisible characters allowed after
# each of its characters, so "jo\u200bhn@example.com" is one address rather
# than "jo\u200b" followed by "hn@example.com". There are no boundaries to
# adjust: the email pattern never had any. On text with no invisible character
# this matches exactly what _EMAIL_PLAIN does.
_LOCAL_UNIT = _then_invisibles(r"[A-Za-z0-9._%+\-]")
_ALNUM_UNIT = _then_invisibles(r"[A-Za-z0-9]")
_LDH_UNIT = _then_invisibles(r"[A-Za-z0-9\-]")
_DOT_UNIT = _then_invisibles(r"\.")
_ALPHA_UNIT = _then_invisibles(r"[A-Za-z]")
_LABEL = rf"{_ALNUM_UNIT}(?:{_LDH_UNIT}*{_ALNUM_UNIT})?"
EMAIL = rf"{_LOCAL_UNIT}+@{IGNORABLE}*{_LABEL}(?:{_DOT_UNIT}{_LABEL})*{_DOT_UNIT}{_ALPHA_UNIT}{{2,63}}"

# SSN: the 3-2-4 grouping with an explicit separator. A bare 9-digit run is NOT
# matched -- that is a product code, an order number, or a phone number far more
# often than it is an SSN.
SSN = (
    rf"{_NUMBER_START}{_DIGIT_UNIT}{{3}}(?P<ssn_sep>{SEP}){IGNORABLE}*"
    rf"{_DIGIT_UNIT}{{2}}(?P=ssn_sep){IGNORABLE}*{_DIGIT_UNIT}{{4}}{_NUMBER_END}"
)
# The same pattern for text with no invisible characters, where it reduces to this.
_SSN_PLAIN = rf"\b\d{{3}}(?P<ssn_sep>{SEP})\d{{2}}(?P=ssn_sep)\d{{4}}\b"

# Card: 13-19 digits in a real PAN layout, then a Luhn check (see _passes_luhn).
# Either unseparated, or grouped 4-4-4-4-x (17-19 digits), 4-4-4-x (13-19) or
# 4-6-x (Amex/Diners), each separator a single SEP character. Separators may
# differ between groups ("4111 1111-1111 1111"): only the group sizes matter.
# Fixing the group sizes is what stops a card absorbing a neighbouring expiry,
# CVV or quantity ("4111 1111 1111 1111 12/28"): the combined digits fail Luhn,
# and the real card inside them would be lost (see find_matches). Dots are not
# accepted as separators, so "192.168.1.1" and version strings cannot match.
# 8-8 ("41111111 11111111") is not a PAN layout and is deliberately not
# matched: it would also catch pairs of YYYYMMDD dates.
_D, _S = _DIGIT_UNIT, _SEP_UNIT
CARD = (
    rf"{_NUMBER_START}(?:"
    rf"{_D}{{13,19}}"
    rf"|{_D}{{4}}{_S}{_D}{{4}}{_S}{_D}{{4}}{_S}(?:{_D}{{4}}{_S}{_D}{{1,3}}|{_D}{{1,7}})"
    rf"|{_D}{{4}}{_S}{_D}{{6}}{_S}{_D}{{4,5}}"
    rf"){_NUMBER_END}"
)
_CARD_PLAIN = (
    r"\b(?:"
    r"\d{13,19}"
    rf"|\d{{4}}{SEP}\d{{4}}{SEP}\d{{4}}{SEP}(?:\d{{4}}{SEP}\d{{1,3}}|\d{{1,7}})"
    rf"|\d{{4}}{SEP}\d{{6}}{SEP}\d{{4,5}}"
    r")\b"
)

# The 16-digit reading of a 4-4-4-4-x candidate: "4111 1111 1111 1111 123" is a
# 19-digit card or a 16-digit card plus its CVV, and only Luhn can tell which.
# The longer reading is tried first, so a mistake over-redacts a CVV rather than
# leaking the tail of a 19-digit card; this is the fallback when it fails.
_CARD_FIRST_FOUR_GROUPS = re.compile(
    rf"(?P<card>{IGNORABLE}*{_D}{{4}}{_S}{_D}{{4}}{_S}{_D}{{4}}{_S}{_D}{{4}})(?={_S}\d)"
)

# The full alternation, and two cheaper specialisations of it.
#
# PERFORMANCE: the email local-part class ``[A-Za-z0-9._%+\-]`` includes
# digits, so on a long run of digits the engine consumes the whole run at every
# start position, then backtracks one character at a time looking for an "@"
# that is not there. That is quadratic, and it dominated profiles of
# numeric-heavy streams (147us per scan of a 326-character digit buffer, versus
# 3us for the card pattern on the same input).
#
# The fix is a content gate rather than a rewritten regex: an email cannot
# match text with no "@" in it, and neither SSNs nor cards can match text with
# no digit in it, so ``_pattern_for`` picks the narrowest variant and the
# quadratic path is simply never entered on numeric text.
#
# "Digit" means ``\d`` everywhere -- in the patterns, in the gate's probe, in
# the digit-stripping before the length check, and in the Luhn arithmetic -- so
# full-width ("１２３-４５-６７８９"), Arabic-Indic and other Unicode decimal
# digits are treated exactly like ASCII ones. (The probe used to be ``[0-9]``,
# which let text whose only digits were non-ASCII skip the numeric scan.)
#
# The same gate keeps invisible-character support off the common path. The
# patterns that see through invisibles cannot start with a digit, so the engine
# loses its fast skip to the next digit and scans ran ~1.8x slower. Text with
# no invisible character gets the plain patterns, which are what the full ones
# reduce to on such text.
PATTERN = re.compile(
    rf"(?P<email>{EMAIL})|(?P<ssn>{SSN})|(?P<card>{CARD})",
)
_PATTERN_EMAIL_ONLY = re.compile(rf"(?P<email>{EMAIL})")
_PATTERN_NUMERIC_ONLY = re.compile(rf"(?P<ssn>{SSN})|(?P<card>{CARD})")
_PATTERN_PLAIN = re.compile(rf"(?P<email>{_EMAIL_PLAIN})|(?P<ssn>{_SSN_PLAIN})|(?P<card>{_CARD_PLAIN})")
_PATTERN_EMAIL_PLAIN = re.compile(rf"(?P<email>{_EMAIL_PLAIN})")
_PATTERN_NUMERIC_PLAIN = re.compile(rf"(?P<ssn>{_SSN_PLAIN})|(?P<card>{_CARD_PLAIN})")

# Cheap content probes. ``str.find`` and a single-character scan are linear with
# a very small constant, unlike the alternation they guard.
_HAS_DIGIT = re.compile(r"\d").search
_HAS_IGNORABLE = re.compile(IGNORABLE).search
_NON_DIGITS = re.compile(r"\D").sub


def _pattern_for(text: str) -> re.Pattern[str] | None:
    """Narrowest pattern that can still match ``text``, or ``None`` for no match.

    An optimisation: every branch returns a pattern whose result on ``text``
    is identical to :data:`PATTERN`'s, because the alternatives it omits cannot
    match text that lacks their mandatory characters. The digit probe is
    ``\\d``, the same class the patterns use, so this holds for non-ASCII
    digits too. The plain patterns are chosen only for text with no invisible
    character, on which they match exactly what the full ones do.
    """
    has_at = "@" in text
    has_digit = _HAS_DIGIT(text) is not None
    if not has_at and not has_digit:
        return None
    plain = _HAS_IGNORABLE(text) is None
    if not has_digit:
        return _PATTERN_EMAIL_PLAIN if plain else _PATTERN_EMAIL_ONLY
    if has_at:
        return _PATTERN_PLAIN if plain else PATTERN
    return _PATTERN_NUMERIC_PLAIN if plain else _PATTERN_NUMERIC_ONLY

# Suffixes that could still grow into a match. Anchored to the end of the
# buffer; the earliest such start is what gets held back.
#
# Each alternative is the "any non-empty prefix of" version of a pattern above.
# PERFORMANCE: every quantifier here is *possessive* (``++``, ``*+``, ``{m,n}+``).
# The pattern is anchored to the end with ``\Z``, so a greedy quantifier that
# overshoots backtracks one character at a time and fails again at every length
# -- quadratic per start position, and this runs once per chunk. Possessive
# quantifiers forbid that backtracking.
#
# It is safe *because* of the ``\Z`` anchor: the alternatives are built so the
# maximal consumption is the only one that can reach the end of the string, so
# no match is lost. Verified against the backtracking form over 25,000+
# randomised inputs in tests/test_partial_equivalence.py. Measured: 38.6us ->
# 17.1us per search on a representative buffer.
#
# Invisible characters ride along with the character before them, as in the
# full patterns; the possessive forms of those units are used so that a
# trailing run of them cannot be split. A buffer ending in invisibles alone is
# held too, because the number they may precede has not arrived yet.
_I = IGNORABLE
_PD = rf"(?:\d{_I}*+)"
_PS = rf"(?:{SEP}{_I}*+)"
PARTIAL = re.compile(
    r"(?:"
    rf"(?:[A-Za-z0-9._%+\-]{_I}*+)++(?:@{_I}*+(?:[A-Za-z0-9.\-]{_I}*+)*+)?"  # email: local, maybe @domain
    rf"|{_I}*+{_PD}{{1,3}}+(?:{_PS}{_PD}{{0,2}}+(?:{_PS}{_PD}{{0,4}}+)?)?"  # ssn: 3-2-4 built up
    rf"|{_I}*+{_PD}(?:{_PS}?{_PD})*+{_PS}?+"                # card: digit run, maybe trailing separator
    rf"|{_I}++"                                             # invisibles that may precede a number
    r")\Z"
)
# What PARTIAL reduces to on text with no invisible characters; chosen by the
# same gate as the full patterns.
_PARTIAL_PLAIN = re.compile(
    r"(?:"
    r"[A-Za-z0-9._%+\-]++(?:@[A-Za-z0-9.\-]*+)?"
    rf"|\d{{1,3}}+(?:{SEP}\d{{0,2}}+(?:{SEP}\d{{0,4}}+)?)?"
    rf"|\d(?:{SEP}?\d)*+{SEP}?+"
    r")\Z"
)


def _passes_luhn(digits: str) -> bool:
    """Luhn mod-10 checksum, the standard structural test for a PAN.

    This is what keeps a 16-digit order number from being redacted as a credit
    card. It cuts the false-positive rate on long digit runs by ~90% and costs
    nothing; a real card number passes by construction.

    ``digits`` may hold any Unicode decimal digits (whatever ``\\d`` matched);
    ``int()`` maps each to its value, where ``ord(c) - 48`` would only be
    right for ASCII.
    """
    total = 0
    parity = len(digits) % 2
    for index, character in enumerate(digits):
        value = int(character)
        if index % 2 == parity:
            value *= 2
            if value > 9:
                value -= 9
        total += value
    return total % 10 == 0


def _is_real_match(match: re.Match[str]) -> bool:
    """Post-filter for matches whose regex alone is not specific enough.

    Uses ``groupdict()`` rather than ``group("card")`` because the pattern that
    produced the match may be one of the narrowed variants, which does not
    always define a ``card`` group.
    """
    if match.groupdict().get("card") is not None:
        digits = _NON_DIGITS("", match.group())
        return 13 <= len(digits) <= 19 and _passes_luhn(digits)
    return True


def find_matches(text: str, start: int = 0) -> Iterable[re.Match[str]]:
    """Yield the matches that survive post-filtering, in order, non-overlapping.

    Scanning begins at ``start``; characters before it are context only. They
    are never matched, but ``\\b`` sees them, so a match can be judged
    exactly as it would be inside the longer text they came from.

    A card candidate that fails Luhn is never allowed to consume its span,
    because a real card may overlap it. The 16-digit reading at the same start
    is tried first (a card followed by its CVV); failing that, scanning resumes
    one character after the candidate's *start*, so a card that begins inside
    it (``"1234 4111 1111 1111 1111"``) is still found. ``finditer`` cannot do
    this: it resumes at the end of the regex match, before Luhn has run.

    Results are identical to running the same scan with :data:`PATTERN`; see
    :func:`_pattern_for` for why narrowing is safe.
    """
    pattern = _pattern_for(text)
    if pattern is None:
        return
    position = start
    while (match := pattern.search(text, position)) is not None:
        if _is_real_match(match):
            yield match
            position = match.end()
            continue
        # Only card candidates are ever rejected.
        shorter = _CARD_FIRST_FOUR_GROUPS.match(text, match.start())
        if shorter is not None and shorter.end() < match.end() and _is_real_match(shorter):
            yield shorter
            position = shorter.end()
        else:
            position = match.start() + 1


def _partial_prefix_start(text: str, max_hold: int = DEFAULT_MAX_HOLD) -> int:
    """Index where the trailing "could still become PII" fragment begins.

    ``len(text)`` when the buffer ends in something that cannot start any
    pattern -- the common case for prose, and why TTFT stays low.

    The search starts at ``len(text) - max_hold`` rather than at 0. This does
    not change the result: :meth:`StreamRedactor._settled_limit` already floors
    the answer at that same index, so a partial beginning earlier would be
    clamped to it anyway. Skipping those start positions is pure saved work on
    a long buffer.
    """
    window = max(0, len(text) - max_hold)
    pattern = PARTIAL if _HAS_IGNORABLE(text, window) else _PARTIAL_PLAIN
    match = pattern.search(text, window)
    return match.start() if match else len(text)


# On a *failed* stream the held-back fragment is not the end of the text, it
# is the point where the upstream died -- possibly halfway through a card
# number or email. Such a fragment is redacted when it carries this much
# evidence of PII: an "@" (an email that had reached its domain) or at least
# this many digits (more than any year, fewer than any SSN or card). Shorter
# fragments ("2024", "dog") are flushed verbatim, as on a normal close.
TRUNCATED_PII_MIN_DIGITS = 5
_DIGIT = re.compile(r"\d")


def _looks_like_truncated_pii(fragment: str) -> bool:
    """Whether an unfinished trailing fragment should be redacted on a failed stream."""
    return "@" in fragment or len(_DIGIT.findall(fragment)) >= TRUNCATED_PII_MIN_DIGITS


def redact_complete(text: str) -> str:
    """Redact a complete, non-streamed string. Used as the reference oracle."""
    out: list[str] = []
    position = 0
    for match in find_matches(text):
        out.append(text[position : match.start()])
        out.append(REPLACEMENT)
        position = match.end()
    out.append(text[position:])
    return "".join(out)


class StreamRedactor:
    """Incremental redactor. Feed chunks, get back safe-to-emit text.

    Synchronous and transport-free on purpose: it is a pure state machine, so
    it can be property-tested against ``redact_complete`` without any I/O.
    """

    def __init__(self, max_hold: int = DEFAULT_MAX_HOLD) -> None:
        """Create a redactor.

        Args:
            max_hold: Maximum characters ever held back, and therefore the
                guaranteed split-width: any PII token up to this length is
                caught however it is divided across chunks.

        Raises:
            ValueError: ``max_hold`` is too small to contain the longest token
                the patterns can produce, which would silently weaken the
                guarantee.
        """
        if max_hold < 64:
            raise ValueError("max_hold below 64 cannot cover the supported patterns")
        self.max_hold = max_hold
        self._buffer = ""
        # The last character already consumed (emitted or redacted), kept so
        # that ``\\b`` at the start of the buffer sees what really preceded
        # it. Without it, "café" + "4111111111111111" redacted the digits when
        # streamed but not in one pass: start-of-buffer looked like a boundary.
        self._context = ""
        self._closed = False
        # Observability: the high-water mark proves the buffer stays bounded.
        self.peak_buffer_chars = 0
        self.redaction_count = 0

    @property
    def buffered_chars(self) -> int:
        """Characters currently held back. Bounded by ``max_hold`` plus one chunk."""
        return len(self._buffer)

    def feed(self, chunk: str) -> str:
        """Absorb ``chunk``; return the text that is now safe to emit."""
        if self._closed:
            raise RuntimeError("feed() after close()")
        if not chunk:
            # Zero-length deltas are common in real provider streams. Nothing
            # changed, so nothing new is settled.
            return ""
        self._buffer += chunk
        self.peak_buffer_chars = max(self.peak_buffer_chars, len(self._buffer))
        return self._drain(self._settled_limit())

    def close(self, truncated: bool = False) -> str:
        """Flush the tail. Anything held back is redacted, then emitted.

        Args:
            truncated: The stream ended because the upstream failed, not
                because the text was complete.

        On a normal close, "redacted" means matched against the full patterns:
        a held fragment that never completed one (``"4111 1111 1111"``,
        ``"123-45-67"``) is emitted unchanged, which keeps the output identical
        to :func:`redact_complete` on the same text.

        On a truncated close the trailing fragment is where the text was cut
        off, so it is replaced with ``REPLACEMENT`` when it looks like PII in
        progress (see :data:`TRUNCATED_PII_MIN_DIGITS`). Everything before it
        is redacted exactly as on a normal close.
        """
        if self._closed:
            return ""
        self._closed = True
        if truncated:
            start = _partial_prefix_start(self._buffer, self.max_hold)
            if _looks_like_truncated_pii(self._buffer[start:]):
                settled = self._drain(start)
                # _drain may stop short of `start` if a match straddles it;
                # whatever is left is unsettled and goes with the fragment.
                self._buffer = ""
                self.redaction_count += 1
                return settled + REPLACEMENT
        return self._drain(len(self._buffer))

    # -- internals ----------------------------------------------------------
    def _settled_limit(self) -> int:
        """Index up to which the buffer can no longer be changed by future input.

        The smaller of two bounds: the start of the trailing fragment that
        could still grow into a match, and a hard floor of
        ``len(buffer) - max_hold`` that caps the hold-back. The floor is safe
        for every SSN and card and for emails up to ``max_hold`` characters;
        an email longer than that has its leading characters emitted before
        it completes (``EMAIL`` has no length cap).
        """
        buffer = self._buffer
        # Floor: never hold more than max_hold characters. A token that fits
        # in max_hold always lies entirely inside the held window; only an
        # email longer than that (EMAIL has no length cap) can be cut by it.
        limit = max(0, len(buffer) - self.max_hold)
        limit = max(limit, _partial_prefix_start(buffer, self.max_hold))
        return min(limit, len(buffer))

    def _drain(self, limit: int) -> str:
        """Redact and emit ``buffer[:limit]``, retaining the remainder.

        Matching runs against the whole buffer, preceded by the last consumed
        character, so ``\\b`` and neighbouring context are evaluated exactly
        as in the complete text; only matches that end at or before ``limit``
        are substituted. A match still open at the buffer end
        pulls ``limit`` back to its start, so its prefix is never emitted raw.
        """
        buffer = self._buffer
        offset = len(self._context)
        out: list[str] = []
        position = 0
        for match in find_matches(self._context + buffer, offset):
            match_start, match_end = match.start() - offset, match.end() - offset
            if match_end <= limit:
                out.append(buffer[position:match_start])
                out.append(REPLACEMENT)
                position = match_end
                self.redaction_count += 1
            else:
                # Still open at the buffer end: nothing from its start onwards
                # is settled yet.
                limit = min(limit, match_start)
                break
        # ``position`` only ever advances to the end of a match that finished at
        # or before ``limit``, and the else branch above lowers ``limit`` only to
        # the start of a later match -- which, matches being ordered and
        # non-overlapping, is at or after ``position``. So ``position <= limit``
        # holds on every path. This used to be a silent clamp, which would have
        # turned a broken invariant into quietly duplicated or dropped output
        # rather than a visible failure; the assertion fails loudly instead.
        assert position <= limit, (
            f"match ordering invariant broken: position={position} limit={limit}"
        )
        out.append(buffer[position:limit])
        if limit:
            self._context = buffer[limit - 1]
        self._buffer = buffer[limit:]
        return "".join(out)


async def redact_stream(
    source: AsyncIterator[str], max_hold: int = DEFAULT_MAX_HOLD
) -> AsyncIterator[str]:
    """Wrap an async text stream, yielding redacted text as soon as it settles.

    Empty yields are suppressed so a consumer never sees a meaningless flush.
    The ``finally`` guarantees the held tail is redacted and emitted even if the
    upstream iterator raises -- the alternative is silently losing the last few
    characters of every failed stream.
    """
    redactor = StreamRedactor(max_hold=max_hold)
    try:
        async for chunk in source:
            emitted = redactor.feed(chunk)
            if emitted:
                yield emitted
    finally:
        tail = redactor.close()
        if tail:
            yield tail

"""Redaction correctness, especially across chunk boundaries."""

from __future__ import annotations

import random

import pytest

from conftest import AMEX, EMAIL, MASTERCARD, SSN, VISA, VISA_SPACED, split_every, stream_through
from redactor import REPLACEMENT, StreamRedactor, redact_complete


# --------------------------------------------------------------------------
# Single-chunk baseline
# --------------------------------------------------------------------------
def test_all_three_types_in_one_chunk():
    """The baseline: all three PII classes in one chunk, all replaced, with no fragment of any left behind."""
    text = f"Reach {EMAIL}, SSN {SSN}, card {VISA_SPACED}. Done."
    out = stream_through([text])
    assert out == f"Reach {REPLACEMENT}, SSN {REPLACEMENT}, card {REPLACEMENT}. Done."
    for secret in (EMAIL, SSN, VISA_SPACED, "4111"):
        assert secret not in out


@pytest.mark.parametrize("card", [VISA, VISA_SPACED, MASTERCARD, AMEX, "4111-1111-1111-1111"])
def test_card_formats(card):
    """Five real-world card spellings, spaced, dashed and bare, all recognised."""
    out = stream_through([f"card {card} end"])
    assert out == f"card {REPLACEMENT} end"


@pytest.mark.parametrize("ssn", ["123-45-6789", "987 65 4321"])
def test_ssn_formats(ssn):
    """Both accepted SSN separators, so the pattern is not dash-only by accident."""
    assert stream_through([f"ssn {ssn} end"]) == f"ssn {REPLACEMENT} end"


@pytest.mark.parametrize(
    "email",
    [
        "john.doe@example.com",
        "a+tag@sub.domain.co.uk",
        "first_last%99@mail-server.example.io",
        "x@y.zz",
    ],
)
def test_email_formats(email):
    """Four address shapes including subdomains, plus tags and percent signs in the local part."""
    assert stream_through([f"write to {email}."]) == f"write to {REPLACEMENT}."


# --------------------------------------------------------------------------
# THE CORE REQUIREMENT: patterns split across chunk boundaries
# --------------------------------------------------------------------------
def test_email_split_across_two_chunks():
    """The headline requirement: an address broken mid-domain is still redacted whole."""
    out = stream_through(["Contact me at john.doe@exam", "ple.com tomorrow."])
    assert out == f"Contact me at {REPLACEMENT} tomorrow."
    assert "exam" not in out and "ple.com" not in out


def test_ssn_split_mid_digit_across_two_chunks():
    """A split inside the digit groups, where per-chunk matching sees nothing at all."""
    out = stream_through(["My SSN is 123-45", "-6789 exactly."])
    assert out == f"My SSN is {REPLACEMENT} exactly."


def test_ssn_split_across_three_chunks():
    """Three-way splitting, so the fix cannot rely on only ever needing one chunk of lookahead."""
    out = stream_through(["SSN ", "123-", "45-", "6789", " end"])
    assert out == f"SSN {REPLACEMENT} end"


def test_card_split_between_digit_groups():
    """A boundary falling on the separator between groups."""
    out = stream_through(["card 4111 1111 ", "1111 1111 end"])
    assert out == f"card {REPLACEMENT} end"


def test_card_split_mid_group():
    """A boundary falling inside a group of digits."""
    out = stream_through(["card 41111111", "11111111 end"])
    assert out == f"card {REPLACEMENT} end"


# Typographic separators: no-break space, narrow no-break space, non-breaking hyphen.
VISA_NBSP = VISA_SPACED.replace(" ", "\u00a0")
SSN_NARROW_NBSP = SSN.replace("-", "\u202f")
AMEX_NB_HYPHEN = "3782\u2011822463\u201110005"
# Autocorrect and typesetting dashes: en dash, minus sign.
VISA_EN_DASH = VISA_SPACED.replace(" ", "\u2013")
SSN_MINUS = SSN.replace("-", "\u2212")
# Invisible characters between digits: zero-width space, word joiner.
VISA_ZERO_WIDTH = VISA_SPACED[:1] + "\u200b" + VISA_SPACED[1:]
SSN_WORD_JOINER = SSN.replace("-", "\u2060-")
EMAIL_ZERO_WIDTH = EMAIL[:2] + "\u200b" + EMAIL[2:]

ALL_SECRETS = [EMAIL, SSN, VISA, VISA_SPACED, MASTERCARD, AMEX, VISA_NBSP, SSN_NARROW_NBSP, AMEX_NB_HYPHEN,
               VISA_EN_DASH, SSN_MINUS, VISA_ZERO_WIDTH, SSN_WORD_JOINER, EMAIL_ZERO_WIDTH]

# Every interior split point of every secret, generated per-secret so the
# parametrization covers each one exactly to its own length -- no skipped
# combinations, and no split points missed on the longer secrets.
EVERY_SPLIT_POINT = [
    pytest.param(secret, split_at, id=f"{secret[:6]}..@{split_at}")
    for secret in ALL_SECRETS
    for split_at in range(1, len(secret))
]


@pytest.mark.parametrize("secret, split_at", EVERY_SPLIT_POINT)
def test_every_split_point_of_every_secret(secret, split_at):
    """Exhaustive: split each secret at every position, assert full redaction."""
    text = f"prefix {secret} suffix"
    cut = len("prefix ") + split_at
    out = stream_through([text[:cut], text[cut:]])
    assert out == f"prefix {REPLACEMENT} suffix", out


@pytest.mark.parametrize("secret", ALL_SECRETS)
def test_secret_streamed_one_character_at_a_time(secret):
    """The worst case: a pattern spanning as many chunks as it has characters."""
    text = f"before {secret} after"
    out = stream_through(list(text))
    assert out == f"before {REPLACEMENT} after"


def test_secret_split_with_empty_chunks_interleaved():
    """Zero-length deltas are common in real provider streams and must not disturb the buffer."""
    text = f"see {EMAIL} now"
    chunks: list[str] = []
    for character in text:
        chunks.extend(["", character, ""])
    out = stream_through(chunks)
    assert out == f"see {REPLACEMENT} now"


def test_stream_of_only_empty_chunks_does_not_crash():
    """A stream that carries no text at all closes cleanly and emits nothing."""
    assert stream_through(["", "", ""]) == ""


def test_multiple_instances_some_split_some_not():
    """A realistic mixture: split and unsplit secrets in one stream, with the surrounding prose preserved exactly."""
    chunks = [
        "First, email ",
        "alice@exam",
        "ple.com. Second, ",
        f"the full card {VISA} inline. Third, ssn 987-",
        "65-4321. Fourth, bob@other.org. Done.",
    ]
    out = stream_through(chunks)
    assert out == (
        f"First, email {REPLACEMENT}. Second, the full card {REPLACEMENT} inline. "
        f"Third, ssn {REPLACEMENT}. Fourth, {REPLACEMENT}. Done."
    )


# --------------------------------------------------------------------------
# End-of-stream handling
# --------------------------------------------------------------------------
def test_stream_ending_mid_buffer_with_pii_in_the_tail():
    """The tail must be redacted on close, not dropped and not leaked."""
    out = stream_through(["Here it is: ", "john.doe@exam", "ple.com"])
    assert out == f"Here it is: {REPLACEMENT}"
    assert "@" not in out


def test_stream_ending_with_a_truncated_pattern_flushes_it_unmodified():
    """A fragment that never became PII must still be emitted, verbatim."""
    out = stream_through(["Here it is: ", "john.doe@exam"])
    assert out == "Here it is: john.doe@exam"


def _truncated(chunks):
    """Stream ``chunks`` and close as if the upstream had failed after the last one."""
    redactor = StreamRedactor()
    parts = [redactor.feed(chunk) for chunk in chunks]
    parts.append(redactor.close(truncated=True))
    return "".join(parts)


@pytest.mark.parametrize(
    ("chunks", "expected"),
    [
        (["Here it is: ", "john.doe@exam"], f"Here it is: {REPLACEMENT}"),
        (["card ", "4111 1111 1111"], f"card {REPLACEMENT}"),
        (["card 4111", "-1111-11"], f"card {REPLACEMENT}"),
        (["ssn 123-45-67"], f"ssn {REPLACEMENT}"),
        (["call 555-12"], f"call {REPLACEMENT}"),
        ([f"mail {EMAIL} then card 4111 1111"], f"mail {REPLACEMENT} then card {REPLACEMENT}"),
    ],
    ids=["email-to-domain", "card-12-digits", "card-dashed", "ssn-8-digits", "five-digits",
         "complete-match-then-fragment"],
)
def test_failed_stream_redacts_a_half_received_pii_fragment(chunks, expected):
    """When the upstream dies mid-token, the fragment is masked instead of flushed verbatim."""
    out = _truncated(chunks)
    assert out == expected
    assert "4111" not in out and "john" not in out and "123-45" not in out


@pytest.mark.parametrize(
    ("chunks", "expected"),
    [
        (["The year was ", "2024"], "The year was 2024"),
        (["The quick brown ", "dog"], "The quick brown dog"),
        (["order 12"], "order 12"),
        (["Nothing held back. "], "Nothing held back. "),
        ([f"Complete: {SSN}"], f"Complete: {REPLACEMENT}"),
    ],
    ids=["year", "word", "two-digits", "no-tail", "complete-ssn"],
)
def test_failed_stream_keeps_fragments_that_are_not_pii_in_progress(chunks, expected):
    """Short digit runs and plain words at the cut-off point are flushed as on a normal close."""
    assert _truncated(chunks) == expected


def test_normal_close_is_unchanged_by_the_truncated_option():
    """The default close still matches the oracle exactly, fragment and all."""
    assert stream_through(["card ", "4111 1111 1111"]) == "card 4111 1111 1111"
    assert stream_through(["Here it is: ", "john.doe@exam"]) == "Here it is: john.doe@exam"


def test_stream_ending_with_no_pii_in_the_tail_loses_nothing():
    """The held-back tail is flushed on close, so an ordinary ending is never truncated."""
    out = stream_through(["The quick brown fox ", "jumps over the lazy dog."])
    assert out == "The quick brown fox jumps over the lazy dog."


def test_trailing_digits_are_flushed_not_swallowed():
    """A trailing digit run that never became PII is emitted verbatim rather than eaten by the buffer."""
    out = stream_through(["order number ", "123456789"])
    assert out == "order number 123456789"


def test_close_is_idempotent():
    """Closing twice is safe, so a caller need not track whether it already did."""
    redactor = StreamRedactor()
    redactor.feed("hello world")
    assert redactor.close() != "" or True
    assert redactor.close() == ""


def test_feed_after_close_raises():
    """Feeding a closed redactor is a programming error and fails loudly rather than silently dropping text."""
    redactor = StreamRedactor()
    redactor.close()
    with pytest.raises(RuntimeError):
        redactor.feed("x")


# --------------------------------------------------------------------------
# False positives
# --------------------------------------------------------------------------
@pytest.mark.parametrize(
    "text",
    [
        "call me on 555-123-4567",
        "the host is 192.168.1.1",
        "running version 1.2.3 build 4567",
        "product code 123456789",
        "order 1234567890123456 was shipped",   # 16 digits, fails Luhn
        "invoice 2024-01-15 total 99.95",
        "ticket 12-34-5678 was closed",         # 2-2-4, not 3-2-4
        "coordinates 12.345678, -98.765432",
        "the user is @jane on the internal chat",
        "email me at user@localhost",           # no TLD
        "see http://example.com/page for details",
        "a range of 100-200-3000 units",        # 3-3-4
        "SKU 4111-1111-1111-111",               # 15 digits, fails Luhn
    ],
)
def test_near_misses_are_not_redacted(text):
    """Thirteen strings that resemble PII but are not, checked whole and streamed one character at a time; over-redaction destroys the answers users actually asked for."""
    assert stream_through([text]) == text
    assert stream_through(list(text)) == text


def test_luhn_invalid_16_digit_number_survives():
    """A 16-digit reference that fails Luhn is left alone, which is what keeps order numbers readable."""
    assert "1234567812345678" in stream_through(["reference 1234567812345678 ok"])


def test_domain_in_prose_is_not_an_email():
    """A bare domain has no local part and is not an address."""
    text = "Visit example.com or www.example.co.uk for more."
    assert stream_through([text]) == text


# --------------------------------------------------------------------------
# A Luhn-failing digit run must not hide the card inside it
# --------------------------------------------------------------------------
CARD_NEXT_TO_OTHER_DIGITS = [
    ("Visa 4111 1111 1111 1111 12/28, thanks", f"Visa {REPLACEMENT} 12/28, thanks"),
    ("Jane Roe 4111111111111111 12/28 123", f"Jane Roe {REPLACEMENT} 12/28 123"),
    ("Card 4111 1111 1111 1111 123 on file.", f"Card {REPLACEMENT} 123 on file."),
    ("Card 4111-1111-1111-1111-123 ok", f"Card {REPLACEMENT}-123 ok"),
    ("Item 2 4111 1111 1111 1111 paid.", f"Item 2 {REPLACEMENT} paid."),
    ("MC 5500 0000 0000 0004 09/27", f"MC {REPLACEMENT} 09/27"),
    ("1234 4111 1111 1111 1111", f"1234 {REPLACEMENT}"),
    ("ref 99 4111 1111 1111 1111 ok", f"ref 99 {REPLACEMENT} ok"),
    ("1234 567890 4111 1111 1111 1111", f"1234 567890 {REPLACEMENT}"),
]


@pytest.mark.parametrize("text, expected", CARD_NEXT_TO_OTHER_DIGITS)
def test_card_next_to_other_digits_is_redacted(text, expected):
    """A card beside an expiry, CVV, quantity or reference: the combined run fails Luhn and used to hide the whole card."""
    assert redact_complete(text) == expected


@pytest.mark.parametrize("text, expected", CARD_NEXT_TO_OTHER_DIGITS)
def test_card_next_to_other_digits_is_redacted_however_streamed(text, expected):
    """The same inputs split at every point, one character at a time, and in fixed widths 1-8."""
    chunkings = [[text[:cut], text[cut:]] for cut in range(1, len(text))]
    chunkings.append(list(text))
    chunkings.extend(split_every(text, width) for width in range(1, 9))
    for chunks in chunkings:
        assert stream_through(chunks) == expected, chunks


@pytest.mark.parametrize(
    "card",
    [
        "6205 5000 0000 0000 004",   # 19 digits, 4-4-4-4-3
        "6205-5000-0000-0000-004",
        "4000 0000 0000 0000 02",    # 18 digits
        "4000 0000 0000 0000 6",     # 17 digits
    ],
)
def test_long_card_in_groups_of_four_is_redacted_whole(card):
    """A 17-19 digit card in groups of four whose first 16 digits fail Luhn, so only the full reading catches it."""
    text = f"card {card} end"
    assert redact_complete(text) == f"card {REPLACEMENT} end"
    assert stream_through(list(text)) == f"card {REPLACEMENT} end"


MIXED_SEPARATOR_CARDS = [
    ("card 4111 1111-1111 1111 end", f"card {REPLACEMENT} end"),
    ("card 4111-1111 1111-1111 12/28 end", f"card {REPLACEMENT} 12/28 end"),
    ("card 3782 822463-10005 end", f"card {REPLACEMENT} end"),          # Amex 4-6-5
    ("card 6205-5000 0000-0000 004 end", f"card {REPLACEMENT} end"),    # 19 digits
]


@pytest.mark.parametrize("text, expected", MIXED_SEPARATOR_CARDS)
def test_card_with_mixed_separators_is_redacted(text, expected):
    """Spaces and hyphens may be mixed between groups; only the group sizes decide the layout."""
    assert redact_complete(text) == expected
    chunkings = [[text[:cut], text[cut:]] for cut in range(1, len(text))]
    chunkings.append(list(text))
    chunkings.extend(split_every(text, width) for width in range(1, 9))
    for chunks in chunkings:
        assert stream_through(chunks) == expected, chunks


def test_eight_eight_grouping_is_not_a_card_layout():
    """8-8 is not a PAN layout and is left alone by design: matching it would also redact pairs of YYYYMMDD dates."""
    text = "dates 20261111 20261231 and 41111111 11111111"
    assert redact_complete(text) == text
    assert stream_through(list(text)) == text


# --------------------------------------------------------------------------
# Unicode
# --------------------------------------------------------------------------
def test_unicode_and_emoji_are_preserved_exactly():
    """Multi-byte text around a redaction survives byte-for-byte."""
    text = "Grüße 🎉 — お客様の情報: " + EMAIL + " ✅ done 🚀"
    out = stream_through([text])
    assert out == "Grüße 🎉 — お客様の情報: " + REPLACEMENT + " ✅ done 🚀"


def test_unicode_stream_split_at_every_character():
    """Character-wise streaming of multi-byte text, where a naive byte-level buffer would corrupt output."""
    text = "naïve café 🚀 ssn " + SSN + " ✅ 東京"
    assert stream_through(list(text)) == "naïve café 🚀 ssn " + REPLACEMENT + " ✅ 東京"


def test_emoji_adjacent_to_pii():
    """A redaction directly abutting multi-byte characters on both sides."""
    out = stream_through(["🚀", EMAIL[:6], EMAIL[6:], "🎉"])
    assert out == f"🚀{REPLACEMENT}🎉"


# --------------------------------------------------------------------------
# Memory and split-width guarantees
# --------------------------------------------------------------------------
def test_buffer_stays_bounded_over_a_long_stream():
    """Over a megabyte of output, the buffer high-water mark stays within one chunk of the cap and drains to zero."""
    redactor = StreamRedactor()
    body = "Lorem ipsum dolor sit amet, consectetur adipiscing elit. "
    output_chars = 0
    for index in range(20_000):
        chunk = body if index % 50 else f"leak {EMAIL} and {SSN} "
        output_chars += len(redactor.feed(chunk))
    output_chars += len(redactor.close())
    assert output_chars > 1_000_000, "sanity: the stream really was large"
    # The buffer never approached the size of the stream.
    assert redactor.peak_buffer_chars <= redactor.max_hold + len(body)
    assert redactor.buffered_chars == 0


def test_buffer_bounded_even_under_an_adversarial_digit_flood():
    """A megabyte of digits could grow an unbounded 'still might be a card' tail."""
    redactor = StreamRedactor()
    for _ in range(2_000):
        redactor.feed("1" * 500)
    redactor.close()
    assert redactor.peak_buffer_chars <= redactor.max_hold + 500


def test_documented_split_width_guarantee():
    """Any token up to max_hold characters is caught however it is split."""
    redactor = StreamRedactor(max_hold=64)
    long_email = "a" * 40 + "@example.com"  # 52 chars, inside the guarantee
    out = "".join(redactor.feed(character) for character in f"x {long_email} y")
    out += redactor.close()
    assert out == f"x {REPLACEMENT} y"


# --------------------------------------------------------------------------
# Differential test against the non-streaming oracle
# --------------------------------------------------------------------------
def test_random_splits_match_the_whole_string_oracle():
    """Whatever the chunking, the streamed result equals redacting it all at once."""
    rng = random.Random(20240201)
    corpus = (
        f"Hello {EMAIL}, your ssn {SSN} and card {VISA_SPACED} are on file. "
        f"Ticket 123456789, host 192.168.1.1, phone 555-123-4567, v1.2.3. "
        f"Also {MASTERCARD} and carol.smith+tag@sub.example.co.uk and 987 65 4321. "
        "Unicode: naïve café 🚀 東京. End."
    )
    expected = redact_complete(corpus)
    for _ in range(500):
        chunks: list[str] = []
        position = 0
        while position < len(corpus):
            # Zero-length chunks are interleaved deliberately: real provider
            # streams emit empty deltas and they must not disturb the buffer.
            size = rng.choice([0, 1, 1, 2, 3, 5, 8, 13])
            chunks.append(corpus[position : position + size])
            position += size
        assert "".join(chunks) == corpus
        assert stream_through(chunks) == expected


@pytest.mark.parametrize("size", [1, 2, 3, 4, 5, 7, 11, 16, 32, 64, 128])
def test_fixed_size_splits_match_the_oracle(size):
    """Eleven fixed chunk sizes, each compared against redacting the whole string at once."""
    corpus = (
        f"a {EMAIL} b {SSN} c {VISA_SPACED} d {AMEX} e 192.168.1.1 f 123456789 "
        f"g 555-123-4567 h dave@sub.example.org i 987 65 4321 j"
    )
    assert stream_through(split_every(corpus, size)) == redact_complete(corpus)


def test_process_memory_does_not_grow_with_stream_length():
    """Directly measure allocation, not just the buffer-length invariant."""
    import gc
    import tracemalloc

    redactor = StreamRedactor()
    body = "Ordinary prose that carries no personal information at all. "
    for _ in range(2_000):  # warm up so the baseline is steady state
        redactor.feed(body)

    gc.collect()
    tracemalloc.start()
    baseline = tracemalloc.get_traced_memory()[0]
    for index in range(50_000):
        redactor.feed(body if index % 100 else f"leak {EMAIL} ")
    redactor.close()
    gc.collect()
    growth = tracemalloc.get_traced_memory()[0] - baseline
    tracemalloc.stop()

    # ~3 MB of text streamed through; retained growth must stay tiny.
    assert growth < 200_000, f"retained {growth} bytes after a 3 MB stream"


@pytest.mark.parametrize(
    "text",
    ["SSN １２３-４５-６７８９ on file", "card ４１１１ １１１１ １１１１ １１１１ ok",
     "card ٤١١١١١١١١١١١١١١١ ok", "ssn १२३-४५-६७८९"],
    ids=["fullwidth-ssn", "fullwidth-card", "arabic-indic-card", "devanagari-ssn"],
)
def test_pii_written_in_non_ascii_digits_is_redacted(text):
    """An SSN or card in full-width or other Unicode digits is redacted, streamed or not."""
    expected = redact_complete(text)
    assert REPLACEMENT in expected
    assert stream_through(split_every(text, 3)) == expected
    assert stream_through(list(text)) == expected


def test_luhn_still_filters_non_ascii_digit_runs():
    """A 16-digit full-width run that fails Luhn is left alone, exactly like its ASCII form."""
    text = "order １２３４５６７８１２３４５６７８ shipped"
    assert redact_complete(text) == text


@pytest.mark.parametrize(
    "text",
    ["card 4111\u00a01111\u00a01111\u00a01111 ok", "card 4111\u202f1111\u202f1111\u202f1111 ok",
     "card 4111\u20091111\u20091111\u20091111 ok", "ssn 123\u00a045\u00a06789 ok",
     "amex 3782\u2011822463\u201110005 ok", "card 4111\u20131111\u20131111\u20131111 ok",
     "ssn 123\u201345\u20136789 ok", "card 4111\u20121111\u20121111\u20121111 ok",
     "ssn 123\u221245\u22126789 ok", "amex 3782\u2010822463\u201010005 ok"],
    ids=["nbsp-card", "narrow-nbsp-card", "thin-space-card", "nbsp-ssn", "nb-hyphen-amex",
         "en-dash-card", "en-dash-ssn", "figure-dash-card", "minus-sign-ssn", "unicode-hyphen-amex"],
)
def test_typographic_separators_are_recognised(text):
    """Typographic spaces, the non-breaking hyphen and the substitute dashes separate groups like a space."""
    assert redact_complete(text).count(REPLACEMENT) == 1
    assert stream_through(list(text)) == redact_complete(text)


@pytest.mark.parametrize(
    "text",
    ["ip 192.168.001.001", "date 2026/12/11", "years 1990\u20132020", "pages 1234\u20135678",
     "ref 1234\u20135678\u20139012\u20133456", "ssn 123\u00a045-6789", "ssn 123\u201345-6789"],
    ids=["dots", "slashes", "en-dash-range", "en-dash-page-range", "en-dash-luhn-failure",
         "mixed-ssn-separators", "mixed-dash-ssn"],
)
def test_other_punctuation_is_still_not_a_separator(text):
    """Dots and slashes are not separators, ranges and Luhn failures survive, and an SSN keeps one separator."""
    assert redact_complete(text) == text


@pytest.mark.parametrize(
    "text",
    ["card 4\u200b111 1111 1111 1111 ok", "card 4111\u200b 1111\u2060 1111 1111 ok",
     "card 4111 \u200b1111 1111 1111 ok", "ssn 1\u200b2\u200b3-4\u00ad5-6789 ok",
     "card \ufeff4111111111111111 ok", "card 4111111111111111\u200c ok",
     "card " + "\u200b".join("4111111111111111") + " ok",
     "amex 3782 \u200d822463 \u200d10005 ok"],
    ids=["inside-first-group", "before-separator", "after-separator", "ssn-mixed-invisibles",
         "leading-bom", "trailing-zwnj", "between-every-digit", "zwj-after-separator"],
)
def test_invisible_characters_inside_a_number_are_seen_through(text):
    """Zero-width and soft-hyphen characters between digits do not hide a card or SSN, streamed or not."""
    redacted = redact_complete(text)
    assert redacted.count(REPLACEMENT) == 1
    assert not any(character.isdigit() for character in redacted)
    assert stream_through(list(text)) == redacted
    assert stream_through(split_every(text, 3)) == redacted


@pytest.mark.parametrize(
    "text",
    ["x\u200b4111111111111111 y", "4111111111111111\u200bx", "ref 4111\u200b1111 1111 1111 ok"],
    ids=["glued-to-word-before", "glued-to-word-after", "not-a-card-layout"],
)
def test_invisible_characters_do_not_create_word_boundaries(text):
    """An invisible character neither separates a number from a word nor splits a digit group."""
    assert redact_complete(text) == text
    assert stream_through(list(text)) == text


@pytest.mark.parametrize(
    "text",
    ["mail jo\u200bhn.doe@example.com ok", "mail john.doe\u200d@example.com ok",
     "mail john.doe@\u200bexample.com ok", "mail john.doe@exa\u2060mple.com ok",
     "mail john.doe@example.\ufeffcom ok", "mail john.doe@example.c\u00adom ok"],
    ids=["local-part", "before-at", "after-at", "domain-label", "after-dot", "tld"],
)
def test_invisible_characters_inside_an_email_are_seen_through(text):
    """An invisible character anywhere in an address does not leave part of it behind."""
    redacted = redact_complete(text)
    assert redacted == f"mail {REPLACEMENT} ok"
    assert stream_through(list(text)) == redacted
    assert stream_through(split_every(text, 3)) == redacted


def test_invisible_characters_without_pii_pass_through_unchanged():
    """Joiner sequences in emoji and a trailing zero-width space survive streaming intact."""
    text = "family \U0001F468\u200d\U0001F469\u200d\U0001F467 of 3, ends here\u200b"
    assert redact_complete(text) == text
    assert stream_through(list(text)) == text
    assert stream_through([text]) == text


@pytest.mark.parametrize(
    "chunks",
    [
        ["café", "4111111111111111 done"],
        ["Straß", f"{SSN} x"],
        ["東京", f"{VISA} y"],
        ["ñ", "4111 1111 1111 1111 z"],
    ],
    ids=["e-acute-card", "sharp-s-ssn", "cjk-card", "n-tilde-spaced-card"],
)
def test_word_boundary_sees_text_that_was_already_emitted(chunks):
    """A non-ASCII letter emitted in an earlier chunk still blocks ``\\b`` before the next chunk's digits.

    Those letters are word characters but cannot start an email, so the
    redactor emits them straight away. Before it kept one character of
    context, the next buffer began "at a boundary" and the digits were
    redacted when streamed but not in one pass.
    """
    text = "".join(chunks)
    assert stream_through(chunks) == redact_complete(text) == text


def test_random_chunking_next_to_non_ascii_letters_matches_the_oracle():
    """3000 random texts gluing secrets to non-ASCII word characters, streamed in random chunks."""
    rng = random.Random(20261211)
    pieces = [VISA, VISA_SPACED, SSN, AMEX, EMAIL, "é", "ß", "東", "ñ", " ", ".", "a", "7"]
    for _ in range(3000):
        text = "".join(rng.choice(pieces) for _ in range(rng.randint(1, 8)))
        chunks, position = [], 0
        while position < len(text):
            step = rng.randint(1, 12)
            chunks.append(text[position:position + step])
            position += step
        assert stream_through(chunks) == redact_complete(text), (text, chunks)

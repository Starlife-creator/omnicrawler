"""Lock the published 64-bit SimHash semantics, independent of the counter implementation."""

import hashlib
import tracemalloc

import pytest

from omnicrawler.quality.data_intelligence import simhash


def _fingerprint(word: str) -> int:
    return int.from_bytes(hashlib.blake2b(word.encode("utf-8"), digest_size=8).digest(), "big")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("", 0),
        (" \t…！🤓", 0),
        ("公告", 0xDA24879624A86447),
        ("Straße", 0x2AB66D0C338240E4),
        ("STRASSE", 0x2AB66D0C338240E4),
        ("ＡＢＣ 123", 0xDFFF56DF3BF5B579),
        ("A B C", 0x047AC2614D074E3F),
        ("e\u0301", 0xCB1ABF8BEFF3192F),
        ("é", 0xCB1ABF8BEFF3192F),
    ],
)
def test_legacy_fingerprints(text: str, expected: int) -> None:
    assert simhash(text) == expected


@pytest.mark.parametrize("value", [None, False, 0, [], b""])
def test_non_text_is_not_silently_empty(value: object) -> None:
    with pytest.raises(TypeError):
        simhash(value)  # type: ignore[arg-type]


def test_even_vote_ties_are_one_in_every_hash_position() -> None:
    ties = 0
    for index in range(64):
        left, right = f"left{index}", f"right{index}"
        a, b = _fingerprint(left), _fingerprint(right)
        ties |= a ^ b
        assert simhash(f"{left} {right}") == a | b
        assert simhash(f"{left} {right} {left}") == a
        assert simhash(f"{left} {right} {right}") == b
    assert ties == (1 << 64) - 1


def test_frequency_and_carry_boundaries_match_independent_majorities() -> None:
    for power in range(10):
        for n in (2**power - 1, 2**power, 2**power + 1):
            words = [f"word{(i * i + 7 * i) % 37}" for i in range(n)]
            votes = [_fingerprint(word) for word in words]
            expected = sum(
                1 << bit
                for bit in range(64)
                if votes and sum((value >> bit) & 1 for value in votes) * 2 >= n
            )
            assert simhash(" ".join(words)) == expected


def test_late_votes_and_extreme_frequencies_are_not_truncated() -> None:
    left, right = _fingerprint("a"), _fingerprint("b")
    tied = "a b " * 8192
    assert simhash(tied) == left | right
    assert simhash(tied + "b") == right
    assert simhash("a " * 16384 + "b") == left


def test_distinct_tokens_do_not_require_a_resident_word_list() -> None:
    text = " ".join(f"crop{i}" for i in range(16384))
    tracing = tracemalloc.is_tracing()
    if not tracing:
        tracemalloc.start()
    try:
        baseline, prior_peak = tracemalloc.get_traced_memory()
        simhash(text)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        if not tracing:
            tracemalloc.stop()
    # Allow full case-folded text and slack for instrumentation. Don't reset an outer profiler.
    assert peak <= max(prior_peak, baseline + 4 * len(text) + 96 * 1024)

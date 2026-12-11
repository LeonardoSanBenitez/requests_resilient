"""Reading the IETF ``RateLimit`` response field (design 0003)."""

from __future__ import annotations

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from requests_resilient.core import RateLimitHint, parse_structured_list, ratelimit_hint

NONE = RateLimitHint(spent=False, wait=None)


class TestStructuredList:
    def test_items_and_parameters(self) -> None:
        assert parse_structured_list('"default";a=50;w=30, burst;q=100') == [
            ("default", {"a": 50, "w": 30}),
            ("burst", {"q": 100}),
        ]

    @pytest.mark.parametrize(
        ("text", "value"),
        [
            ("x;v=-7", -7),
            ("x;v=1.5", 1.5),
            ('x;v="a \\"q\\" \\\\"', 'a "q" \\'),
            ("x;v=tok/en:1", "tok/en:1"),
            ("x;v=:R0VUH2FsaWNl:", b"GET\x1falice"),
            ("x;v=?0", False),
            ("x;v", True),
            ("x;v=?1", True),
            ("x;v=@1700000000", 1700000000),
        ],
    )
    def test_every_bare_item_type_as_a_parameter(self, text: str, value: object) -> None:
        assert parse_structured_list(text) == [("x", {"v": value})]

    def test_empty_and_whitespace(self) -> None:
        assert parse_structured_list("") == []
        assert parse_structured_list("   a ,  b  ") == [("a", {}), ("b", {})]

    def test_inner_lists_parse(self) -> None:
        assert parse_structured_list('(a "b");p=1, c') == [(["a", "b"], {"p": 1}), ("c", {})]

    @pytest.mark.parametrize(
        "text",
        [
            "a,",
            "a,,b",
            'a;v="unterminated',
            "limit=100, remaining=50, reset=5",
            "a;V=1",
            "a;v=1.",
            "a;v=12345678901234567",
            "a;v=:not base64!:",
            "a;v=:R0VU!:",  # lax base64 would drop the ! and decode it
            'a;v="a\\qb"',  # \q is not an allowed escape
            "a;v=?2",
            "a b",
            '"\x01"',
            "(a",
            "caf\u00e9",
        ],
    )
    def test_malformed_raises_value_error(self, text: str) -> None:
        with pytest.raises(ValueError):
            parse_structured_list(text)


class TestHint:
    @pytest.mark.parametrize(
        ("value", "hint"),
        [
            ('"default";a=0;w=30', RateLimitHint(spent=True, wait=30.0)),  # draft 12
            ('"default";r=0;t=30', RateLimitHint(spent=True, wait=30.0)),  # drafts 08 to 11
            ("default;a=50;w=30", NONE),
            ('"api";a=99;w=60;pk=:R0VUH2FsaWNl:', NONE),
            ('"problemPolicy";a=0;w=10', RateLimitHint(spent=True, wait=10.0)),
        ],
    )
    def test_draft_examples(self, value: str, hint: RateLimitHint) -> None:
        assert ratelimit_hint(value) == hint

    def test_the_longest_spent_window_wins(self) -> None:
        assert ratelimit_hint('"hour";a=0;w=600, "day";a=0;w=36000, "minute";a=5;w=99999') == RateLimitHint(True, 36000.0)

    def test_a_spent_item_without_a_window_is_spent_with_no_wait(self) -> None:
        assert ratelimit_hint('"default";a=0') == RateLimitHint(spent=True, wait=None)

    def test_a_prefers_r_when_both_are_present(self) -> None:
        assert ratelimit_hint('"d";a=0;r=5;w=7') == RateLimitHint(True, 7.0)
        assert ratelimit_hint('"d";a=5;r=0;w=7') == NONE

    def test_w_is_preferred_over_t(self) -> None:
        assert ratelimit_hint('"d";a=0;w=7;t=99') == RateLimitHint(True, 7.0)

    @pytest.mark.parametrize(
        "value",
        [
            None,
            123,
            "",
            "limit=10, remaining=0, reset=10",  # draft 07: not a structured list
            '"d";a=-1;w=5',
            '"d";a=0;w=-5',
            '"d";a=0.0;w=5',
            '"d";a="0";w=5',
            '"d";a=?0;w=5',  # a boolean, though Python treats False as 0
            '"d";a=0;w=5,',
            '"d";w=5',  # no quota at all
        ],
    )
    def test_malformed_or_absent_gives_no_hint_and_never_raises(self, value: object) -> None:
        assert ratelimit_hint(value) == NONE

    def test_inner_list_members_are_ignored(self) -> None:
        assert ratelimit_hint('(a b), "d";a=0;w=3') == RateLimitHint(True, 3.0)


@given(st.text(max_size=80))
@settings(derandomize=True, max_examples=500, deadline=None, database=None)
def test_any_text_gives_a_hint_without_raising(text: str) -> None:
    hint = ratelimit_hint(text)
    assert hint.wait is None or (hint.spent and hint.wait >= 0)


@given(st.text(alphabet='a=;,"0123456789 wrt:?()*.-@\\', max_size=60))
@settings(derandomize=True, max_examples=1500, deadline=None, database=None)
def test_structured_text_either_parses_or_raises_value_error(text: str) -> None:
    try:
        parse_structured_list(text)
    except ValueError:
        pass

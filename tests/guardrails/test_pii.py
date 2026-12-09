"""PII masking: Ukrainian formats, checksums, and what must NOT be masked."""

from __future__ import annotations

import pytest

from guardrails.pii import ipn_valid, luhn_valid, mask

VALID_IPN = "3245678907"      # 9 digits + the official check digit
INVALID_IPN = "3245678908"    # one digit off


@pytest.mark.parametrize("text", [
    "+380 50 123 45 67", "+380501234567", "+38(050)123-45-67", "0501234567", "050-123-45-67",
    "050 123 45 67", "380501234567", "+38 050 123 45 67", "+380 (50) 123-45-67",
])
def test_ua_phone_formats_are_masked(text):
    out = mask(f"call me on {text} please")
    assert out.text == "call me on <PHONE_1> please", text
    assert out.found == {"PHONE": 1}


def test_same_number_in_two_formats_gets_one_placeholder():
    out = mask("+380 50 123 45 67 and again 0501234567")
    assert out.text == "<PHONE_1> and again <PHONE_1>"


def test_two_different_numbers_get_two_placeholders():
    assert mask("0501234567 or 0671234567").text == "<PHONE_1> or <PHONE_2>"


def test_ipn_checksum():
    assert ipn_valid(VALID_IPN) and not ipn_valid(INVALID_IPN)
    assert not ipn_valid("12345") and not ipn_valid("abcdefghij")


def test_valid_ipn_is_masked_even_without_a_keyword():
    assert mask(f"id {VALID_IPN} here").text == "id <IPN_1> here"


def test_random_ten_digit_number_is_left_alone():
    """A reservation or order number is not a tax id. The checksum is what keeps false positives rare."""
    assert mask(f"order {INVALID_IPN} shipped").text == f"order {INVALID_IPN} shipped"


@pytest.mark.parametrize("text", [f"ІПН {INVALID_IPN}", f"РНОКПП: {INVALID_IPN}", f"tax id {INVALID_IPN}"])
def test_ten_digits_after_the_keyword_are_masked_even_with_a_typo(text):
    """The keyword says what the number IS, so a mistyped checksum still counts."""
    assert "<IPN_1>" in mask(text).text and INVALID_IPN not in mask(text).text


def test_card_needs_luhn():
    assert luhn_valid("4111111111111111")
    assert mask("card 4111 1111 1111 1111 ok").text == "card <CARD_1> ok"
    assert mask("number 4111 1111 1111 1112").text == "number 4111 1111 1111 1112"


def test_card_is_not_reported_as_a_phone_or_ipn():
    assert mask("4111111111111111").found == {"CARD": 1}


def test_iban_email_passport_and_secrets():
    assert mask("UA213223130000026007233566001").found == {"IBAN": 1}
    assert mask("write to anna.k+test@example.com").text == "write to <EMAIL_1>"
    assert mask("паспорт ЕК 123456").found == {"PASSPORT": 1}
    assert mask("key sk-abcdefghijklmnop1234").found == {"SECRET": 1}
    assert mask("Authorization: Bearer abcdefghijklmnopqrstuv").found.get("SECRET") == 1


def test_clean_text_is_unchanged():
    text = "The Open API allows 120 requests per minute, see 2026-12-09 and version 3.51.0."
    out = mask(text)
    assert out.text == text and not out.has_pii


def test_empty_and_none_like_input():
    assert mask("").text == "" and mask("").found == {}

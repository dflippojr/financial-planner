"""The key that says which merchant a description names, for detection and for linking copies of a bill."""

import re

from .models import RecurringSeries
from .shared_words import SHARED_WORDS

# A shorter word may be initials; a shorter mixed token is more likely a name (3M, H2O, A24).
MIN_MERCHANT_WORD = 3
MIN_REFERENCE_CODE = 4


def _cut_to_key(words):
    # Cut here, not at save time, so grouping and the stored key always agree.
    return " ".join(words)[: RecurringSeries._meta.get_field("merchant_key").max_length].rstrip()


def letters_key(text):
    """Every run of letters in a text, codes included, for finding one text inside another.

    What merchant_key drops depends on the words before it, so a name's
    merchant key need not appear in the key of a description that holds it.
    """
    return _cut_to_key(re.findall(r"[a-z]+", text.casefold()))


def merchant_key(description):
    """The letters of a description that name its merchant, without a changing reference code (#925).

    A word that mixes letters and digits is dropped as a code when it has
    MIN_REFERENCE_CODE characters or more and a word naming the merchant
    stands before it: one of MIN_MERCHANT_WORD letters or more that is not in
    SHARED_WORDS. The letters of a mixed word that was kept count too, each
    run by itself, so "7ELEVEN" names a merchant. Any other mixed word keeps
    its letters: it may be the merchant's own name. So a description loses no
    word unless a merchant's word stays in its key.
    """
    words = []
    merchant_named = False
    for token in re.findall(r"[a-z0-9]+", description.casefold()):
        letters = re.findall(r"[a-z]+", token)
        mixed = bool(letters) and letters != [token]
        if mixed and merchant_named and len(token) >= MIN_REFERENCE_CODE:
            continue
        words += letters
        merchant_named = merchant_named or any(
            len(word) >= MIN_MERCHANT_WORD and word not in SHARED_WORDS for word in letters
        )
    return _cut_to_key(words)

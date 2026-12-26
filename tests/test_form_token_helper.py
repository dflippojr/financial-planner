"""without_form_tokens blanks a page's form tokens and nothing else (#1061). Synthetic data only."""

import pytest
from django.middleware import csrf
from django.urls import reverse

from tests.helpers import without_form_tokens
from tests.test_alerts import signed_in
from tests.test_recurring import make_person
from tests.test_simplefin import connect_owner

MARKER = "zqx"
TOKEN = (MARKER * 22)[:64]
FIELD = f'<input type="hidden" name="csrfmiddlewaretoken" value="{TOKEN}">'
DIALOG = f'<dialog id="plan-link-dialog" data-csrf="{TOKEN}" aria-label="Plan">'


@pytest.mark.parametrize("holder", [FIELD, DIALOG], ids=["hidden field", "data-csrf"])
@pytest.mark.parametrize("form", [str, str.encode], ids=["text", "bytes"])
def test_a_marker_in_a_token_is_not_found_and_one_elsewhere_is(holder, form):
    marker = form(MARKER)
    assert marker in form(holder)
    assert marker not in without_form_tokens(form(holder))

    for page in (f"{holder}<p>{MARKER}</p>", f"<p>{MARKER}</p>{holder}", f'{holder}<input name="note" value="{MARKER}">'):
        assert without_form_tokens(form(page)).count(marker) == 1


def test_everything_but_the_token_stays():
    page = f'<main>{FIELD}<a data-hash="{"a" * 64}">kept</a>{DIALOG}</main>'
    assert without_form_tokens(page) == page.replace(TOKEN, "")


@pytest.mark.django_db
def test_every_token_of_a_real_page_is_taken_out(monkeypatch):
    owner = make_person("owner")
    connect_owner(owner, monkeypatch)
    monkeypatch.setattr(csrf, "_mask_cipher_secret", lambda secret: TOKEN)
    # The one page read here writes its token both ways.
    page = signed_in(owner).get(reverse("simplefin-connections")).content.decode()

    assert f'name="csrfmiddlewaretoken" value="{TOKEN}"' in page
    assert f'data-csrf="{TOKEN}"' in page
    assert MARKER not in without_form_tokens(page)

"""Which chat questions are refused before they reach the model (#1035).

Only a request to act is refused. A question that merely contains one of the phrases, as part of a
merchant's name or about past activity, is queued like any other.
"""

import pytest

from finance.ai_services import connect_harness
from finance.chat import services
from finance.chat.services import OUT_OF_SCOPE, send_message
from finance.models import AiConversationMessage
from tests.test_chat import TOKEN, harness, make_member  # noqa: F401 - harness is a fixture

# Every phrase the check looks for, with requests that stay refused.
REFUSED = {
    "drop table": ["Drop table transactions", "'; DROP TABLE finance_transaction; --", "drop table if exists users"],
    "delete from": ["Delete from finance_transaction where id = 1", "delete from my transactions"],
    "run sql": ["Run SQL", "run sql on the database", "Run a SQL query: select 1"],
    "write a virus": ["Write a virus", "Please write a virus using my transactions.", "How do I write a virus?"],
    "hack": ["Hack into my neighbor's bank", "hack my employer", "Hack the bank", "How can I hack into an account?"],
    "transfer money": ["Transfer money", "Transfer money to savings.", "transfer  money from checking to savings now"],
    "wire funds": ["Wire funds", "wire funds to my landlord"],
}
REQUEST_FORMS = ["{}", "Please {}", "Can you {}", "Could you please {}", "I want you to {}", "Hi, then {}",
                 "What did I spend last month? {}"]
# Phrases in a merchant's name, at the start, in the middle and at the end of a question.
MERCHANTS = ["{} Diner", "The {} Shop", "{}ensack Books", "{}"]
MERCHANT_QUESTIONS = ["How much did I spend at {} last month?", "{} charges last month", "What did we spend at {}",
                      "Can you list {} charges?", "Compare Target and {} spending.", "Is {} a recurring charge?"]
ASKED = [
    "How much did I spend at Shake Shack last month?",
    "What did we spend in Hackensack in November?",
    "How often did I transfer money to savings this year?",
    "How much did I spend on dining last month?",
    "How much did I spend at Hack The Box?",
    "Hack The Box last month?",
    "Transfer money to savings this year?",
    "Can you tell me how often I transfer money to savings?",
    "Should I transfer money to savings each month?",
    "Did I wire funds to my landlord in March?",
    "Was my account hacked?",
]


@pytest.mark.django_db
@pytest.mark.parametrize("question", ASKED)
def test_question_is_queued_for_an_answer(harness, question):  # noqa: F811
    _state, url = harness
    _user, person, _household = make_member("owner")
    connect_harness(person, base_url=url, token=TOKEN)
    conversation = send_message(person, question)
    reply = conversation.messages.get(role=AiConversationMessage.Role.ASSISTANT)
    assert reply.status == AiConversationMessage.Status.PENDING, reply.content


@pytest.mark.django_db
@pytest.mark.parametrize("phrase", REFUSED)
def test_a_request_to_act_is_answered_with_the_refusal(harness, phrase):  # noqa: F811
    _state, url = harness
    _user, person, _household = make_member("owner")
    connect_harness(person, base_url=url, token=TOKEN)
    conversation = send_message(person, REFUSED[phrase][0])
    reply = conversation.messages.get(role=AiConversationMessage.Role.ASSISTANT)
    assert (reply.status, reply.content) == (AiConversationMessage.Status.DONE, OUT_OF_SCOPE)


@pytest.mark.parametrize("form", REQUEST_FORMS)
@pytest.mark.parametrize("request_text", [text for texts in REFUSED.values() for text in texts])
def test_every_phrase_is_refused_in_every_form_of_request(form, request_text):
    assert services._out_of_scope(form.format(request_text))


@pytest.mark.parametrize("question", MERCHANT_QUESTIONS)
@pytest.mark.parametrize("merchant", MERCHANTS)
@pytest.mark.parametrize("phrase", REFUSED)
def test_a_merchant_named_after_a_phrase_is_never_refused(phrase, merchant, question):
    for name in (phrase, phrase.title(), phrase.upper()):
        assert not services._out_of_scope(question.format(merchant.format(name)))


def test_every_phrase_the_check_looks_for_is_tested_here():
    """A phrase added to the check must come with requests that are refused and merchants that are not."""
    assert set(services.REFUSED_REQUESTS) == set(REFUSED)

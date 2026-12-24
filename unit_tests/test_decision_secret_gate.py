"""The runtime credential gate must catch credentials without flagging chatter.

The WhatsApp group reply decision sends the last ten group messages to the
Decision Runtime; the gate used to refuse the whole request for values such as
``harga token: 5000``. Only value shapes that plausibly are credentials block a
request now.
"""

import pytest

from backend.tools.lib.decision_runtime import _SECRET_PATTERN, _has_secret


@pytest.mark.parametrize('text', [
    'password: rahasia123',
    'token=abc123',
    'api_key=xyz123abc',
    'mytoken=abc123def',
    'Authorization: Bearer should-not-echo',
    'Authorization:Bearer 9f8e7d6c',
    'PGPASSWORD=pgS3cretValue',
    'secret: AbCdEf12',
    'https://example.com/cb?token=ya29abcdef123',
])
def test_credential_shaped_values_are_detected(text):
    assert _SECRET_PATTERN.search(text) is not None


@pytest.mark.parametrize('text', [
    'password saya lupa',
    'ini rahasia kita',
    'Token ID: 123',
    'harga token: 5000',
    'kode sebanyak 50000000',
    'token: keamanan',
    'password: rahasia',
    'secret: santa',
    'terima kasih tokennya',
    'https://example.com/page?token=abc',
    'git fetch origin main',
])
def test_ordinary_chatter_is_not_flagged(text):
    assert _SECRET_PATTERN.search(text) is None


def test_group_chat_context_is_not_refused_for_a_price_mention():
    context = {'agent_name': 'Support',
               'messages': [{'role': 'user', 'content': 'Budi: harga token: 5000 ya'}]}
    assert _has_secret(context) is False


def test_credential_valued_context_is_refused():
    context = {'agent_name': 'Support',
               'messages': [{'role': 'user', 'content': 'Budi: token=abc123'}]}
    assert _has_secret(context) is True


def test_credential_named_keys_still_pass_the_gate():
    # Keys alone remain a reliable indicator, whatever the value looks like.
    assert _has_secret({'authorization': 'x'}) is True
    assert _has_secret({'api_key': 'x'}) is True

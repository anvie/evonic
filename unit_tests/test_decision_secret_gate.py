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


@pytest.mark.parametrize(('text', 'secret'), [
    ('password: rahasia123', 'rahasia123'),
    ('api_key=xyz123abc', 'xyz123abc'),
    ('PGPASSWORD=pgS3cretValue', 'pgS3cretValue'),
    ('Authorization: Bearer abc123', 'abc123'),
    ('Authorization: Basic fakeABC123', 'fakeABC123'),
    ('https://example.com/cb?token=ya29abcdef123', 'ya29abcdef123'),
    ('password="private phrase 123"', 'phrase'),
    ('{"api_key":"fakeABC123"}', 'fakeABC123'),
    ('sk-abcdefghijklmnopqrst', 'abcdefghijklmnopqrst'),
])
def test_opt_in_decision_redaction_masks_values_without_retriggering_gate(text, secret):
    from backend.tools.lib.decision_runtime import redact_decision_text

    masked = redact_decision_text(f'tolong cek {text} sekarang')
    assert secret not in masked
    assert '[REDACTED]' in masked
    assert masked.startswith('tolong cek ') and masked.endswith(' sekarang')
    assert not _has_secret(masked)
    assert redact_decision_text(masked) == masked


def test_decision_redaction_preserves_ordinary_group_chatter():
    from backend.tools.lib.decision_runtime import redact_decision_text

    text = 'harga token: 5000, token: keamanan, password saya lupa'
    assert redact_decision_text(text) == text


def test_private_token_variable_is_masked_in_decision_copy_only():
    from backend.tools.lib.decision_runtime import redact_decision_text

    text = 'cek header "PRIVATE-TOKEN: $GITLAB_PAT" tadi'
    assert _has_secret(text)
    masked = redact_decision_text(text)
    assert '$GITLAB_PAT' not in masked and '[REDACTED]' in masked
    assert not _has_secret(masked)
    assert masked.endswith(' tadi')

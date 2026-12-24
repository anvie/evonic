"""Exercise live WhatsApp group settings without starting the Baileys bridge."""

from unittest.mock import Mock

import pytest
from flask import Flask

from backend.channels.whatsapp import WhatsAppChannel
from backend.channels.whatsapp_shared import SharedWhatsAppChannel
from models.db import db


KEY = 'group_require_mention_or_reply'
AGENT = 'wa-support'
GROUP = '120363000000000001'
SENDER = '628111'
MESSAGE = {'from': SENDER, 'jid': GROUP + '@g.us', 'is_group': True,
           'pushName': 'Budi', 'group_name': 'Support', 'text': 'help'}


@pytest.fixture
def client(monkeypatch, tmp_path):
    from backend.channels.registry import channel_manager
    from models import chat
    from routes.agents import agents_bp
    from routes.settings import settings_bp

    monkeypatch.chdir(tmp_path)
    # The chat manager caches sessions by agent across temporary databases.
    monkeypatch.setattr(chat, 'agent_chat_manager', chat.AgentChatManager())
    monkeypatch.setattr(channel_manager, 'start_channel', lambda cid: True)
    db.create_agent({'id': AGENT, 'name': 'Support'})
    app = Flask(__name__)
    app.config['TESTING'] = True
    app.register_blueprint(agents_bp)
    app.register_blueprint(settings_bp)
    return app.test_client()


@pytest.fixture(params=['whatsapp', 'whatsapp_shared'])
def channel(request, client, monkeypatch):
    from backend.agent_runtime import agent_runtime

    shared = request.param == 'whatsapp_shared'
    config = ({'mode': 'open', 'routes': {GROUP: AGENT, SENDER: AGENT},
               'access_mode': 'unrestricted', 'default_agent_id': AGENT}
              if shared else {'mode': 'restricted', 'allowed_users': [GROUP, SENDER]})
    owner = None if shared else AGENT
    cid = db.create_channel({'agent_id': owner, 'type': request.param,
                             'name': 'Support', 'config': config})
    instance = (SharedWhatsAppChannel if shared else WhatsAppChannel)(cid, owner, config)
    instance.send_message = Mock()
    instance.handle = Mock(return_value={'response': 'answer'})
    monkeypatch.setattr(agent_runtime, 'handle_message', instance.handle)

    def save(value):
        if shared:
            return client.put(f'/api/shared-channels/{cid}', json={KEY: value})
        return client.put(f'/api/agents/{AGENT}/channels/{cid}', json={'config': {KEY: value}})

    instance.save_rule = save
    return instance


def test_live_toggle_preserves_access_and_group_context(channel):
    channel.handle_callback(MESSAGE)
    channel.handle.assert_not_called()
    before = db.get_channel(channel.channel_id)['config']
    assert KEY not in before
    assert channel.save_rule(False).status_code == 200
    assert db.get_channel(channel.channel_id)['config'] == {**before, KEY: False}

    channel.handle_callback(MESSAGE)
    channel.handle.assert_called_once()
    agent, recipient, text, cid = channel.handle.call_args.args
    assert (agent, recipient, cid) == (AGENT, GROUP, channel.channel_id)
    assert 'Support' in text and 'Budi' in text and text.endswith('help')
    assert channel.send_message.call_args.args == (GROUP, 'answer')

    assert channel.save_rule(True).status_code == 200
    channel.handle_callback(MESSAGE)
    channel.handle.assert_called_once()


def test_mentions_replies_and_commands(channel):
    for required in (True, False):
        assert channel.save_rule(required).status_code == 200
        channel.handle.reset_mock()
        channel.handle_callback({**MESSAGE, 'text': '/clear'})
        channel.handle.assert_not_called()
        channel.handle_callback({**MESSAGE, 'bot_mentioned': True, 'text': '@123 help'})
        assert '@123' not in channel.handle.call_args.args[2]
        channel.handle_callback({**MESSAGE, 'quoted_is_bot': True, 'quoted_text': 'hello'})
        channel.handle_callback({**MESSAGE, 'bot_mentioned': True, 'text': '@123 /help'})
        assert channel.handle.call_args.args[2] == '/help'
        assert channel.handle.call_count == 3
        channel.handle_callback({**MESSAGE, 'quoted_is_bot': False, 'quoted_text': 'hello'})
        channel.handle_callback({**MESSAGE, 'text': '', 'audio': {'base64': 'YQ=='}})
        assert channel.handle.call_count == (3 if required else 5)


def test_access_and_dm_only_still_apply(channel):
    assert channel.save_rule(False).status_code == 200
    channel.handle_callback({**MESSAGE, 'jid': '999@g.us'})
    channel.handle.assert_not_called()
    if channel.get_channel_type() == 'whatsapp':
        assert db.get_pending_approvals(channel.channel_id)[0]['external_user_id'] == '999'
    else:
        assert db.get_inbox(channel.channel_id)[0]['external_user_id'] == '999'
    db.update_agent(AGENT, {'dm_only': True})
    channel.handle_callback(MESSAGE)
    channel.handle.assert_not_called()
    channel.handle_callback({'from': SENDER, 'jid': SENDER + '@s.whatsapp.net', 'text': 'hi'})
    channel.handle.assert_called_once()
    assert channel.handle.call_args.args[1] == SENDER


def test_disabled_session_stores_without_reply(channel, monkeypatch):
    assert channel.save_rule(False).status_code == 200
    sid = db.get_or_create_session(AGENT, GROUP, channel.channel_id)
    db.set_session_bot_enabled(sid, False, agent_id=AGENT)
    store = Mock(return_value=1)
    monkeypatch.setattr(db, 'add_chat_message', store)
    channel.handle_callback(MESSAGE)
    store.assert_called_once()
    assert store.call_args.args[:2] == (sid, 'user')
    channel.handle.assert_not_called()
    channel.send_message.assert_not_called()


def test_only_boolean_false_relaxes_rule(channel):
    for invalid in ('false', 0, None):
        assert channel.save_rule(invalid).status_code == 400
        config = db.get_channel(channel.channel_id)['config']
        db.update_channel(channel.channel_id, {'config': {**config, KEY: invalid}})
        channel.handle_callback(MESSAGE)
    channel.handle.assert_not_called()


def test_rule_is_independent_per_channel(channel):
    original = db.get_channel(channel.channel_id)
    other_id = db.create_channel({**original, 'id': 'other', 'name': 'Other'})
    other = type(channel)(other_id, original['agent_id'], original['config'])
    assert channel.save_rule(False).status_code == 200
    other.handle_callback(MESSAGE)
    channel.handle.assert_not_called()
    channel.handle_callback(MESSAGE)
    channel.handle.assert_called_once()


@pytest.mark.parametrize('shared', [False, True])
def test_create_default_and_validation(client, shared):
    url = '/api/shared-channels' if shared else f'/api/agents/{AGENT}/channels'

    def create(name, **config):
        payload = config if shared else {'type': 'whatsapp', 'config': config}
        return client.post(url, json={'name': name, **payload})

    assert create('Default').get_json()['channel']['config'][KEY] is True
    assert create('Opt out', **{KEY: False}).get_json()['channel']['config'][KEY] is False
    assert create('Invalid', **{KEY: 'false'}).status_code == 400

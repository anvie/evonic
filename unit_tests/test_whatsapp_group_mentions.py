"""Exercise live WhatsApp group settings without starting the Baileys bridge."""

import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from flask import Flask

from backend.channels.whatsapp import WhatsAppChannel
from backend.channels.whatsapp_shared import SharedWhatsAppChannel
from models.db import db


KEY = 'group_require_mention_or_reply'
AGENT_KEY = 'whatsapp_group_require_mention_or_reply'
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
    db.create_agent({'id': AGENT, 'name': 'Support', 'message_buffer_seconds': 0})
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
    instance.runtime_handle = agent_runtime.handle_message
    instance.handle = Mock(return_value={'response': 'answer'})
    monkeypatch.setattr(agent_runtime, 'handle_message', instance.handle)

    def save(value):
        return client.put(f'/api/agents/{AGENT}', json={AGENT_KEY: value})

    instance.save_rule = save
    return instance


@pytest.fixture
def decision_model(channel):
    db.create_model({'id': 'test/group', 'name': 'Group', 'type': 'decision',
                     'provider': 'test', 'model_name': 'group', 'enabled': True,
                     'capabilities': {'decision': {'enabled': True, 'structured_output': True,
                                                   'schema_primitives': ['boolean']}}})
    db.set_default_decision_model_ids(['test/group'])


@pytest.fixture
def decision(decision_model, monkeypatch):
    from backend.tools.lib.decision_runtime import DecisionRuntime

    invoke = Mock(return_value=SimpleNamespace(
        error=None, fields=[SimpleNamespace(key='reply', value=True)]))
    monkeypatch.setattr(DecisionRuntime, 'invoke', invoke)
    return invoke


def test_live_toggle_preserves_access_and_group_context(channel, decision):
    channel.handle_callback(MESSAGE)
    channel.handle.assert_not_called()
    before = db.get_channel(channel.channel_id)['config']
    assert KEY not in before
    assert channel.save_rule(False).status_code == 200
    assert db.get_channel(channel.channel_id)['config'] == before
    assert db.get_agent(AGENT)[AGENT_KEY] == 0

    channel.handle_callback(MESSAGE)
    channel.handle.assert_called_once()
    agent, recipient, text, cid = channel.handle.call_args.args
    assert (agent, recipient, cid) == (AGENT, GROUP, channel.channel_id)
    assert 'Support' in text and 'Budi' in text and text.endswith('help')
    assert channel.send_message.call_args.args == (GROUP, 'answer')

    assert channel.save_rule(True).status_code == 200
    channel.handle_callback(MESSAGE)
    channel.handle.assert_called_once()


def test_mentions_replies_and_commands(channel, decision):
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
        assert decision.call_count == (0 if required else 2)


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


def test_agent_rule_applies_across_channels(channel, decision):
    original = db.get_channel(channel.channel_id)
    other_id = db.create_channel({**original, 'id': 'other', 'name': 'Other'})
    other = type(channel)(other_id, original['agent_id'], original['config'])
    assert channel.save_rule(False).status_code == 200
    other.send_message = Mock()
    other.handle_callback(MESSAGE)
    channel.handle_callback(MESSAGE)
    assert channel.handle.call_count == 2
    assert decision.call_count == 2


@pytest.mark.parametrize('channel', ['whatsapp_shared'], indirect=True)
def test_shared_groups_follow_the_routed_agent_live(client, channel, decision):
    db.create_agent({'id': 'other', 'name': 'Other', 'message_buffer_seconds': 0})
    cfg = db.get_channel(channel.channel_id)['config']
    cfg['routes']['999'] = 'other'
    db.update_channel(channel.channel_id, {'config': cfg})
    assert channel.save_rule(False).get_json()['agent'][AGENT_KEY] is False
    other = {**MESSAGE, 'jid': '999@g.us'}
    channel.handle_callback(MESSAGE)
    channel.handle_callback(other)
    decision.assert_called_once()
    channel.handle.assert_called_once()
    assert channel.handle.call_args.args[:2] == (AGENT, GROUP)
    channel.handle_callback({**other, 'bot_mentioned': True})
    assert channel.handle.call_args.args[:2] == ('other', '999')
    decision.assert_called_once()

    # Reassign both groups while the same channel instance is running.
    cfg = db.get_channel(channel.channel_id)['config']
    cfg['routes'].update({GROUP: 'other', '999': AGENT})
    db.update_channel(channel.channel_id, {'config': cfg})
    channel.handle.reset_mock()
    decision.reset_mock()
    channel.handle_callback(MESSAGE)
    channel.handle_callback(other)
    decision.assert_called_once()
    channel.handle.assert_called_once()
    assert channel.handle.call_args.args[:2] == (AGENT, '999')


def test_channel_cannot_override_agent_rule(client, channel):
    if channel.get_channel_type() == 'whatsapp_shared':
        url = f'/api/shared-channels/{channel.channel_id}'
        payload = {KEY: False}
    else:
        url = f'/api/agents/{AGENT}/channels/{channel.channel_id}'
        payload = {'config': {KEY: False}}
    assert client.put(url, json=payload).status_code == 400
    assert db.get_agent(AGENT)[AGENT_KEY] == 1


def test_migration_preserves_opt_out_unless_channels_disagree():
    from models.schema import _migrate_whatsapp_group_rule

    with sqlite3.connect(':memory:') as conn:
        cursor = conn.cursor()
        cursor.execute("CREATE TABLE agents (id TEXT PRIMARY KEY)")
        cursor.execute("CREATE TABLE channels (id TEXT, agent_id TEXT, type TEXT, config TEXT)")
        cursor.executemany("INSERT INTO agents VALUES (?)",
                           [(key,) for key in ('single', 'shared', 'mixed', 'dm', 'new', 'invalid')])
        shared_config = {'routes': {'1': 'shared', '2': 'mixed', '3': 'dm'},
                         'jid_routes': {'3': {'primary': '3@lid'}}, 'default_agent_id': 'new'}
        cursor.executemany("INSERT INTO channels VALUES (?, ?, ?, ?)", [
            ('a', 'single', 'whatsapp', json.dumps({KEY: False, 'mode': 'restricted'})),
            ('b', None, 'whatsapp_shared', json.dumps({KEY: False, **shared_config})),
            ('c', 'mixed', 'whatsapp', '{}'),
            ('d', 'invalid', 'whatsapp', json.dumps({KEY: 'false'})),
            ('e', 'invalid', 'whatsapp', '{'),
        ])
        _migrate_whatsapp_group_rule(cursor)
        assert dict(cursor.execute(f"SELECT id, {AGENT_KEY} FROM agents")) == {
            'single': 0, 'shared': 0, 'mixed': 1, 'dm': 1, 'new': 1, 'invalid': 1}
        configs = dict(cursor.execute("SELECT id, config FROM channels"))
        assert json.loads(configs['a']) == {'mode': 'restricted'}
        assert json.loads(configs['b']) == shared_config
        cursor.execute(f"UPDATE agents SET {AGENT_KEY} = 1 WHERE id = 'shared'")
        _migrate_whatsapp_group_rule(cursor)
        assert cursor.execute(f"SELECT {AGENT_KEY} FROM agents WHERE id = 'shared'").fetchone() == (1,)


@pytest.mark.parametrize('shared', [False, True])
def test_create_default_and_validation(client, shared):
    url = '/api/shared-channels' if shared else f'/api/agents/{AGENT}/channels'

    def create(name, **config):
        payload = config if shared else {'type': 'whatsapp', 'config': config}
        return client.post(url, json={'name': name, **payload})

    assert KEY not in create('Default').get_json()['channel']['config']
    assert db.get_agent(AGENT)[AGENT_KEY] == 1
    assert create('Opt out', **{KEY: False}).status_code == 400
    assert create('Invalid', **{KEY: 'false'}).status_code == 400


def test_unnamed_follow_up_keeps_assistant_in_ten_message_window(channel, decision):
    channel.save_rule(False)
    sid = db.get_or_create_session(AGENT, GROUP, channel.channel_id)
    db.add_chat_message(sid, 'user', 'too old', agent_id=AGENT)
    db.add_chat_message(sid, 'assistant', 'Laporan bulan apa?', agent_id=AGENT)
    db.add_chat_message(sid, 'system', 'internal', agent_id=AGENT)
    decision.return_value.fields[0].value = False
    skipped = [f'pesan {i}' for i in range(8)]
    for text in skipped:
        channel.handle_callback({**MESSAGE, 'text': text})
    channel.handle.assert_not_called()
    channel.send_message.assert_not_called()
    assert not channel.last_group_decision.warning
    decision.return_value.fields[0].value = True
    channel.handle_callback({**MESSAGE, 'text': 'Maret saja'})
    channel.handle.assert_called_once()
    request = decision.call_args.args[0]
    assert request.profile_key == 'whatsapp.group_reply'
    assert request.input_context == {
        'agent_name': 'Support', 'member_names': ['Budi'],
        'messages': [{'role': 'assistant', 'content': 'Laporan bulan apa?'}] + [
            {'role': 'user', 'content': 'Budi: ' + text}
            for text in [*skipped, 'Maret saja']
        ],
    }


def _warning(client, channel):
    url = ('/api/shared-channels' if channel.get_channel_type() == 'whatsapp_shared'
           else f'/api/agents/{AGENT}/channels')
    rows = client.get(url).get_json()['channels']
    return next(row for row in rows if row['id'] == channel.channel_id).get('group_reply_warning')


@pytest.mark.parametrize('problem', ['missing', 'disabled', 'corrupt', 'no_model'])
def test_configuration_warning_and_direct_bypass(client, channel, monkeypatch, problem, caplog):
    profile = db.get_decision_profile('whatsapp.group_reply')
    assert profile['enabled'] and profile['mode'] == 'enforce'
    if problem == 'missing':
        profile = None
    elif problem == 'disabled':
        profile['enabled'] = False
    elif problem == 'corrupt':
        profile['schema'] = {}
    monkeypatch.setattr(db, 'get_decision_profile', lambda key: profile)
    assert not _warning(client, channel)
    updated = channel.save_rule(False).get_json()
    assert 'stored silently' in updated['group_reply_warning']
    assert updated['group_reply_warning'] == _warning(client, channel)
    channel.handle_callback(MESSAGE)
    channel.handle.assert_not_called()
    channel.send_message.assert_not_called()
    assert channel.last_group_decision.warning in caplog.text
    channel.handle_callback({**MESSAGE, 'quoted_is_bot': True})
    channel.handle.assert_called_once()


def test_runtime_failure_warns_and_recovers(client, channel, decision, monkeypatch):
    from backend.channels.registry import channel_manager
    monkeypatch.setattr(channel_manager, 'get_channel_instance', lambda cid: channel)
    channel.save_rule(False)
    decision.side_effect = TimeoutError()
    channel.handle_callback(MESSAGE)
    assert 'failed' in _warning(client, channel)
    decision.side_effect = None
    decision.return_value.fields[0].value = 'true'
    channel.handle_callback(MESSAGE)
    assert 'invalid_result' in _warning(client, channel)
    channel.handle.assert_not_called()
    channel.send_message.assert_not_called()
    decision.return_value.fields[0].value = True
    channel.handle_callback(MESSAGE)
    assert not _warning(client, channel)
    channel.handle.assert_called_once()


def test_credential_gate_warning_blames_the_group_message_not_the_provider(client, channel, decision, monkeypatch):
    from backend.channels.registry import channel_manager
    from backend.tools.lib.decision_runtime import DecisionRuntimeError, DecisionRuntimeErrorCode
    monkeypatch.setattr(channel_manager, 'get_channel_instance', lambda cid: channel)
    channel.save_rule(False)
    decision.side_effect = DecisionRuntimeError(
        DecisionRuntimeErrorCode.SECRET_DETECTED, 'Decision request contains a secret-like value.')
    channel.handle_callback(MESSAGE)
    warning = _warning(client, channel)
    assert 'secret_detected' in warning and 'looks like a credential' in warning
    assert 'provider connectivity' not in warning
    assert 'stored silently' in warning
    channel.handle.assert_not_called()
    decision.side_effect = None
    channel.handle_callback(MESSAGE)
    assert not _warning(client, channel)
    channel.handle.assert_called_once()


def test_live_runtime_timeout_and_recovery(channel, decision_model, monkeypatch):
    from backend.tools.lib.decision_models import (
        DecisionFieldResult, DecisionResult, ProviderMetadata, TimingMetadata,
    )
    from backend.tools.lib.decision_runtime import OpenAIStructuredDecisionAdapter

    # Exercise the seeded schema, default model chain and result validation offline.
    monkeypatch.setattr(db, 'resolve_model_route', None)
    channel.save_rule(False)
    monkeypatch.setattr(OpenAIStructuredDecisionAdapter, 'decide', Mock(side_effect=TimeoutError))
    channel.handle_callback(MESSAGE)
    channel.handle.assert_not_called()
    assert 'deadline_exceeded' in channel.last_group_decision.warning

    def respond(self, invocation):
        return DecisionResult(invocation.profile, invocation.schema.version,
                              (DecisionFieldResult('reply', True, 0.95),),
                              ProviderMetadata('test', 'group'), TimingMetadata(1, 1), 1)

    monkeypatch.setattr(OpenAIStructuredDecisionAdapter, 'decide', respond)
    channel.handle_callback(MESSAGE)
    assert not channel.last_group_decision.warning
    channel.handle.assert_called_once()


def test_disabled_model_warning_clears_on_enable(client, channel, decision, monkeypatch):
    from backend.channels.registry import channel_manager
    monkeypatch.setattr(channel_manager, 'get_channel_instance', lambda cid: channel)
    channel.save_rule(False)
    db.update_model('test/group', {'enabled': False})
    channel.handle_callback(MESSAGE)
    decision.assert_not_called()
    channel.handle.assert_not_called()
    assert 'enabled decision model' in _warning(client, channel)
    db.update_model('test/group', {'enabled': True})
    assert not _warning(client, channel)


@pytest.mark.parametrize('mention', ['@123', '@123 tolong cek yang tadi'])
def test_mention_reaches_agent_with_ten_skipped_messages(channel, decision, monkeypatch, mention):
    from backend.agent_runtime import agent_runtime, context, llm_loop
    from models.chatlog import chatlog_manager

    channel.save_rule(False)
    sid = db.get_or_create_session(AGENT, GROUP, channel.channel_id)
    chatlog_manager.evict(AGENT, sid)
    decision.return_value.fields[0].value = False
    previous = [f'permintaan nomor {n}' for n in range(10)]
    for text in previous:
        channel.handle_callback({**MESSAGE, 'text': text})
    channel.handle.assert_not_called()

    # Run the real ingress and context builder synchronously, stopping before inference.
    channel.handle.side_effect = channel.runtime_handle
    db.update_agent(AGENT, {'message_buffer_seconds': 0})
    queue = Mock(side_effect=lambda task: task.event.set())
    monkeypatch.setattr(agent_runtime, '_put_task', queue)
    monkeypatch.setattr(context, 'build_system_prompt', Mock(return_value='test'))
    monkeypatch.setattr(context, 'build_tools', Mock(return_value=[]))
    channel.send_typing = Mock()
    channel.handle_callback({**MESSAGE, 'bot_mentioned': True, 'text': mention})
    assert decision.call_count == 10
    queue.assert_called_once()
    task = queue.call_args.args[0]
    assert task.ctx.session_id == sid

    class ContextReady(Exception):
        pass

    loop = Mock(side_effect=ContextReady)
    monkeypatch.setattr(llm_loop, 'run_tool_loop', loop)
    with pytest.raises(ContextReady):
        agent_runtime._do_process_inner(task.agent, task.ctx)
    users = [m['content'] for m in loop.call_args.kwargs['messages'] if m['role'] == 'user']
    assert len(users) == 11
    for content, text in zip(users, previous):
        assert 'Budi' in content and text in content
    assert ('Mentioned you' if mention == '@123' else 'tolong cek yang tadi') in users[-1]


@pytest.fixture
def buffered(channel, decision, monkeypatch):
    from backend.agent_runtime import agent_runtime
    from backend.agent_runtime.runtime import _MessageTimer

    db.update_agent(AGENT, {'message_buffer_seconds': 5})
    assert channel.save_rule(False).status_code == 200
    channel.handle.side_effect = channel.runtime_handle
    # Drive the real runtime timer callbacks explicitly without sleeping.
    monkeypatch.setattr(_MessageTimer, 'start', Mock())
    monkeypatch.setattr(agent_runtime, '_buffer_timers', {})
    queue = Mock()
    monkeypatch.setattr(agent_runtime, '_put_task', queue)
    monkeypatch.setattr(agent_runtime, '_mark_task_queued', Mock())
    return SimpleNamespace(timers=agent_runtime._buffer_timers, queue=queue,
                           mark=agent_runtime._mark_task_queued, decision=decision)


def test_buffered_burst_one_decision_and_one_turn(channel, buffered):
    sid = db.get_or_create_session(AGENT, GROUP, channel.channel_id)
    for n in range(11):
        db.add_chat_message(sid, 'user', f'earlier {n}', agent_id=AGENT)
    timers = []
    for i in range(10):
        channel.handle_callback({**MESSAGE, 'text': f'fragment {i}'})
        timers.append(buffered.timers[sid])
    assert all(t.interval == 5 for t in timers)
    for old in timers[:-1]:
        assert old.finished.is_set()
        old.function(*old.args)  # even a cancelled timer racing to fire is harmless
    buffered.mark.assert_not_called()
    buffered.queue.assert_not_called()
    buffered.decision.assert_not_called()
    timers[-1].function(*timers[-1].args)
    buffered.decision.assert_called_once()
    messages = buffered.decision.call_args.args[0].input_context['messages']
    assert [m['content'] for m in messages[:-1]] == [f'earlier {i}' for i in range(1, 11)]
    assert messages[-1]['content'].splitlines() == [f'Budi: fragment {i}' for i in range(10)]
    buffered.queue.assert_called_once()
    assert buffered.queue.call_args.args[0].ctx.external_user_id == GROUP
    assert buffered.queue.call_args.args[0].send_via_channel
    assert not buffered.timers
    assert db.get_message_count(sid, agent_id=AGENT) == 21
    channel.send_message.assert_not_called()


@pytest.mark.parametrize('direct', ['bot_mentioned', 'quoted_is_bot'])
def test_direct_in_middle_of_buffer_bypasses_model(channel, buffered, direct):
    channel.handle_callback(MESSAGE)
    channel.handle_callback({**MESSAGE, direct: True, 'text': '@123 cek ini'})
    channel.handle_callback({**MESSAGE, 'text': 'yang tadi'})
    timer, = buffered.timers.values()
    timer.function(*timer.args)
    buffered.decision.assert_not_called()
    buffered.queue.assert_called_once()
    assert not buffered.timers


@pytest.mark.parametrize('failure', [False, True])
def test_buffered_negative_or_failure_is_silent(channel, buffered, failure):
    if failure:
        buffered.decision.side_effect = TimeoutError()
    else:
        buffered.decision.return_value.fields[0].value = False
    for text in ('hi', 'hello'):
        channel.handle_callback({**MESSAGE, 'text': text})
    timer, = buffered.timers.values()
    timer.function(*timer.args)
    buffered.decision.assert_called_once()
    buffered.queue.assert_not_called()
    buffered.mark.assert_not_called()
    channel.send_message.assert_not_called()
    assert bool(channel.last_group_decision.warning) == failure
    assert not buffered.timers
    assert db.get_message_count(timer.task.ctx.session_id, agent_id=AGENT) == 2


def test_buffered_groups_are_independent(channel, buffered):
    cfg = db.get_channel(channel.channel_id)['config']
    if 'routes' in cfg:
        cfg['routes']['999'] = AGENT
    else:
        cfg['allowed_users'].append('999')
    db.update_channel(channel.channel_id, {'config': cfg})
    channel.handle_callback(MESSAGE)
    channel.handle_callback({**MESSAGE, 'jid': '999@g.us', 'bot_mentioned': True})
    buffered.decision.return_value.fields[0].value = False
    assert len(buffered.timers) == 2
    for timer in list(buffered.timers.values()):
        timer.function(*timer.args)
    buffered.decision.assert_called_once()
    buffered.queue.assert_called_once()
    assert buffered.queue.call_args.args[0].ctx.external_user_id == '999'


def test_mention_required_before_buffer_expires(channel, buffered):
    channel.handle_callback(MESSAGE)
    timer, = buffered.timers.values()
    assert channel.save_rule(True).status_code == 200
    timer.function(*timer.args)
    buffered.decision.assert_not_called()
    buffered.queue.assert_not_called()


def test_group_disabled_before_expiry(channel, buffered):
    channel.handle_callback(MESSAGE)
    timer, = buffered.timers.values()
    db.set_session_bot_enabled(timer.task.ctx.session_id, False, agent_id=AGENT)
    timer.function(*timer.args)
    buffered.decision.assert_not_called()
    buffered.queue.assert_not_called()


def test_mention_supersedes_inflight_decision(channel, buffered):
    channel.handle_callback(MESSAGE)
    first, = buffered.timers.values()

    def during_decision(request):
        channel.handle_callback({**MESSAGE, 'bot_mentioned': True})
        return buffered.decision.return_value

    buffered.decision.side_effect = during_decision
    first.function(*first.args)
    buffered.queue.assert_not_called()
    latest, = buffered.timers.values()
    latest.function(*latest.args)
    buffered.decision.assert_called_once()
    buffered.queue.assert_called_once()


@pytest.mark.parametrize('all_messages', [True, False])
def test_real_timer_queues_once_without_second_delay(channel, decision, monkeypatch, all_messages):
    import queue
    from backend.agent_runtime import agent_runtime

    db.update_agent(AGENT, {'message_buffer_seconds': 0.3})
    channel.save_rule(not all_messages)
    channel.handle.side_effect = channel.runtime_handle
    tasks = queue.Queue()
    monkeypatch.setattr(agent_runtime, '_message_queue', tasks)
    monkeypatch.setattr(agent_runtime, '_buffer_timers', {})
    for text in ('tolong cek', 'laporan kemarin'):
        channel.handle_callback({**MESSAGE, 'text': text, 'bot_mentioned': not all_messages})
    timer, = agent_runtime._buffer_timers.values()
    timer.join(timeout=3)
    assert not timer.is_alive()
    assert decision.call_count == int(all_messages)
    assert tasks.qsize() == 1
    assert tasks.get_nowait().ctx.external_user_id == GROUP
    assert not agent_runtime._buffer_timers


def test_enabling_all_messages_keeps_an_already_buffered_mention(channel, buffered):
    channel.save_rule(True)
    channel.handle_callback({**MESSAGE, 'bot_mentioned': True})
    channel.save_rule(False)
    channel.handle_callback(MESSAGE)
    timer, = buffered.timers.values()
    timer.function(*timer.args)
    buffered.decision.assert_not_called()
    buffered.queue.assert_called_once()
    assert buffered.queue.call_args.kwargs['already_queued']


@pytest.mark.parametrize('direct', ['bot_mentioned', 'quoted_is_bot'])
def test_follow_up_sees_previous_explicit_address_without_requiring_name(channel, buffered, direct):
    channel.handle_callback({**MESSAGE, 'text': '@123 buat ringkasan' if direct == 'bot_mentioned'
                             else 'buat ringkasan', direct: True})
    timer, = buffered.timers.values()
    timer.function(*timer.args)
    buffered.decision.assert_not_called()
    sid = timer.task.ctx.session_id
    db.add_chat_message(sid, 'assistant', 'Mau versi panjang atau pendek?', agent_id=AGENT)
    channel.handle_callback({**MESSAGE, 'text': 'yang pendek saja'})
    timer, = buffered.timers.values()
    timer.function(*timer.args)
    buffered.decision.assert_called_once()
    assert buffered.decision.call_args.args[0].input_context['messages'] == [
        {'role': 'user', 'content': 'Budi: buat ringkasan', 'addressed_to_assistant': True},
        {'role': 'assistant', 'content': 'Mau versi panjang atau pendek?'},
        {'role': 'user', 'content': 'Budi: yang pendek saja'},
    ]


def test_long_unicode_burst_preserves_ten_context_entries_under_runtime_limit(channel, buffered):
    from backend.tools.lib.decision_runtime import DecisionRuntime

    sid = db.get_or_create_session(AGENT, GROUP, channel.channel_id)
    for i in range(10):
        db.add_chat_message(sid, 'user', f'{i} ' + '📦' * 1200, agent_id=AGENT)
    for _ in range(8):
        channel.handle_callback({**MESSAGE, 'text': '📦' * 1200})
    timer, = buffered.timers.values()
    timer.function(*timer.args)
    request = buffered.decision.call_args.args[0]
    profile = db.get_decision_profile(request.profile_key)
    invocation = DecisionRuntime(db)._invocation(request, profile)
    messages = invocation.input_context['messages']
    assert len(messages) == 11
    assert all(entry['content'].startswith(str(i)) for i, entry in enumerate(messages[:-1]))
    assert messages[-1]['content'].startswith('Budi:')


def test_redacted_group_context_reaches_provider_and_activity_once(channel, decision_model, monkeypatch):
    import json
    from backend.tools.lib.decision_models import (
        DecisionFieldResult, DecisionResult, ProviderMetadata, TimingMetadata,
    )
    from backend.tools.lib.decision_runtime import OpenAIStructuredDecisionAdapter

    monkeypatch.setattr(db, 'resolve_model_route', None)
    channel.save_rule(False)
    sid = db.get_or_create_session(AGENT, GROUP, channel.channel_id)
    previous = 'Saya cek token=OldValue123'
    db.add_chat_message(sid, 'assistant', previous, agent_id=AGENT)
    seen = []

    def respond(self, invocation):
        seen.append(invocation.input_context)
        return DecisionResult(invocation.profile, invocation.schema.version,
                              (DecisionFieldResult('reply', True, 0.95),),
                              ProviderMetadata('test', 'group'), TimingMetadata(1, 1), 1)

    monkeypatch.setattr(OpenAIStructuredDecisionAdapter, 'decide', respond)
    current = 'tolong periksa api_key=NewValue456 sekarang'
    channel.handle_callback({**MESSAGE, 'text': current, 'quoted_text': 'secret=QuoteValue789'})
    assert len(seen) == 1
    assert not channel.last_group_decision.warning
    channel.handle.assert_called_once()
    assert channel.handle.call_args.args[2].endswith(current)
    assert db.get_session_messages(sid, agent_id=AGENT)[0]['content'] == previous
    events = db.list_decision_activity(filters={'profile_key': 'whatsapp.group_reply'})
    assert len(events) == 1
    activity = db.get_decision_activity(events[0]['id'])
    assert activity['input_context'] == seen[0]
    payload = json.dumps(seen[0])
    assert payload.count('[REDACTED]') == 3
    assert 'tolong periksa' in payload and 'sekarang' in payload
    for value in ('OldValue123', 'NewValue456', 'QuoteValue789'):
        assert value not in payload


def test_buffer_masks_before_truncation_and_preserves_history(channel, buffered, caplog):
    text = 'token=Prefix123' + 'X' * 1500 + 'Tail456'
    for fragment in (text, 'Authorization: Bearer Other789', 'bisa cek ini?'):
        channel.handle_callback({**MESSAGE, 'text': fragment})
    timer, = buffered.timers.values()
    timer.function(*timer.args)
    buffered.decision.assert_called_once()
    request = buffered.decision.call_args.args[0]
    content = request.input_context['messages'][-1]['content']
    assert content.count('[REDACTED]') == 2
    assert 'Tail456' not in content and 'Other789' not in content
    assert content.endswith('bisa cek ini?')
    rows, _ = db.get_session_messages_full(timer.task.ctx.session_id, agent_id=AGENT)
    assert rows[0]['content'].endswith(text)
    assert 'Prefix123' not in caplog.text and 'Other789' not in caplog.text


def test_monitor_prompts_are_not_group_dialogue(channel, decision):
    channel.save_rule(False)
    sid = db.get_or_create_session(AGENT, GROUP, channel.channel_id)
    db.add_chat_message(sid, 'assistant', 'Deployment sedang berjalan.', agent_id=AGENT)
    for tag in ('[SYSTEM/MONITOR]', '[MONITOR]'):
        db.add_chat_message(sid, 'user', f'{tag} Monitor fired on "PRIVATE-TOKEN: $GITLAB_PAT"',
                            agent_id=AGENT)
    db.add_chat_message(sid, 'user', 'internal command', agent_id=AGENT, metadata={'monitor_id': 'mon-1'})
    for i in range(8):
        db.add_chat_message(sid, 'user', f'update {i}', agent_id=AGENT)
    channel.handle_callback({**MESSAGE, 'text': 'sudah selesai?'})
    decision.assert_called_once()
    messages = decision.call_args.args[0].input_context['messages']
    assert [row['content'] for row in messages] == [
        'Deployment sedang berjalan.', *(f'update {i}' for i in range(8)), 'Budi: sudah selesai?',
    ]
    assert not channel.last_group_decision.warning


def test_only_another_member_mentioned_is_stored_without_model(channel, decision):
    channel.save_rule(False)
    channel.handle_callback({**MESSAGE, 'other_mentioned': True, 'text': '@987654 bisa bantu?'})
    decision.assert_not_called()
    channel.handle.assert_not_called()
    channel.send_message.assert_not_called()
    sid = db.get_session_id(AGENT, GROUP, channel.channel_id)
    rows, _ = db.get_session_messages_full(sid, agent_id=AGENT)
    assert rows[-1]['content'].endswith('@987654 bisa bantu?')
    channel.handle_callback({**MESSAGE, 'text': 'sudah?'})
    history = decision.call_args.args[0].input_context['messages']
    assert history[0]['addressed_to_member'] is True
    assert '987654' not in history[0]['content']


@pytest.mark.parametrize('direct', ['bot_mentioned', 'quoted_is_bot'])
def test_direct_bot_target_beats_member_mention(channel, buffered, direct):
    channel.handle_callback({**MESSAGE, 'other_mentioned': True, 'text': '@987654 tolong'})
    channel.handle_callback({**MESSAGE, direct: True, 'other_mentioned': True})
    timer, = buffered.timers.values()
    timer.function(*timer.args)
    buffered.decision.assert_not_called()
    buffered.queue.assert_called_once()


def test_only_member_mentioned_in_buffer_does_not_trigger_agent(channel, buffered):
    channel.handle_callback({**MESSAGE, 'other_mentioned': True, 'text': '@987654'})
    channel.handle_callback({**MESSAGE, 'text': 'tolong cek pipeline'})
    timer, = buffered.timers.values()
    timer.function(*timer.args)
    buffered.decision.assert_not_called()
    buffered.queue.assert_not_called()


def test_similar_member_name_is_not_agent_alias(channel, decision):
    db.update_agent(AGENT, {'name': 'Miranda', 'description': 'DevOps, token=FakeValue123'})
    channel.save_rule(False)
    channel.handle_callback({**MESSAGE, 'text': '@Mira tolong cek'})
    decision.assert_not_called()
    # Learn a display name even if the member's earlier message needed no response.
    decision.return_value.fields[0].value = False
    channel.handle_callback({**MESSAGE, 'from': '789', 'pushName': 'Mira Example', 'text': 'pagi'})
    decision.reset_mock()
    decision.return_value.fields[0].value = True
    for text in ('Mira, tolong cek pipeline', 'halo mira minta tolong', 'Mira Example: cek ini'):
        channel.handle_callback({**MESSAGE, 'text': text})
    decision.assert_not_called()
    channel.handle.assert_not_called()
    channel.handle_callback({**MESSAGE, 'text': 'Miranda, tolong cek pipeline Mira'})
    decision.assert_called_once()
    context = decision.call_args.args[0].input_context
    assert context['agent_name'] == 'Miranda'
    assert context['agent_description'] == 'DevOps, [REDACTED]'
    assert 'Mira Example' in context['member_names']
    assert '789' not in context['member_names']
    channel.handle.assert_called_once()


def test_member_name_cache_is_group_scoped(channel, buffered):
    db.update_agent(AGENT, {'name': 'Miranda'})
    cfg = db.get_channel(channel.channel_id)['config']
    if 'routes' in cfg:
        cfg['routes']['999'] = AGENT
    else:
        cfg['allowed_users'].append('999')
    db.update_channel(channel.channel_id, {'config': cfg})
    channel.handle_callback({**MESSAGE, 'from': '789', 'pushName': 'Mira', 'text': 'pagi'})
    channel.handle_callback({**MESSAGE, 'text': 'Mira, tolong cek'})
    channel.handle_callback({**MESSAGE, 'jid': '999@g.us', 'text': 'Mira, tolong cek'})
    for timer in list(buffered.timers.values()):
        timer.function(*timer.args)
    buffered.decision.assert_called_once()
    assert 'Mira' not in buffered.decision.call_args.args[0].input_context['member_names']
    assert buffered.queue.call_args.args[0].ctx.external_user_id == '999'


def test_directory_before_first_message_and_trailing_salutations(channel, decision):
    db.update_agent(AGENT, {'name': 'Miranda'})
    channel.save_rule(False)
    # The bridge finds this participant via group metadata, before she speaks.
    for text in ('Mira, tolong cek', 'halo, mira tolong cek', 'Bisa cek log, Mira?',
                 'tolong cek ya Mira!', 'Tolong cek log Mira', 'boleh cek, Mbak Mira?',
                 'Tolong cek, Mira Example.', 'Please check, Mira'):
        channel.handle_callback({**MESSAGE, 'group_member_names': ['Mira Example'], 'text': text})
    decision.assert_not_called()
    channel.handle.assert_not_called()
    sid = db.get_session_id(AGENT, GROUP, channel.channel_id)
    rows, _ = db.get_session_messages_full(sid, agent_id=AGENT)
    assert len(rows) == 8
    for row in rows:
        assert row['metadata']['whatsapp_group_other']
        assert 'group_member_names' not in row['metadata']


def test_directory_keeps_references_and_quotes_out_of_salutation_check(channel, decision):
    db.update_agent(AGENT, {'name': 'Miranda'})
    channel.save_rule(False)
    for text in ('Miranda, tolong cek pipeline Mira', 'Miranda, cek hasil dari Mira.',
                 'Tolong cek laporan dari Mira.', 'Tolong kirim ke Mira',
                 'Miranda, bantu cek log', 'Tolong cek hasilnya, Miranda?'):
        channel.handle_callback({**MESSAGE, 'text': text, 'group_member_names': ['Mira'],
                                 'quoted_text': 'Mira, tolong cek', 'quoted_sender': '789'})
    assert decision.call_count == 6
    assert channel.handle.call_count == 6
    channel.handle_callback({**MESSAGE, 'text': 'Cek lagi, Mira?', 'group_member_names': ['Mira'],
                             'quoted_text': 'Barusan gagal', 'quoted_sender': '789'})
    assert decision.call_count == 6


def test_directory_target_survives_burst_without_persisting_name_list(channel, buffered):
    db.update_agent(AGENT, {'name': 'Miranda'})
    channel.handle_callback({**MESSAGE, 'text': 'Mira', 'group_member_names': ['Mira']})
    channel.handle_callback({**MESSAGE, 'text': 'bisa tolong cek pipeline?'})
    timer, = buffered.timers.values()
    timer.function(*timer.args)
    buffered.decision.assert_not_called()
    buffered.queue.assert_not_called()
    # Explicitly addressing the bot still overrides a member salutation.
    channel.handle_callback({**MESSAGE, 'text': 'Cek, Mira?', 'group_member_names': ['Mira']})
    channel.handle_callback({**MESSAGE, 'text': '@123', 'bot_mentioned': True})
    timer, = buffered.timers.values()
    timer.function(*timer.args)
    buffered.decision.assert_not_called()
    buffered.queue.assert_called_once()


def test_trailing_name_learned_without_directory(channel, decision):
    channel.save_rule(False)
    channel.handle_callback({**MESSAGE, 'from': '789', 'pushName': 'Niko Example', 'text': 'pagi'})
    decision.reset_mock()
    channel.handle.reset_mock()
    channel.handle_callback({**MESSAGE, 'text': 'Tolong cek pipeline, Niko?'})
    channel.handle.assert_not_called()
    decision.assert_not_called()

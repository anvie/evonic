import json
import sqlite3
from contextlib import nullcontext

from models.chat import AgentChatDB
from models.mixins.chat_delegation import ChatDelegationMixin


def test_only_eligible_direct_sessions_and_no_content():
    conn = sqlite3.connect(':memory:')
    conn.executescript("""
        CREATE TABLE agents(id);
        INSERT INTO agents VALUES ('a'), ('b');
        CREATE TABLE channels(id, type);
        INSERT INTO channels VALUES ('t','telegram'), ('w','whatsapp');
        CREATE TABLE session_flags(session_id, no_memory);
        INSERT INTO session_flags VALUES ('private',1);
        CREATE TABLE session_index(agent_id,session_id,external_user_id,channel_id,archived,updated_at);
        INSERT INTO session_index VALUES
            ('a','web','web_test',NULL,0,'2026-12-02'),
            ('a','private','web_test',NULL,0,'2026-12-02'),
            ('b','external','123','t',0,'2026-12-02'),
            ('a','wrong_channel','123','w',0,'2026-12-02'),
            ('b','bound','456','w',0,'2026-12-02'),
            ('a','stranger','456','w',0,'2026-12-02'),
            ('a','old','web_test',NULL,1,'2026-12-02'),
            ('a','anon','anonymous',NULL,0,'2026-12-02');
        CREATE TABLE chat_sessions AS SELECT session_id AS id, external_user_id, channel_id, archived FROM session_index;
        CREATE TABLE chat_messages(id INTEGER PRIMARY KEY,session_id,created_at,role,metadata);
    """)
    channel = {'channel_message_id': 'id', 'is_reply': False}
    web = {'client_message_id': 'id'}
    def add(sid, minute, meta, role='user'):
        conn.execute('INSERT INTO chat_messages VALUES (NULL,?,?,?,?)',
                     (sid, f'2026-12-01 12:{minute:02}:00', role, json.dumps(meta)))
    add('web', 0, web)
    add('web', 1, {'privnt_notify': True}, 'assistant')
    add('web', 2, web)
    add('web', 3, dict(web, agent_message=True))
    add('web', 4, {})
    add('external', 5, channel)
    add('external', 6, dict(channel, is_reply=True))
    add('external', 7, {'channel_message_id': 'legacy'})
    add('bound', 8, {}, 'assistant')
    add('bound', 9, channel)
    add('bound', 10, channel)
    for sid in ('old', 'private', 'wrong_channel', 'anon', 'stranger'):
        add(sid, 9, {**web, **channel})
    chat = object.__new__(AgentChatDB)
    chat._connect = lambda: nullcontext(conn)
    host = ChatDelegationMixin()
    host._connect = chat._connect
    host._chat_db = lambda agent: chat
    result = host.personal_activity_times('2026-12-01', '2026-12-02', ('123', 'telegram'),
                                          {('b', 'bound', '456')})
    assert sorted(result) == [(f'2026-12-01 12:{i:02}:00', kind) for i, kind in enumerate(
        ['human', 'outbound', 'reply', 'outbound', 'activity', 'human', 'reply', 'reply', 'outbound', 'reply', 'human'])]

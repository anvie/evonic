"""Inline video parts must never reach a provider that cannot take them."""

import copy

from backend.llm_client import _strip_video_parts


def _video_message():
    return {"role": "user", "content": [
        {"type": "text", "text": "make a video from this"},
        {"type": "video_url", "video_url": {"url": "data:video/mp4;base64,AAAA"}},
    ]}


def test_video_part_is_replaced_by_text_note():
    stripped = _strip_video_parts([_video_message()])

    parts = stripped[0]["content"]
    assert [p["type"] for p in parts] == ["text", "text"]
    assert parts[0]["text"] == "make a video from this"
    assert "video" in parts[1]["text"].lower()
    assert "base64" not in str(stripped)


def test_input_messages_are_not_mutated():
    messages = [_video_message(), {"role": "assistant", "content": "ok"}]
    snapshot = copy.deepcopy(messages)

    _strip_video_parts(messages)

    assert messages == snapshot


def test_messages_without_video_pass_through_untouched():
    messages = [
        {"role": "user", "content": "hello"},
        {"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAAA"}}]},
    ]

    assert _strip_video_parts(messages) == messages

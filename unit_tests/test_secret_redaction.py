"""Tests for backend.services.secret_redaction.

Covers the shared credential patterns used by tool-output redaction (llm_loop)
and safety-telemetry command previews.  Every value here is obviously fake.
"""

import pytest

from backend.services.secret_redaction import (
    REDACTED,
    redact_obj,
    redact_text,
)


# ---------------------------------------------------------------------------
# The motivating example: env-style dump with one password among siblings
# ---------------------------------------------------------------------------

ENV_DUMP = (
    'DO_POSTGRES_HOST: "127.0.0.1"\n'
    'DO_POSTGRES_PORT: "5432"\n'
    'DO_POSTGRES_DATABASE: "stg_ops"\n'
    'DO_POSTGRES_PASSWORD: "dhAjmq2EFx7n17"\n'
    'DO_POSTGRES_USER: "stg_ops"'
)


def test_json_fragment_in_stdout_preserves_siblings():
    stdout = (
        '  "brevo": {\n'
        '    "api_key": "fake-value-without-provider-prefix",\n'
        '    "sender_name": "Demo"\n'
        '  },'
    )
    result = redact_obj({"stdout": stdout})
    assert result["stdout"] == stdout.replace("fake-value-without-provider-prefix", REDACTED)
    assert redact_obj(result) == result


def test_compact_json_with_escaped_quote_in_password():
    raw = r'{"password":"fake\" trailing text","tokenizer":"demo","auth_token":"fake"}'
    assert redact_text(raw) == '{"password":"[REDACTED]","tokenizer":"demo","auth_token":"[REDACTED]"}'


def test_env_dump_redacts_only_the_password():
    out = redact_text(ENV_DUMP)
    assert 'DO_POSTGRES_PASSWORD: "[REDACTED]"' in out
    assert "dhAjmq2EFx7n17" not in out
    # Sibling keys survive untouched.
    assert 'DO_POSTGRES_HOST: "127.0.0.1"' in out
    assert 'DO_POSTGRES_PORT: "5432"' in out
    assert 'DO_POSTGRES_DATABASE: "stg_ops"' in out
    assert 'DO_POSTGRES_USER: "stg_ops"' in out


# ---------------------------------------------------------------------------
# Assignment variants
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("line,secret", [
    ('password=hunter2', 'hunter2'),
    ('PGPASSWORD=pgS3cret', 'pgS3cret'),
    ('MYSQL_PWD=mySqlS3cret', 'mySqlS3cret'),
    ('NPM_TOKEN=npmS3cret', 'npmS3cret'),
    ('DOCKER_PASSWORD: "dqS3cret"', 'dqS3cret'),
    ("REDIS_PASSWORD: 'sqS3cret'", 'sqS3cret'),
    ('DB_PASSWORD=`bqS3cret`', 'bqS3cret'),
    ('AWS_SECRET_ACCESS_KEY=awsS3cret', 'awsS3cret'),
    ('api_key: "akS3cret"', 'akS3cret'),
    ('export GH_TOKEN=ghS3cret', 'ghS3cret'),
])
def test_assignment_variants(line, secret):
    out = redact_text(line)
    assert secret not in out
    assert REDACTED in out


@pytest.mark.parametrize("line", [
    'curl --password "s3cret" -u user',
    'curl --password=s3cret -u user',
    'tool --api-key value123',
    'tool --npm-token "npmval"',
])
def test_flag_variants(line):
    out = redact_text(line)
    assert REDACTED in out
    for frag in ('s3cret', 'value123', 'npmval'):
        assert frag not in out


@pytest.mark.parametrize("line,secret", [
    ('mysql -pMySecret -e "select 1"', 'MySecret'),
    ('Authorization: Bearer abcdefgh12345678', 'abcdefgh12345678'),
    ('Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U',
     'dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U'),
    ('postgres://user:s3cret@db.example.com:5432/stg', 's3cret'),
    ('https://deploy:ghp_abcdefghijklmnopqrstuvwx@github.com/x/y.git',
     'ghp_abcdefghijklmnopqrstuvwx'),
])
def test_other_credential_shapes(line, secret):
    out = redact_text(line)
    assert secret not in out
    assert REDACTED in out


def test_pem_private_key_block():
    pem = ("-----BEGIN RSA PRIVATE KEY-----\n"
           "MIIBOwIBAAJFAk�fakekeymaterial\n"
           "-----END RSA PRIVATE KEY-----")
    out = redact_text(pem)
    assert "fakekeymaterial" not in out
    assert "[REDACTED PRIVATE KEY]" in out


@pytest.mark.parametrize("token", [
    "xkeysib-" + "a" * 64 + "-" + "b" * 16,
    "sk-ant-api03-abcdefghijklmnopqrstuvwx",
    "sk-abcdefghijklmnopqrstuvwx",
    "ghp_abcdefghijklmnopqrstuvwx",
    # Assembled at runtime so the literal never appears in the diff
    # (GitHub push protection flags it as a Slack API token).
    "xox" + "b-1234567890-abcdefghijklmnop",
    "AKIAIOSFODNN7EXAMPLE",
])
def test_provider_token_prefixes(token):
    out = redact_text(f"export KEY={token}")
    assert token not in out
    assert REDACTED in out


# ---------------------------------------------------------------------------
# Idempotency
# ---------------------------------------------------------------------------

def test_idempotent():
    once = redact_text(ENV_DUMP)
    assert redact_text(once) == once


# ---------------------------------------------------------------------------
# redact_obj: recursive traversal of tool-result structures
# ---------------------------------------------------------------------------

def test_redact_obj_nested_structures():
    obj = {
        "stdout": ENV_DUMP,
        "exit_code": 0,
        "duration": 1.25,
        "meta": {"password": "nestedS3cret", "count": 3},
        "lines": ["PGPASSWORD=plainS3cret", "ok line", 42, None],
    }
    out = redact_obj(obj)
    assert "dhAjmq2EFx7n17" not in out["stdout"]
    assert out["meta"]["password"] == REDACTED
    assert "plainS3cret" not in out["lines"][0]
    # Non-string values pass through unchanged.
    assert out["exit_code"] == 0
    assert out["duration"] == 1.25
    assert out["meta"]["count"] == 3
    assert out["lines"][2] == 42
    assert out["lines"][3] is None
    # Original is not mutated.
    assert "dhAjmq2EFx7n17" in obj["stdout"]


def test_redact_obj_preserves_containers():
    assert redact_obj(("PGPASSWORD=tupS3cret", 1))[0] == "PGPASSWORD=" + REDACTED
    assert isinstance(redact_obj(("a", "b")), tuple)
    assert redact_obj([{"k": "token: listS3cret"}])[0]["k"] == "token: " + REDACTED


def test_redact_obj_depth_cap():
    deep = "PGPASSWORD=deepS3cret"
    for _ in range(20):
        deep = {"n": deep}
    out = redact_obj(deep)
    for _ in range(20):
        out = out["n"]
    assert out == "PGPASSWORD=" + REDACTED

    cycle = []
    cycle.append(cycle)
    assert REDACTED in repr(redact_obj(cycle))


def test_redact_obj_non_string_scalars():
    assert redact_obj(42) == 42
    assert redact_obj(None) is None
    assert redact_obj(True) is True


@pytest.mark.parametrize("key", [
    "clientSecret", "accessToken", "refreshToken", "dbPassword", "PGPASSWORD",
    "private_key", "Authorization", "Proxy-Authorization", "Cookie", "Set-Cookie",
    "session_id", "password", "apiKey", "X-Api-Key",
])
def test_structured_and_serialized_fields_match(key):
    obj = {key: "fake value", "ok": "visible"}
    assert redact_obj(obj) == {key: REDACTED, "ok": "visible"}
    raw = '{"%s":"fake value","ok":"visible"}' % key
    assert redact_text(raw) == raw.replace("fake value", REDACTED)


@pytest.mark.parametrize("line", [
    "{'password': 'fake value'}",
    r'password="first\" fake value"',
    r'cmd --api_key "first\" fake value"',
    '  "client_secret": "partial fake value',
    'Cookie: sid=abc; other=fake',
    "curl -H 'Authorization: ApiKey fake' https://example.test",
    "Authorization: Bearer fake",
    'Authorization: "fake"',
    'Cookie: sid="fake"; other=fake',
    'password="first\nfake"',
    'PASSWORD=\n  "fake"',
    'token=Bearer fake',
    'https://user:first@fake@host.test',
    "curl -u user:fake https://example.test",
    "redis://:fake@localhost:6379",
    "https://fake@host.test/repo",
    "https://host.test/?X-Amz-Signature=fake&ok=yes",
    "-----BEGIN PRIVATE KEY-----\nfake",
    "private_key: |\n  -----BEGIN PRIVATE KEY-----\n  fake\n  -----END PRIVATE KEY-----",
    "mysql -p'first fake' database",
])
def test_additional_secret_shapes(line):
    masked = redact_text(line)
    assert "fake" not in masked
    assert REDACTED in masked or "[REDACTED PRIVATE KEY]" in masked
    assert redact_text(masked) == masked


@pytest.mark.parametrize("prefix", [
    "github_pat_", "glpat-", "npm_", "AIza", "ASIA", "SG.", "sk_live_", "rk_test_",
])
def test_more_provider_literals(prefix):
    suffix = {
        "ASIA": "A" * 16,
        "SG.": "a" * 22 + "." + "b" * 43,
        "AIza": "a" * 35,
    }.get(prefix, "a" * 32)
    assert redact_text("value " + prefix + suffix) == "value " + REDACTED


def test_safe_metadata_and_urls_survive():
    data = {"tokenizer": "abc", "bypass": "no", "public_key": "ok", "monkey": "yes"}
    assert redact_obj(data) == data
    url = "https://example.test/docs?user=demo@example.test"
    assert redact_text(url) == url

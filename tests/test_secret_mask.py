"""Conversation mining masks credentials before filing (fork item D10).

Every fake secret is assembled at run time so no scanner sees one in this file.
"""

import json

import pytest

from mempalace.config import MempalaceConfig
from mempalace.convo_miner import mine_convos
from mempalace.palace import get_collection
from mempalace.secret_mask import mask_secrets

BODY = "aB3dE6gH9jK2mN5pQ8sT1vW4yZ7cF0hL" * 3
PEM = "\n".join(
    ["-----BEGIN RSA " + "PRIVATE KEY-----", BODY[:64], BODY[:20], "-----END RSA PRIVATE KEY-----"]
)

SECRETS = [
    ("anthropic-key", "sk-" + "ant-api03-" + BODY[:40]),
    ("api-key", "sk-" + BODY[:48]),
    ("api-key", "sk-" + "proj-" + BODY[:40]),
    ("github-token", "ghp_" + BODY[:36]),
    ("github-token", "github_" + "pat_" + BODY[:40]),
    ("aws-access-key", "AKIA" + "Q7" * 8),
    ("slack-token", "xox" + "b-1234567890-" + BODY[:24]),
    ("google-key", "AIza" + BODY[:35]),
    ("jwt", ".".join(["eyJ" + BODY[:20], "eyJ" + BODY[:20], BODY[:30]])),
    ("private-key", PEM),
]


@pytest.mark.parametrize("kind,secret", SECRETS)
def test_known_formats_are_masked(kind, secret):
    for wrap in ("use {} now", "> {}\n", '{{"v": "a\\n{}"}}'):
        assert mask_secrets(wrap.format(secret)) == wrap.format(f"[REDACTED:{kind}]")


@pytest.mark.parametrize(
    "template",
    [
        "Authorization: Bearer {}",
        "export AWS_SECRET_ACCESS_KEY={}",
        "aws_session_token = {}",
        "GITHUB_TOKEN={}",
        'password: "{}"',
        '{{"apiKey": "{}"}}',
        "ENCRYPTION_KEY='{}'",
    ],
)
def test_headers_and_assignments_keep_their_name(template):
    masked = mask_secrets(template.format(BODY[:40]))
    assert BODY[:40] not in masked
    assert masked.startswith(template.split("{}")[0].replace("{{", "{"))
    assert "[REDACTED:" in masked


def test_truncated_private_key_is_masked():
    text = PEM.rsplit("\n", 2)[0] + "\n... rest omitted"
    assert mask_secrets(text) == "[REDACTED:private-key]\n... rest omitted"


@pytest.mark.parametrize(
    "text",
    [
        "The bearer of this token must authenticate; a secret: keep it simple.",
        "Set the Authorization header to Bearer <your-token-here>.",
        "PEM files start with -----BEGIN PRIVATE KEY----- and hold base64.",
        "commit 3f786850e387550fdab836ed7e6dc881de23001b fixes the task-scheduler",
        "session 550e8400-e29b-41d4-a716-446655440000",
        "token = 550e8400-e29b-41d4-a716-446655440000",
        "api_key = os.environ.get('OPENAI_API_KEY_2')",
        "password = settings.database.password2",
        "token = response2.data.access_token",
        "TOKEN=$GITHUB_TOKEN_FOR_CI_2",
        "secret: my-k8s-secret-name-v2",
        "cache_key = 3f786850e387550fdab836ed7e6dc881",
        "SSH_KEY=~/.ssh/id_ed25519_work",
        "max_tokens=4096 and next_token = tokenizer.decode(ids[0])",
        "class='sk-spinner-delay-1s-animation-wrapper'",
        "sk-learn and risk-assessment-for-the-2026-roadmap-review",
    ],
)
def test_ordinary_text_is_untouched(text):
    assert mask_secrets(text) == text


def _write_session(path, *turns):
    lines = []
    for user, assistant in turns:
        for role, content in (("user", user), ("assistant", assistant)):
            lines.append(json.dumps({"type": role, "message": {"role": role, "content": content}}))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _mine(tmp_path, extract_mode):
    palace = str(tmp_path / "palace")
    mine_convos(str(tmp_path / "chats"), palace, wing="w", extract_mode=extract_mode)
    got = get_collection(palace).get(include=["documents", "metadatas"])
    return "\n".join(got["documents"]), got["metadatas"]


def _session(tmp_path):
    chats = tmp_path / "chats"
    chats.mkdir()
    secret = "ghp_" + BODY[:36]
    _write_session(
        chats / "s.jsonl",
        (f"We decided to use this token {secret} for deploys", "Agreed, decided."),
        ("Why did we decide that?", "Because we chose the simpler approach."),
        ("Anything else?", "No, that is the whole decision for now."),
    )
    return secret


@pytest.mark.parametrize("extract_mode", ["exchange", "general"])
def test_mined_drawers_hold_no_secret(tmp_path, extract_mode):
    secret = _session(tmp_path)
    documents, metadatas = _mine(tmp_path, extract_mode)
    assert secret not in documents
    assert "[REDACTED:github-token]" in documents
    assert any("conversations.secret_mask" in m.get("transforms", "") for m in metadatas)


def test_env_opt_out_and_unchanged_files_are_not_remined(tmp_path, monkeypatch):
    secret = _session(tmp_path)
    monkeypatch.setenv("MEMPALACE_CONVO_MASK_SECRETS", "0")
    documents, _ = _mine(tmp_path, "exchange")
    assert secret in documents

    monkeypatch.delenv("MEMPALACE_CONVO_MASK_SECRETS")
    documents, _ = _mine(tmp_path, "exchange")
    assert secret in documents  # unchanged file: skipped, old drawers stay


def test_config_opt_out(tmp_path, monkeypatch):
    monkeypatch.delenv("MEMPALACE_CONVO_MASK_SECRETS", raising=False)
    assert MempalaceConfig(config_dir=str(tmp_path)).convo_mask_secrets is True
    (tmp_path / "config.json").write_text(json.dumps({"convo": {"mask_secrets": False}}))
    assert MempalaceConfig(config_dir=str(tmp_path)).convo_mask_secrets is False

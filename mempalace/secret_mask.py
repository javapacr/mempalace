"""Mask API keys and tokens in conversation text before it is filed (fork item D10).

Precision over recall: a pattern needs a vendor prefix, a PEM header, a
``Bearer`` keyword or a secret-named assignment. Bare high-entropy strings,
hashes and UUIDs are left alone. Every match becomes ``[REDACTED:<kind>]``.
"""

import re

# Not glued to a preceding word, but a JSON-escaped newline or tab is fine.
_START = r"(?:(?<![A-Za-z0-9_-])|(?<=\\[nrt]))"

_SEP = r"(?:\\[rn]|[\s>|])"
_PEM_TAG = r"[A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----"
_PEM = (
    rf"-----BEGIN {_PEM_TAG}"
    rf"(?={_SEP}*(?:[A-Za-z0-9+/=]{{16}}|Proc-Type:|Version:|Comment:))"
    # A whole block, else (cut off by truncation) the base64 lines that follow.
    rf"(?:(?:(?!-----)[\s\S]){{0,20000}}?-----END {_PEM_TAG}"
    rf"|(?:{_SEP}+[A-Za-z0-9+/=]{{16,}})+)"
)

_PATTERNS = tuple(
    (kind, re.compile(pattern))
    for kind, pattern in (
        ("private-key", _PEM),
        ("anthropic-key", _START + r"sk-ant-[A-Za-z0-9_-]{20,}"),
        (
            "api-key",
            _START
            + r"(?:sk-(?:(?:proj|svcacct|admin|or-v1)-[A-Za-z0-9_-]{20,}"
            + r"|[A-Za-z0-9]{20,}"
            # Other sk- keys with - or _ need mixed case and a digit.
            + r"|(?=[a-z0-9_-]*[A-Z])(?=[A-Z0-9_-]*[a-z])(?=[A-Za-z_-]*[0-9])"
            + r"[A-Za-z0-9_-]{20,})"
            + r"|[sr]k_live_[A-Za-z0-9]{20,})",
        ),
        (
            "github-token",
            _START + r"(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{22,})",
        ),
        ("aws-access-key", _START + r"(?:AKIA|ASIA)[A-Z0-9]{16}(?![A-Za-z0-9])"),
        ("slack-token", _START + r"(?:xox[abeoprs]|xapp)-[0-9][A-Za-z0-9-]{10,}"),
        ("slack-webhook", r"(?<=hooks\.slack\.com/services/)[A-Za-z0-9_/]{20,}"),
        (
            "google-key",
            _START + r"(?:AIza[A-Za-z0-9_-]{35}|ya29\.[A-Za-z0-9_-]{20,}"
            r"|GOCSPX-[A-Za-z0-9_-]{20,})",
        ),
        ("jwt", _START + r"eyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{8,}"),
        (
            "bearer-token",
            r"(?<=[Bb]earer )(?=[A-Za-z._~+/=-]*[0-9])[A-Za-z0-9._~+/=-]{16,}",
        ),
    )
)

# NAME=value / "name": "value". Upper-case env names may end in any *_KEY;
# otherwise the name must end in a word that only means a credential.
_ASSIGNMENT = re.compile(
    r"(?P<name>(?:(?i:api[_-]?key|secret[_-]?(?:access[_-]?)?key|access[_-]?key"
    r"|private[_-]?key|token|secret|password|passwd)|_KEY|\bKEY)"
    r"(?:\\?[\"'])?[ \t]*[:=][ \t]*(?:\\?[\"'])?)"
    r"(?P<value>[^\s\"'`\\,;<>(){}\[\]]{16,})(?![(\[{])"
)

_NOT_SECRET = re.compile(
    r"[$=<]"  # variable reference or comparison
    r"|~/|\./|/[a-z._-]+/"  # path
    r"|[a-z]+[a-z0-9]*(?:[_-][a-z0-9]+)+$"  # snake_case / kebab-case name
    r"|[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+$"  # attribute access
    r"|[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}$"  # UUID
)


def _mask_assignment(match: "re.Match[str]") -> str:
    value = match["value"]
    random_looking = (
        any(c.isdigit() for c in value)
        and any(c.isalpha() for c in value)
        and not _NOT_SECRET.match(value)
    )
    return match["name"] + "[REDACTED:secret]" if random_looking else match[0]


def mask_secrets(text: str) -> str:
    """Return ``text`` with recognised credentials replaced by markers."""
    for kind, pattern in _PATTERNS:
        text = pattern.sub(f"[REDACTED:{kind}]", text)
    return _ASSIGNMENT.sub(_mask_assignment, text)

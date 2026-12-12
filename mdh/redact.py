"""Secrets out of what mdh stores or hands from one model to the other (diffs, commands, tool summaries).

The signafAIde SDK has no public function for its secret check (only its tool wrappers), so this is a
pattern list. Files that hold credentials by their name are never shown at all, only "changed (contents
withheld)".
"""
import fnmatch
import os
import re

MASK = "[REDACTED]"

PATTERNS = [
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?(-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)", re.S),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{40,}"),
    re.compile(r"\bglpat-[A-Za-z0-9_\-]{20,}"),
    re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{20,}"),
    re.compile(r"\bsk-(?:proj-|svcacct-|admin-)?[A-Za-z0-9_\-]{20,}"),
    re.compile(r"\b(?:sk|rk|pk)_(?:live|test)_[A-Za-z0-9]{16,}"),
    re.compile(r"\bsfa_(?:live|test)_[A-Za-z0-9_\-]{16,}"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9\-]{10,}"),
    re.compile(r"\bAIza[0-9A-Za-z_\-]{35}"),
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}"),   # JWT
    re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/\-]{20,}=*"),
    re.compile(r"(?i)(://[^/\s:@]+:)[^@\s/]{3,}(@)"),                                       # user:pass@host
]
# key = value where the key names a secret: keep the key, mask the value
ASSIGN = re.compile(r"""(?ix)
    \b([A-Z0-9_.\-]*(?:api[_-]?key|secret|token|passw(?:or)?d|passwd|private[_-]?key|client[_-]?secret|
        access[_-]?key|auth)[A-Z0-9_]*)
    (\s*[:=]\s*|"\s*:\s*")
    (["']?)([^\s"'`,;]{6,})""")

SENSITIVE_NAMES = [".env", ".env.*", "*.env", "*.pem", "*.key", "*.p12", "*.pfx", "*.jks", "*.keystore",
                   "id_rsa*", "id_dsa*", "id_ecdsa*", "id_ed25519*", "id_*", "*.ppk", ".netrc", ".pgpass",
                   "credentials", "credentials.json", "*credentials*.json", "service-account*.json",
                   ".npmrc", ".pypirc", "*.secret", "*.secrets", "secrets.*", ".secrets*", "auth.json",
                   ".htpasswd", "*.kdbx", "token", "*.token"]


def is_sensitive(path):
    name = os.path.basename(str(path).rstrip("/"))
    return any(fnmatch.fnmatch(name, pat) for pat in SENSITIVE_NAMES)


def redact(text):
    if not text:
        return text
    out = str(text)
    for p in PATTERNS:
        if p.groups >= 2 and p.pattern.startswith("(?i)(://"):
            out = p.sub(lambda m: m.group(1) + MASK + m.group(2), out)
        elif p.pattern.startswith("(?i)\\b(bearer"):
            out = p.sub(lambda m: m.group(1) + " " + MASK, out)
        else:
            out = p.sub(MASK, out)
    out = ASSIGN.sub(lambda m: m.group(1) + m.group(2) + m.group(3) + (m.group(4) if m.group(4) == MASK else MASK), out)
    return out

"""Only append-only CREATE TABLE/INDEX changes qualify for an online-safe expansion.

Changing an existing definition, dropping data, or altering a dependency still needs
a dedicated migration. This validator does not claim arbitrary DDL is reversible.
"""

import re


def validate(previous, future):
    old = previous.rstrip()
    if not future.startswith(old):
        raise ValueError("Expansion must preserve every existing schema statement")
    statements = [
        part.strip() for part in future[len(old) :].split(";") if part.strip()
    ]
    if not statements:
        raise ValueError("Empty schema expansion")
    for statement in statements:
        if not re.fullmatch(
            r"CREATE (?:TABLE|INDEX) IF NOT EXISTS [a-z_][a-z_0-9]*\s*(?:ON\s+[a-z_][a-z_0-9]*\s*)?\([\s\S]+\)",
            statement,
            re.IGNORECASE,
        ):
            raise ValueError("Only new CREATE TABLE/INDEX statements are allowed")
    return len(statements)

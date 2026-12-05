"""Represent model output as PostgreSQL-compatible Unicode text."""
import re


_UNSTORABLE = re.compile(r"[\x00\ud800-\udfff]")


def storable_text(value: str) -> str:
    """Keep valid Unicode and literal escape sequences, marking invalid scalars."""
    return _UNSTORABLE.sub("\ufffd", value)


def storable_json(value):
    """Clean decoded strings, including characters introduced by JSON escapes."""
    if isinstance(value, str):
        return storable_text(value)
    if isinstance(value, list):
        return [storable_json(item) for item in value]
    if isinstance(value, dict):
        result = {storable_text(key): storable_json(item) for key, item in value.items()}
        if len(result) != len(value):
            raise ValueError("Model output contains ambiguous object keys")
        return result
    return value

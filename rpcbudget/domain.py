"""Common input and result conventions for this workbench."""
import re


class Invalid(ValueError):
    """Malformed input or an immutable identity conflict."""


def identity(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,119}", value):
        raise Invalid(f"invalid identifier: {value!r}")
    return value


def integer(value, name, minimum=0, maximum=10**12):
    if type(value) is not int or not minimum <= value <= maximum:
        raise Invalid(f"{name} must be an integer in [{minimum}, {maximum}]")
    return value


def boolean(value, name):
    if type(value) is not bool:
        raise Invalid(f"{name} must be boolean")
    return value


def pick(value, name, choices):
    if value not in choices:
        raise Invalid(f"{name} must be one of {choices}")
    return value


def object_list(value, name, limit=128):
    if not isinstance(value, list) or not 1 <= len(value) <= limit:
        raise Invalid(f"{name} must have between 1 and {limit} entries")
    if not all(isinstance(x, dict) for x in value):
        raise Invalid(f"{name} requires objects")
    return value


def row(db, sql, *parameters):
    return db.execute(sql, parameters).fetchone()


def result(status, **details):
    return {"status": status, **details}

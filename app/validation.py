import itertools
from typing import Any

from jsonschema import Draft202012Validator
from referencing import Registry

MAX_PROBLEMS = 20
MAX_PROBLEM_LENGTH = 200


def _shorten(text: str) -> str:
    return text if len(text) <= MAX_PROBLEM_LENGTH else text[: MAX_PROBLEM_LENGTH - 3] + "..."


def find_schema_problems(schema: dict[str, Any], value: Any) -> list[dict[str, str]]:
    # An empty registry means a "$ref" to a URL is never fetched from the network.
    validator = Draft202012Validator(schema, registry=Registry())
    problems: dict[tuple[str, str], None] = {}
    for error in itertools.islice(validator.iter_errors(value), MAX_PROBLEMS):
        parts = [str(part) for part in error.absolute_path]
        if error.validator == "required" and isinstance(error.instance, dict):
            for name in error.validator_value:
                if name not in error.instance:
                    problems[(".".join([*parts, name]), "is required")] = None
        else:
            problems[(".".join(parts) or "(input)", _shorten(error.message))] = None
    return [{"path": path, "problem": problem} for path, problem in problems]

"""Load the private collection scope and build the search filter."""

import json
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path

DEFAULT_SCOPE_CONFIG = Path.home() / ".config" / "grad_student" / "scope.toml"
STRING = r'"(?:\\.|[^"\\\n])*"'
COMMENT_OR_STRING = re.compile(rf"{STRING}|#[^\n]*")
SETTINGS = re.compile(
    rf"\s*(?:(exclude_collections)\s*=\s*(\[\s*(?:{STRING}\s*(?:,\s*{STRING}\s*)*,?\s*)?\])"
    rf"|(include_unfiled)\s*=\s*(true|false))[^\S\n]*(?:\n|$)"
)


def parse_scope(text):
    """Read the two supported TOML settings using double-quoted strings."""
    text = COMMENT_OR_STRING.sub(
        lambda match: "" if match.group().startswith("#") else match.group(), text
    ).strip()
    values = {}
    while text:
        match = SETTINGS.match(text)
        if not match:
            raise ValueError("Invalid scope.toml. See scope.example.toml for the supported format.")
        list_key, array, bool_key, boolean = match.groups()
        key = list_key or bool_key
        if key in values:
            raise ValueError("Duplicate setting in scope.toml.")
        if list_key:
            try:
                values[key] = tuple(json.loads(word) for word in re.findall(STRING, array))
            except ValueError:
                raise ValueError("Invalid collection string in scope.toml.") from None
        else:
            values[key] = boolean == "true"
        text = text[match.end():].strip()
    return Scope(**values)


def load_scope(path=None):
    try:
        return parse_scope((path or DEFAULT_SCOPE_CONFIG).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return Scope()


def prefix_predicate(prefixes):
    conditions, params = [], []
    for prefix in prefixes:
        prefix = unicodedata.normalize("NFC", prefix.rstrip("/"))
        if not prefix:
            raise ValueError("Collection prefixes must be nonempty.")
        conditions.append("(c.collection_path = ? OR instr(c.collection_path, ?) = 1)")
        params.extend((prefix, prefix + "/"))
    return " OR ".join(conditions), params


@dataclass(frozen=True)
class Scope:
    exclude_collections: tuple = ()
    include_unfiled: bool = True

    def predicate(self, collections=()):
        """Return a predicate over paper alias p and its bound parameters."""
        allowed, argv = prefix_predicate(collections)
        excluded, exclude_args = prefix_predicate(self.exclude_collections)
        if not allowed and not excluded and self.include_unfiled:
            return "1", []
        where = "c.paper_id = p.paper_id"
        if allowed:
            where += f" AND ({allowed})"
        if excluded:
            where += f" AND NOT ({excluded})"
            argv.extend(exclude_args)
        predicate = f"EXISTS (SELECT 1 FROM paper_collections c WHERE {where})"
        if self.include_unfiled and not allowed:
            predicate += (
                " OR NOT EXISTS (SELECT 1 FROM paper_collections c WHERE c.paper_id = p.paper_id)"
            )
        return f"({predicate})", argv

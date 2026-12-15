"""YAML loading that follows YAML 1.2 boolean rules (true/false only).

PyYAML implements YAML 1.1, where yes/no/on/off are booleans too — which
collides with species names like "no". Every YAML the harness reads for the
driver, and every command-line override value it parses, goes through this
loader so the two agree.
"""

from __future__ import annotations

import re

import yaml
from pydantic import ConfigDict, Field

from models.base import StrictModel


class StrictYamlConventions(StrictModel):
    """Which YAML booleans the strict loader accepts."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    bool_tag: str = Field(
        "tag:yaml.org,2002:bool",
        description="YAML's boolean tag",
    )
    bool_re: re.Pattern[str] = Field(
        re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$"),
        description=(
            "The only spellings read as booleans: true and false, in three cases "
            "(never yes, no, on, off)"
        ),
    )


STRICT_YAML_CONVENTIONS = StrictYamlConventions()


class StrictBoolLoader(yaml.SafeLoader):
    """SafeLoader with the YAML 1.1 bool resolver replaced by a 1.2 one."""


# A fresh copy of the parent's resolver map with the bool tag removed, then
# the YAML-1.2-compatible resolver (true/false only) added back.
StrictBoolLoader.yaml_implicit_resolvers = {
    ch: [
        (tag, regexp)
        for tag, regexp in resolvers
        if tag != STRICT_YAML_CONVENTIONS.bool_tag
    ]
    for ch, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}
StrictBoolLoader.add_implicit_resolver(
    STRICT_YAML_CONVENTIONS.bool_tag, STRICT_YAML_CONVENTIONS.bool_re, list("tTfF")
)


def load_yaml(text: str) -> object:
    """Parse YAML text with 1.2 booleans; scalars come back as Python
    scalars (int, float, bool, None, str), documents as dicts/lists."""
    return yaml.load(text, Loader=StrictBoolLoader)

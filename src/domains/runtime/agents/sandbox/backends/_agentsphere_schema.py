"""AgentSphere-only form schema.

The shared ``api.FormSchema`` model stays untouched (other backends keep using
it); AgentSphere needs i18n keys on top of the same JSON shape, so it carries
its own small schema objects and ``to_dict``.  This is the subclass-style
extension point: no new fields are added to the generic dataclasses.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class FormField:
    name: str
    type: str
    label: str = ""
    label_key: str = ""
    help_key: str = ""
    placeholder_key: str = ""
    help: str = ""
    default: Any = ""
    required: bool = False
    placeholder: str = ""
    options: list[dict] = field(default_factory=list)


@dataclass
class FormGroup:
    title: str = ""
    title_key: str = ""
    fields: list[FormField] = field(default_factory=list)
    show_when: str = ""


@dataclass
class FormSchema:
    groups: list[FormGroup] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "groups": [
                {
                    "title": g.title,
                    "title_key": g.title_key,
                    "show_when": g.show_when,
                    "fields": [
                        {
                            "name": f.name,
                            "type": f.type,
                            "label": f.label,
                            "label_key": f.label_key,
                            "help_key": f.help_key,
                            "placeholder_key": f.placeholder_key,
                            "help": f.help,
                            "default": f.default,
                            "required": f.required,
                            "placeholder": f.placeholder,
                            "options": f.options,
                        }
                        for f in g.fields
                    ],
                }
                for g in self.groups
            ]
        }

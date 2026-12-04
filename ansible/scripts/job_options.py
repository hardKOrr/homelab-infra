"""Encode lab-run job arguments as an Ansible mapping of literal strings."""

import re
import sys

import yaml

from test_plugins.instance_name import valid_instance_name


def encode_options(arguments):
    options = {}
    for kind, name, value in zip(*[iter(arguments)] * 3, strict=True):
        if not re.fullmatch(r"[a-z][a-z0-9_]*", name) or name in options:
            raise ValueError(f"Invalid or duplicate job variable name: {name!r}")
        if kind == "--instance-option" and not valid_instance_name(value):
            raise ValueError(
                f"Invalid instance name for {name}. Use a letter or digit first, "
                "then letters, digits, dots, underscores or hyphens."
            )
        options[name] = value

    # Inline --extra-vars beginning with '{' is parsed as YAML by Ansible.
    # Tag each quoted scalar so Ansible never templates it, even on reuse.
    return yaml.serialize(
        yaml.MappingNode(
            "tag:yaml.org,2002:map",
            [
                (yaml.ScalarNode("tag:yaml.org,2002:str", name),
                 yaml.ScalarNode("!unsafe", value, style='"'))
                for name, value in options.items()
            ],
            flow_style=True,
        )
    )


if __name__ == "__main__":
    try:
        sys.stdout.write(encode_options(sys.argv[1:]))
    except ValueError as error:
        sys.exit(f"[lab-run] ERROR: {error}")

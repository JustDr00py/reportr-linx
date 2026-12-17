"""reportr must never write to a device (writing the LINX trend `Purge` tag erases its log)."""
import ast
from pathlib import Path

import reportr

FORBIDDEN = {"write_value", "write_attribute", "write_attributes", "set_value", "set_attribute",
             "write_params", "add_nodes", "delete_nodes", "call_method"}


def test_no_opcua_write_calls_anywhere():
    offenders = []
    for path in Path(reportr.__file__).parent.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(), str(path))):
            if isinstance(node, ast.Attribute) and node.attr in FORBIDDEN:
                offenders.append(f"{path.name}:{node.lineno} {node.attr}")
    assert offenders == []

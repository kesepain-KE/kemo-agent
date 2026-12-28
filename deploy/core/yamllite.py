"""Strict mapping/list YAML subset. No implicit dates, tags, anchors or objects.

Comments are preserved when unchanged; a changed original is retained in the
transaction. Merged configuration is written as a block YAML mapping.
"""
from __future__ import annotations

import json
import re
from .common import DeployError


def loads(text: str) -> dict:
    if text.lstrip().startswith('{'):
        def pairs(items):
            out = {}
            for key, value in items:
                if key in out:
                    raise DeployError(f"Duplicate key: {key}")
                out[key] = value
            return out
        try:
            result = json.loads(text, object_pairs_hook=pairs)
        except ValueError as exc:
            raise DeployError(f"Invalid JSON/YAML: {exc}") from exc
        if not isinstance(result, dict):
            raise DeployError('Configuration must be a mapping')
        return result

    lines = []
    for number, raw in enumerate(text.splitlines(), 1):
        if '\t' in raw:
            raise DeployError(f"YAML line {number}: tabs are not supported")
        quote = None
        escaped = False
        end = len(raw)
        for index, char in enumerate(raw):
            if quote:
                if char == quote and not escaped:
                    quote = None
                escaped = char == '\\' and not escaped and quote == '"'
            elif char in ('"', "'"):
                quote = char
            elif char == '#' and (index == 0 or raw[index - 1].isspace()):
                end = index
                break
        line = raw[:end].rstrip()
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip(' '))
        if indent % 2:
            raise DeployError(f"YAML line {number}: indentation must use two spaces")
        lines.append((indent, line.strip(), number))

    def scalar(value, number):
        if value.startswith('"'):
            try:
                parsed = json.loads(value)
                if not isinstance(parsed, str):
                    raise ValueError('expected string')
                return parsed
            except ValueError as exc:
                raise DeployError(f"YAML line {number}: invalid quoted string") from exc
        if value.startswith("'"):
            if len(value) < 2 or not value.endswith("'"):
                raise DeployError(f"YAML line {number}: unclosed string")
            return value[1:-1].replace("''", "'")
        if value in ('true', 'false', 'null'):
            return {'true': True, 'false': False, 'null': None}[value]
        if re.fullmatch(r'-?(0|[1-9]\d*)', value):
            return int(value)
        if re.fullmatch(r'-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?', value):
            return float(value)
        if value in ('[]', '{}'):
            return json.loads(value)
        if value.startswith(('[', '{')):
            try:
                return json.loads(value)
            except ValueError as exc:
                raise DeployError(f"YAML line {number}: invalid flow collection") from exc
        if not value or value[0] in '&*!|>{[' or ': ' in value:
            raise DeployError(f"YAML line {number}: unsupported scalar {value!r}")
        return value

    key_pattern = re.compile(
        r'("(?:\\.|[^"\\])*"|\x27[^\x27]*\x27|[^:]+):(?:\s+(.*))?'
    )

    def key_line(value, number):
        match = key_pattern.fullmatch(value)
        if not match:
            raise DeployError(f"YAML line {number}: expected key: value")
        key = scalar(match[1].strip(), number)
        if not isinstance(key, str):
            raise DeployError(f"YAML line {number}: invalid key {key!r}")
        return key, match[2]

    def value_block(index, parent_indent, key, number, result):
        """Read the nested value of a key whose inline value is absent."""
        if index < len(lines) and lines[index][0] > parent_indent:
            result[key], index = block(index, lines[index][0])
        elif (
            index < len(lines)
            and lines[index][0] == parent_indent
            and (lines[index][1].startswith('- ') or lines[index][1] == '-')
        ):
            result[key], index = sequence(index, parent_indent)
        else:
            raise DeployError(f"YAML line {number}: missing nested value")
        return index

    def mapping(index, indent, *, initial=None):
        result = dict(initial or {})
        while index < len(lines):
            depth, value, number = lines[index]
            if depth < indent:
                break
            if depth > indent:
                raise DeployError(f"YAML line {number}: unexpected indentation")
            if value.startswith('- ') or value == '-':
                if not result:
                    raise DeployError(f"YAML line {number}: mixed mapping/list")
                break
            key, rest = key_line(value, number)
            if key in result:
                raise DeployError(f"YAML line {number}: invalid/duplicate key {key!r}")
            index += 1
            if rest is not None:
                result[key] = scalar(rest, number)
            else:
                index = value_block(index, indent, key, number, result)
        return result, index

    def sequence(index, indent):
        result = []
        while index < len(lines):
            depth, value, number = lines[index]
            if depth < indent:
                break
            if depth > indent:
                raise DeployError(f"YAML line {number}: unexpected indentation")
            if not (value.startswith('- ') or value == '-'):
                break
            content = value[2:].strip() if value.startswith('- ') else ''
            index += 1
            if not content:
                if index < len(lines) and lines[index][0] > indent:
                    item, index = block(index, lines[index][0])
                    result.append(item)
                else:
                    result.append(None)
                continue
            if content[0] in ('"', "'", '{', '['):
                result.append(scalar(content, number))
                continue
            try:
                key, rest = key_line(content, number)
            except DeployError:
                result.append(scalar(content, number))
                continue
            item: dict = {}
            if rest is not None:
                item[key] = scalar(rest, number)
            else:
                index = value_block(index, indent + 2, key, number, item)
            if index < len(lines) and lines[index][0] == indent + 2 and not (
                lines[index][1].startswith('- ') or lines[index][1] == '-'
            ):
                extra, index = mapping(index, indent + 2, initial=item)
                item = extra
            result.append(item)
        return result, index

    def block(index, indent):
        if lines[index][1].startswith('- ') or lines[index][1] == '-':
            return sequence(index, indent)
        return mapping(index, indent)

    if not lines or lines[0][0] != 0:
        raise DeployError('YAML line 1: expected root mapping')
    result, _ = block(0, 0)
    if not isinstance(result, dict):
        raise DeployError('Configuration must be a mapping')
    return result


def dumps(value: dict) -> str:
    """Write the deploy mapping subset without a third-party dependency."""
    def mapping(current, indent):
        lines = []
        for key, item in current.items():
            prefix = ' ' * indent + json.dumps(str(key), ensure_ascii=False) + ':'
            if isinstance(item, dict) and item:
                lines.append(prefix)
                lines.extend(mapping(item, indent + 2))
            else:
                lines.append(prefix + ' ' + json.dumps(item, ensure_ascii=False, allow_nan=False))
        return lines
    return '\n'.join(mapping(value, 0)) + '\n'

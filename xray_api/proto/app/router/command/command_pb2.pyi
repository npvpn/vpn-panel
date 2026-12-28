"""Typed surface used by the panel for the generated Xray routing messages."""

from typing import Protocol

class _TypedMessage(Protocol):
    type: str
    value: bytes

class AddRuleRequest:
    config: _TypedMessage
    shouldAppend: bool
    def __init__(self, *, config: _TypedMessage, shouldAppend: bool = ...) -> None: ...
    def SerializeToString(self) -> bytes: ...
    def ByteSize(self) -> int: ...

class RemoveRuleRequest:
    ruleTag: str
    def __init__(self, *, ruleTag: str) -> None: ...
    def SerializeToString(self) -> bytes: ...

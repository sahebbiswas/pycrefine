"""Code-object helpers shared by the loader and the decompilers (``ForeignCode`` for foreign-version .pyc files)."""
import types
from typing import Any, Dict


class ForeignCode:
    """
    A code object read from a .pyc of a different Python version.

    The host interpreter cannot build a real ``types.CodeType`` from another
    version's bytecode, so the parsed fields are kept as plain ``co_*``
    attributes. The decompilers only read those attributes.
    """

    co_name: str

    def __init__(self, **fields: Any):
        self.__dict__.update(fields)

    def __repr__(self) -> str:
        return f"<ForeignCode {self.co_name!r}>"


class FrozenDict(Dict[Any, Any]):
    """
    A ``frozendict`` constant read from another Python version's marshal data.

    Only 3.15 has the builtin, so a host without it cannot build the real
    thing; this dict subclass carries the same items, hashes like the real
    ``frozendict`` (so it can sit in a frozenset constant), and reprs the way
    the reconstructed source must spell it.
    """

    def __hash__(self) -> int:  # type: ignore[override]  # dict is unhashable; frozendict is not
        return hash(frozenset(self.items()))

    def __repr__(self) -> str:
        return f"frozendict({dict.__repr__(self)})"


def _is_code(obj: Any) -> bool:
    """True for a host code object or one parsed from another Python version."""
    return isinstance(obj, (types.CodeType, ForeignCode))

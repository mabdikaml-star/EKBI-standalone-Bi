from __future__ import annotations

from decimal import localcontext
from functools import wraps
from typing import Any, Callable, TypeVar

F = TypeVar("F", bound=Callable[..., Any])


def decimal_precision(function: F) -> F:
    """Run deterministic engine work at high Decimal precision without rounding intermediates."""
    @wraps(function)
    def wrapped(*args: Any, **kwargs: Any) -> Any:
        with localcontext() as context:
            context.prec = 1000
            return function(*args, **kwargs)
    return wrapped  # type: ignore[return-value]

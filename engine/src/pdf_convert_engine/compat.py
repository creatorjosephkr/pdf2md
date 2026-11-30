"""Runtime compatibility shims for older PyTorch (e.g. 2.2.2 on Intel Mac) on Python 3.12+."""

from __future__ import annotations

import os
import sys
from typing import Any, Callable


def _parse_torch_major_minor(version_str: str) -> tuple[int, int]:
    base = version_str.split("+", 1)[0].split("-", 1)[0]
    parts = base.split(".")
    try:
        return int(parts[0]), int(parts[1])
    except (IndexError, ValueError):
        return (99, 0)


def apply_torch_python312_compat() -> None:
    """Disable TorchDynamo / torch.compile safely when PyTorch < 2.4 runs on Python 3.12+."""
    os.environ.setdefault("PYTORCH_ENABLE_MPS_FALLBACK", "1")
    if sys.version_info < (3, 12):
        return

    try:
        import torch
    except Exception:
        return

    if _parse_torch_major_minor(getattr(torch, "__version__", "0.0")) >= (2, 4):
        return

    os.environ.setdefault("TORCH_COMPILE_DISABLE", "1")
    os.environ.setdefault("TORCHDYNAMO_DISABLE", "1")

    def _noop_decorator(fn: Callable[..., Any] | None = None, *_args: Any, **_kwargs: Any) -> Any:
        if fn is not None and callable(fn):
            return fn

        def _inner(target: Callable[..., Any]) -> Callable[..., Any]:
            return target

        return _inner

    def _safe_wrap(orig_fn: Any) -> Any:
        if not callable(orig_fn):
            return orig_fn

        def _wrapped(*args: Any, **kwargs: Any) -> Any:
            try:
                return orig_fn(*args, **kwargs)
            except RuntimeError as exc:
                if "Dynamo is not supported" in str(exc):
                    return _noop_decorator(*args, **kwargs)
                raise

        return _wrapped

    torch.compile = _noop_decorator  # type: ignore[assignment]

    compiler = getattr(torch, "compiler", None)
    if compiler is not None:
        for attr in ("disable", "allow_in_graph"):
            if hasattr(compiler, attr):
                setattr(compiler, attr, _safe_wrap(getattr(compiler, attr)))

    dynamo = getattr(torch, "_dynamo", None)
    if dynamo is not None:
        for attr in ("disable", "allow_in_graph", "optimize"):
            if hasattr(dynamo, attr):
                setattr(dynamo, attr, _safe_wrap(getattr(dynamo, attr)))
        if not hasattr(dynamo, "mark_static_address"):
            dynamo.mark_static_address = lambda *_args, **_kwargs: None  # type: ignore[attr-defined]
        else:
            orig_mark = dynamo.mark_static_address

            def _safe_mark(*args: Any, **kwargs: Any) -> Any:
                try:
                    return orig_mark(*args, **kwargs)
                except RuntimeError as exc:
                    if "Dynamo is not supported" in str(exc):
                        return None
                    raise

            dynamo.mark_static_address = _safe_mark  # type: ignore[attr-defined]

"""Tests for PyTorch < 2.4 + Python 3.12+ TorchDynamo compatibility shim."""

from __future__ import annotations

import types
import sys

from pdf_convert_engine import compat


def test_apply_torch_python312_compat_patches_old_torch(monkeypatch) -> None:
    def _boom(*_args, **_kwargs):
        raise RuntimeError("Dynamo is not supported on Python 3.12+")

    fake_dynamo = types.SimpleNamespace(
        disable=_boom,
        allow_in_graph=_boom,
        optimize=_boom,
    )
    fake_compiler = types.SimpleNamespace(
        disable=_boom,
        allow_in_graph=_boom,
    )
    fake_torch = types.SimpleNamespace(
        __version__="2.2.2",
        compile=_boom,
        compiler=fake_compiler,
        _dynamo=fake_dynamo,
    )

    monkeypatch.setitem(sys.modules, "torch", fake_torch)
    compat.apply_torch_python312_compat()

    def sample(x: int) -> int:
        return x + 1

    assert fake_torch.compile(sample)(2) == 3
    assert fake_torch.compile()(sample)(2) == 3
    assert fake_torch.compiler.disable(sample)(2) == 3
    assert fake_torch.compiler.allow_in_graph(sample)(2) == 3
    assert fake_torch._dynamo.disable(sample)(2) == 3
    assert fake_torch._dynamo.mark_static_address(object()) is None


def test_apply_torch_python312_compat_skips_modern_torch(monkeypatch) -> None:
    sentinel = object()
    fake_torch = types.SimpleNamespace(__version__="2.15.0", compile=sentinel)
    monkeypatch.setitem(sys.modules, "torch", fake_torch)

    compat.apply_torch_python312_compat()
    assert fake_torch.compile is sentinel

"""trimtok package root: lazy front door for the plugin module.

`import trimtok` used to pull 20 modules (core, context_engine, ccr, dedup,
pruners, signals, report ...): 171 ms in-process, and every
`from trimtok import ccr` in the AGY read gate paid it again. Attribute access
now resolves on first use (PEP 562): a submodule imports itself, everything
else comes from `trimtok._plugin`.
"""

from __future__ import annotations

import importlib

from ._version import VERSION

__version__ = VERSION

_SUBMODULES = frozenset({
    "ccr", "context_engine", "core", "cost", "dedup", "dedup_file_lane",
    "delta", "exec_lane", "filters", "guard", "handoff", "json_envelope",
    "lanes", "policy", "pruners", "report", "signal_renderer", "signals",
    "spill", "strategies", "toon_codec", "trimtok_fast",
})


def _load_plugin():
    """Import the plugin module once and keep it in globals().

    The import system sets `trimtok._plugin` to the module object on the first
    import, so the loader must not be called `_plugin` (name collision).
    """
    mod = globals().get("_PLUGIN_MOD")
    if mod is None:
        mod = importlib.import_module("._plugin", __name__)
        globals()["_PLUGIN_MOD"] = mod
    return mod


def __getattr__(name: str):
    if name == "_plugin":
        return _load_plugin()
    if name in _SUBMODULES:
        return importlib.import_module(f".{name}", __name__)
    if name.startswith("__") and name.endswith("__"):
        raise AttributeError(name)
    return getattr(_load_plugin(), name)


def __dir__():
    return sorted(set(globals()) | set(dir(_load_plugin())))

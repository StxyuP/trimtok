"""The package root is lazy (PEP 562): importing it must not pull the pipeline.

`import trimtok` used to pull 20 modules (171 ms in-process); every
`from trimtok import ccr` in the AGY read gate paid that again.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _run(code: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-c", code], cwd=str(ROOT), capture_output=True, text=True, timeout=120)


def test_import_package_pulls_only_version() -> None:
    p = _run(
        "import sys, trimtok\n"
        "from trimtok._version import VERSION\n"
        "assert trimtok.__version__ == VERSION and VERSION, trimtok.__version__\n"
        "heavy = [m for m in sys.modules if m.startswith('trimtok.') and m != 'trimtok._version']\n"
        "assert not heavy, heavy\n"
    )
    assert p.returncode == 0, p.stderr


def test_from_trimtok_import_ccr_does_not_load_the_pipeline() -> None:
    p = _run(
        "import sys\n"
        "from trimtok import ccr\n"
        "assert callable(ccr.put)\n"
        "bad = [m for m in sys.modules if m in ('trimtok.core', 'trimtok._plugin', 'trimtok.context_engine', 'trimtok.dedup')]\n"
        "assert not bad, bad\n"
    )
    assert p.returncode == 0, p.stderr


def test_plugin_attributes_resolve_lazily() -> None:
    p = _run(
        "import sys, trimtok\n"
        "f = trimtok.compress_tool_result\n"
        "assert callable(f)\n"
        "assert 'trimtok._plugin' in sys.modules and 'trimtok.core' in sys.modules\n"
        "assert 'register' in dir(trimtok)\n"
    )
    assert p.returncode == 0, p.stderr


def test_v6_submodules_resolve_lazily_without_plugin() -> None:
    p = _run(
        "import sys, trimtok\n"
        "for name in ('delta', 'exec_lane', 'json_envelope', 'signal_renderer', 'spill', 'strategies'):\n"
        "    mod = getattr(trimtok, name)\n"
        "    assert mod.__name__ == f'trimtok.{name}', mod.__name__\n"
        "assert 'trimtok._plugin' not in sys.modules, 'eager _plugin import'\n"
    )
    assert p.returncode == 0, p.stderr

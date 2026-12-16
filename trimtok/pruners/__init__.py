"""trimtok pruners: diff, traceback, search, skeleton, fold, listing and test-runner pruning.

One concern per submodule; this facade re-exports the public API so
`from trimtok.pruners import ...` keeps working after the split.
"""

from __future__ import annotations

from .diff import prune_unified_diff
from .traceback import prune_js_traceback, prune_python_traceback, prune_traceback
from .search import group_search_hits, looks_search_shaped
from .skeleton import skeletonize_code, smart_skeletonize_code
from .fold import fold_sections, fold_text_structure
from .listing import group_directory_siblings
from .test_runner import prune_test_runner

__all__ = [
    "fold_sections",
    "fold_text_structure",
    "group_directory_siblings",
    "group_search_hits",
    "looks_search_shaped",
    "prune_js_traceback",
    "prune_python_traceback",
    "prune_test_runner",
    "prune_traceback",
    "prune_unified_diff",
    "skeletonize_code",
    "smart_skeletonize_code",
]

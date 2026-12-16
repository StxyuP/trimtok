"""Directory listing grouping: collapse sibling entries that share a prefix.

trimtok-guard:emit — this module builds stub templates, so markers in it are
output, not corruption.
"""

from __future__ import annotations


def group_directory_siblings(lines: list[str], threshold: int = 5) -> list[str]:
    """Collapse sibling files that share a directory into one grouped anchor.

    A directory holding at least ``threshold`` entries is replaced by a single
    ``dir (N files modified) [tt:grouped]`` line at its first entry; every other
    line passes through unchanged. Returns the input list when no directory
    reaches the threshold.
    """
    parsed = []
    dir_counts: dict[str, int] = {}
    for l in lines:
        parts = l.strip().split()
        if len(parts) >= 2 and "/" in parts[-1]:
            pfx = l[:l.rfind(parts[-1])]
            fpath = parts[-1]
            pdir = fpath[:fpath.rfind("/") + 1]
            parsed.append((pfx, pdir, fpath, l))
            dir_counts[pdir] = dir_counts.get(pdir, 0) + 1
        else:
            parsed.append(("", "", "", l))

    if not any(c >= threshold for c in dir_counts.values()):
        return lines

    emitted_dirs = set()
    result = []
    for pfx, pdir, fpath, orig in parsed:
        if pdir and dir_counts.get(pdir, 0) >= threshold:
            if pdir not in emitted_dirs:
                emitted_dirs.add(pdir)
                result.append(f"{pfx}{pdir} ({dir_counts[pdir]} files modified) [tt:grouped]")
        else:
            result.append(orig)
    return result

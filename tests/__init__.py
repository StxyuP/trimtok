import os
import pathlib
import tempfile

# Global test-suite isolation: direct unittest discovery never writes to production ~/.trimtok
# Pin tempfile to the system temp dir when it is writable: a venv launched from
# the repo root otherwise resolves gettempdir() to the repo root and litters it.
# When the system temp dir is not writable (sandboxed runners), keep the
# interpreter default rather than failing collection outright.
_REPO_ROOT = str(pathlib.Path(__file__).resolve().parent.parent)
if tempfile.gettempdir() == _REPO_ROOT:
    _candidate = os.environ.get("TEMP") or str(pathlib.Path(os.environ.get("LOCALAPPDATA", "")) / "Temp")
    try:
        _probe = tempfile.mkdtemp(prefix="trimtok-tmp-check-", dir=_candidate)
    except OSError:
        pass
    else:
        tempfile.tempdir = _candidate
        try:
            pathlib.Path(_probe).rmdir()
        except OSError:
            pass
# One data directory (~/.trimtok): point HOME at a throwaway dir for the suite
# so tests never read or write the real ~/.trimtok.
_TEST_HOME = tempfile.mkdtemp(prefix="trimtok-test-home-")
os.environ["HOME"] = _TEST_HOME
os.environ["USERPROFILE"] = _TEST_HOME

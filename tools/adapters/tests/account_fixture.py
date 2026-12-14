"""Use one disposable home for both account lookups and their child interpreters."""

from contextlib import contextmanager, ExitStack
import os
from pathlib import Path
import tempfile
from unittest.mock import patch

from relay_engine import account_paths


def use_account(case, home):
    case.enterContext(disposable_account(home))


@contextmanager
def disposable_account(home):
    with ExitStack() as stack:
        _bind(stack, Path(home).resolve())
        yield


def _bind(stack, home):
    site = Path(stack.enter_context(tempfile.TemporaryDirectory()))
    (site / "sitecustomize.py").write_text(
        "import os\n"
        "try:\n"
        "    from relay_engine import account_paths\n"
        f"    account_paths.account_home = lambda: {str(home)!r}\n"
        "except BaseException:\n"
        "    os._exit(92)\n"
    )
    paths = [str(site), str(Path(__file__).resolve().parents[2])]
    if os.environ.get("PYTHONPATH"):
        paths.append(os.environ["PYTHONPATH"])
    stack.enter_context(patch.dict(os.environ, HOME=str(home), PYTHONPATH=os.pathsep.join(paths)))
    stack.enter_context(patch.object(account_paths, "account_home", return_value=str(home)))

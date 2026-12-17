"""Pytest subprocess; all output from here is untrusted."""
import argparse
import json
import os
from pathlib import Path
import random
import sys

p = argparse.ArgumentParser()
for key in ("tree","layout","packages","result","config","seed","files"):
    p.add_argument(key)
a = p.parse_args()
tree = Path(a.tree).resolve()
source = (tree / a.layout).resolve()
packages = json.loads(a.packages)
seed = int(a.seed)
# Load the runner before exposing the project's import roots.
import pytest
random.seed(seed)
sys.dont_write_bytecode = True
sys.path.insert(0, str(source))
tests = {}
ids = set()
problems = []

AMBIGUOUS = (AttributeError, NameError, TypeError, ImportError)

def ambiguous(exc):
    if isinstance(exc, AMBIGUOUS):
        return True
    if isinstance(exc, BaseExceptionGroup):
        return any(ambiguous(child) for child in exc.exceptions)
    return False

class Probe:
    def pytest_collection_finish(self, session):
        ids.update(item.nodeid for item in session.items)

    def pytest_collectreport(self, report):
        if report.failed:
            problems.append("collection: " + str(report.longrepr)[:800])

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_makereport(self, item, call):
        report = (yield).get_result()
        kind = type(call.excinfo.value).__name__ if call.excinfo else ""
        if report.when != "call" and report.failed:
            problems.append(f"{report.when}: {item.nodeid}: {str(report.longrepr)[:500]}")
        if report.skipped or hasattr(report, "wasxfail"):
            state = "skip"
        elif report.failed:
            exc = call.excinfo.value if call.excinfo else None
            if report.when != "call" or exc is None:
                state = "error"
            elif ambiguous(exc):
                state = "api-error"
            else:
                state = "failure"
        elif report.when == "call":
            state = "pass"
        else:
            return
        tests[item.nodeid] = {"state": state, "exception_type": kind,
                              "detail": str(report.longrepr or "")[:750]}

def inside(loc):
    return Path(loc).resolve().is_relative_to(source)

def provenance():
    for package in packages:
        module = sys.modules.get(package)
        if module is None:
            return f"configured source package not exercised: {package}"
        for name, mod in tuple(sys.modules.items()):
            if name != package and not name.startswith(package + "."):
                continue
            if mod is None:
                continue
            filename = getattr(mod, "__file__", None)
            locs = list(getattr(mod, "__path__", []))
            if (not filename and not locs) or (filename and not inside(filename)) or any(not inside(x) for x in locs):
                return f"import provenance: {name} did not load from this run's source tree"

status = int(pytest.main(["-c", a.config, "--rootdir",str(tree), "--import-mode=importlib",
    "--confcutdir",str(tree), "-p","no:cacheprovider","--tb=short","-q", *json.loads(a.files)], plugins=[Probe()]))
if status not in (0, 1):
    problems.append(f"pytest exit {status}")
if set(tests) != ids or not ids:
    problems.append("missing collected test observations")
if bad := provenance():
    problems.append(bad)
Path(a.result).write_text(json.dumps({"tests":tests, "problem":"; ".join(problems)[:1300]}),encoding="utf-8")

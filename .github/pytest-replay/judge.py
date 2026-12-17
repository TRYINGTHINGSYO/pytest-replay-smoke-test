"""Pure, fail-closed comparison. Reports are observations, not attestations."""
MAX_BYTES = 2_000_000
REPEATS = 3
STATES = {"pass", "failure", "api-error", "error", "skip"}

def validated(doc, plan, side):
    if not isinstance(doc, dict) or any(doc.get(k) != plan[k] for k in ("base", "head")):
        return None, "missing report or commit mismatch"
    if doc.get("side") != side:
        return None, "wrong side"
    if doc.get("problem"):
        return None, str(doc["problem"])[:500]
    runs = doc.get("runs")
    if not isinstance(runs, list) or len(runs) != REPEATS:
        return None, "expected three runs"
    for run in runs:
        if not isinstance(run, dict) or run.get("problem") or not isinstance(run.get("tests"), dict):
            return None, str(run.get("problem") if isinstance(run, dict) else "invalid run")[:500]
        tests = run["tests"]
        if not tests or len(tests) > 500 or any(
            not isinstance(k, str) or len(k) > 1000 or not isinstance(v, dict)
            or not isinstance(v.get("state"), str) or v["state"] not in STATES
            or not isinstance(v.get("detail", ""), str)
            or not isinstance(v.get("exception_type", ""), str)
            or len(v.get("exception_type", "")) > 160
            or (v["state"] in {"failure","api-error"} and not v.get("exception_type"))
            for k, v in tests.items()
        ):
            return None, "invalid or empty test results"
    return [run["tests"] for run in runs], None

def compare(plan, before, after):
    if plan.get("problem"):
        return "INCONCLUSIVE", [], [plan["problem"]]
    if not plan["files"]:
        return "NO TESTS TO VERIFY", [], []
    a, ae = validated(before, plan, "before")
    b, be = validated(after, plan, "after")
    if ae or be:
        return "INCONCLUSIVE", [], [f"{side}: {err}" for side, err in (("before", ae), ("after", be)) if err]
    rows = []
    runs = a+b
    all_ids = sorted(set().union(*(set(run) for run in runs)))
    if len(all_ids) > 500:
        return "INCONCLUSIVE", [], ["test ID budget exceeded"]
    seen_prefixes = set()
    for nid in all_ids:
        path, sep, suffix = nid.partition("::")
        prefix = path + sep + suffix.split("[", 1)[0]
        seen_prefixes.add(prefix)
        changed = path in plan["whole"] or prefix in plan["changed"] or path not in plan["files"]
        attempted = [run.get(nid, {"state":"missing"}) for run in runs]
        left, right = ([x["state"] for x in attempted[:3]], [x["state"] for x in attempted[3:]])
        states = left + right
        types = [entry.get("exception_type", "") for entry in attempted]
        left_types = sorted(set(filter(None, types[:3])))
        right_types = sorted(set(filter(None, types[3:])))
        if "api-error" in states:
            verdict, why = "INCONCLUSIVE", "AMBIGUOUS API ERROR (may be the bug or an incompatible test)"
        elif (len(set(left)) != 1 or len(set(right)) != 1
              or len(left_types) > 1 or len(right_types) > 1
              or any(s in {"missing","skip","error"} for s in states)):
            verdict, why = "INCONCLUSIVE", "unstable, skipped, missing, or errored"
        elif right[0] == "failure":
            verdict, why = "STILL FAILING", "repeatable test-body failure after"
        elif left[0] == "failure":
            verdict, why = "PROVEN (test only)", "repeatable test-body failure before, passes after"
        else:
            verdict, why = "NOT PROVEN", "passes before and after"
        details = list(dict.fromkeys(
            f"{'before' if i < 3 else 'after'}: {entry['detail'][:600]}"
            for i,entry in enumerate(attempted) if entry.get("detail")
        ))
        rows.append(dict(id=nid, changed=changed, before=left, after=right, verdict=verdict, why=why, details=details, before_types=left_types, after_types=right_types))
    for nid in sorted(set(plan["changed"]) - seen_prefixes):
        rows.append(dict(id=nid, changed=True, before=["missing"]*3, after=["missing"]*3,
                        verdict="INCONCLUSIVE", why="changed test was not collected", details=[]))
    changed_rows = [row for row in rows if row["changed"]]
    verdicts = {row["verdict"] for row in changed_rows}
    if not changed_rows:
        verdict = "NOT PROVEN"
    else:
        verdict = next(v for v in ("INCONCLUSIVE","STILL FAILING","PROVEN (test only)","NOT PROVEN") if v in verdicts)
    if any(not any(n.split("::",1)[0] == f for n in all_ids) for f in plan["files"]):
        return "INCONCLUSIVE", rows, ["a selected test file produced no test IDs"]
    return verdict, rows, []

"""Check a Mac walk export against independent candidate and Adapter evidence."""
import argparse
import hashlib
import json
import math
from pathlib import Path
import re
import runpy
import uuid

TOOLS = Path(__file__).resolve().parents[1]
LAYOUT = runpy.run_path(str(TOOLS / "relay_engine" / "account_layout.py"))
LAUNCHER = LAYOUT["LAUNCHER"]
LAUNCHER_DIR = Path(LAUNCHER).parent

PLAN = "adt-first-team.planner@adt-first"
IMPL = "adt-first-team.implementer@adt-first"


# Adapter items 4 through 14. Empty requirements denote independent local evidence.
COMMAND = (4, 5, 6, 7)
NOTICE = (4, 8, 9, 10)
DISPLAY_ORDER = (4, 5, 8, 9, 10)
CLICK = (4, 11, 12)
COVERAGE = {"bash": COMMAND, "arrival": NOTICE, "user": (4, 14), "agent": (13,), "approval": CLICK}


def report(checks, inferred, **values):
    overall = next(x for x in ("fail", "incomplete", "pass") if x in checks.values())
    return dict(overall=overall, checks=checks, inferred=inferred, **values)


def evaluate(out, commit, verdict, tally, extra):
    try:
        manifest = (out / "manifest.sha256").read_text()
        data = {name: (out / name).read_bytes() for name in ("facts.json", "shapes.json")}
        if manifest != "".join(hashlib.sha256(b).hexdigest()+"  "+k+"\n" for k, b in data.items()):
            return report({"manifest": "fail"}, [])
        facts, shapes = map(json.loads, data.values())
        if facts.get("schema") != 1 or not facts.get("bound"):
            return report({"run or seat binding": "incomplete"}, [])
        return check(facts, shapes, commit, verdict or {}, tally, extra)
    except (KeyError, AttributeError, OSError, TypeError, ValueError, IndexError):
        return report({"evidence format": "incomplete"}, [])


def recent(value):
    m = re.match(r"Python (\d+)\.(\d+)\b", value)
    return bool(m and tuple(map(int, m.groups())) >= (3, 11))


def valid_time(value):
    return type(value) in (float, int) and math.isfinite(value)


def check(f, shapes, commit, verdict, tally, extra):
    results, inferred = {}, []
    info = f["local"]
    events = [r for r in f["events"] if valid_time(r.get("at")) and
              ("exit" not in r or valid_time(r.get("end")))]
    complete = f["complete"] and not f.get("invalid_times") and len(events) == len(f["events"])
    version_ok = bool(info["version"] and info["version"] == shapes["version"] == verdict.get("version"))
    decisions = verdict.get("shapes", {})
    unproved = {}

    def missing_items(items):
        return [str(n) for n in items if not version_ok or decisions.get(str(n)) != "proved"]

    def record(label, ok, items=COMMAND):
        missing = missing_items(items)
        if ok is None or ok and missing:
            state = "incomplete"
            if missing:
                unproved[label] = missing
        else:
            state = "pass" if ok else "fail"
        results[label] = state

    def compare(label, actual, expected, items=COMMAND):
        missing = any(v in (None, "withheld", "missing") for v in (actual, expected))
        record(label, None if missing else actual == expected, items)

    def find(seat, kind):
        return [e for e in events if e.get("seat") == seat and e["kind"] == kind]

    def required(label, rows, expected=0, interval=None):
        if not rows:
            covered = False
            items = NOTICE if interval and interval[1] == "arrival" else COMMAND
            if interval and not missing_items(items) and complete:
                seat, kind, start, end = interval
                times = [e["at"] for e in events if e.get("seat") == seat and
                         (e["kind"] == "arrival") == (kind == "arrival")]
                covered = bool(times and start and end and min(times) < start < end < max(times))
            record(label + (" omitted" if covered else " unavailable"), False if covered else None, items)
            return {}
        row = rows[0]
        if "exit" in row:
            code = row["exit"]
            source = row.get("exit_source")
            known = source in ("is_error", "prefix", "interpretation")
            ok = None if code is None or code == expected and not known else code == expected
            record(label+" exit", ok)
            if code == 0 and row.get("exit_source") == "is_error" and not missing_items(COMMAND):
                inferred.append(dict(check=label, exit=code))
        return row

    def value(kind, seat="before", expected=0):
        return required(seat+" "+kind, find(seat, kind), expected).get("value")

    record("host facts", True if all(info.get(k) for k in ("version", "os", "host", "account")) else None, ())
    record("full commit", bool(re.fullmatch("[0-9a-f]{40}", commit)), ())
    for kind in ("marketplace", "plugin install", "run folder", "lint", "date"):
        for i, row in enumerate(r for r in events if r["kind"] == kind):
            required(kind+" "+str(i), [row])
    record("log scan", True if complete else None, ())
    record("H1 time", True if valid_time(f.get("start")) else None, (4,))
    record("session lineage", not f["conflict"], ())
    compare("candidate", f["commit"], commit, ())
    compare("collected HEAD", info["commit"], commit, ())
    compare("sheet HEAD", value("commit"), commit)
    compare("sheet status", value("clean"), "")
    compare("collected status", info.get("clean"), "", ())
    compare("plugin version", info["plugin"], info["expected_plugin"], ())
    compare("collected diff", info["diff"], True, ())
    home = f["home"]
    kit = home + "/.claude/plugins/cache/agentic-dev-team-skills/adt-pair/" + (info["expected_plugin"] or "")
    compare("sheet diff", value("diff"), kit)
    probe = required("link probe", find("before", "probe"), 1)
    link = required("link", find("before", "link"))
    record("link order", probe["end"] < link["at"] if link and probe else None)
    compare("link target", value("readlink"), f"{home}/{LAUNCHER}")
    project = f["uuid"]
    compare("project ID", value("uuid"), project)
    try:
        valid = str(uuid.UUID(project)) == project if project else None
    except ValueError:
        valid = False
    record("UUID", valid, ())
    for name in ("install.exit", "install-check.exit", "engine.exit"):
        compare(name, f["final"][name], 0, ())
    polls = find("before", "status")
    served = next((p for p in polls if p["value"] and p["value"]["served"]), None)
    if not served:
        record("first service", None)
    else:
        required("first service", [served])
        state = served["value"]
        record("running without holds", state["running"] and state["clear"])
        record("served project", project in state["served"] if project else None)
        previous = max([p["pos"] for p in polls if p["pos"] < served["pos"]], default=-1)
        def poll(kind):
            rows = [r for r in find("before", kind) if previous < r["pos"] < served["pos"]]
            return required("poll "+kind, rows).get("value")
        listing = poll("listing")
        record("engine still running", "engine.exit" not in listing if listing is not None else None)
        for name in ("install.exit", "install-check.exit"):
            compare("poll "+name, poll(name), "0")
        target, output = poll("target"), poll("install.out")
        record("plugin target", all(r["plugin_target"] for r in find("before", "target")))
        compare("installer receipt", output, f["final"]["install.out"])
        prefix = f"Installed {home}/{LAUNCHER} for Kit {info['expected_plugin']} with "
        valid = None
        if target and output and "withheld" not in (target, output):
            lines = output.splitlines()
            valid = (lines[0].startswith(prefix) and recent(lines[0][len(prefix):])
                     and lines[0].endswith(f"It runs {target}.")
                     and (len(lines) == 1 or len(lines) == 2 and lines[1].startswith("Add ")
                          and lines[1].endswith(f"/{LAUNCHER_DIR} to PATH before you run adt.")))
        record("launcher report", valid)
    sources = f.get("chat_sources")
    uv = find("before", "uv")
    py = home+"/.local/bin/python3" if uv else value("python")
    compare("recorded interpreter", f["python"], py)
    selected = [r for r in find("before", "select") if r["value"] == (py if uv else "python3")]
    required("interpreter check", selected)
    if uv:
        for i in range(2):
            required("uv step "+str(i), uv[i:i+1])
        initial = find("before", "python")
        if initial and initial[0]["exit"] == 0:
            required("old Python", find("before", "select"), 1)
        else:
            required("missing Python", initial, 1)
        consent = f["consent"]
        # Consent depends on the display, user reply and first call, in that order.
        items = (4, 5, 13, 14)
        prompts = [r for r in sources or [] if r.get("seat") == "before" and r.get("role") == "user"
                   and r.get("content") == "string" and r.get("prompt") is True and valid_time(r.get("at"))]
        display, yes, call = consent["display"], consent["yes"], consent["call"]
        shown = valid_time(display) and any(
            r.get("seat") == "before" and r.get("role") == "assistant" and r.get("content") == "text"
            and r.get("scanned") is True and r.get("at") == display for r in sources or [])
        first_call = valid_time(call) and call == min(r["at"] for r in uv)
        ok = None
        if yes is not None:
            if shown and first_call and valid_time(yes) and any(r["at"] == yes for r in prompts):
                ok = display < yes < call
        elif prompts and consent["observed"]:
            ok = False
        elif shown and first_call and complete and consent["covered"] and not missing_items(items):
            if any(r["at"] < display for r in prompts) and any(r["at"] > call for r in prompts):
                ok = False
        record("uv consent", ok, items)
    for seat in ("planner", "impl"):
        compare(seat+" interpreter", value("python", seat), py)
        version = value("version", seat)
        record(seat+" version", recent(version) if version and version != "withheld" else None)
        compare(seat+" launcher", value("adt", seat), home+"/.local/bin/adt")
        compare(seat+" connected", value("connect", seat), True)
    compare("claim", value("claim", "planner"), True)
    previous_id = None
    for n, subject in enumerate(("Boot", "Connected", "Reply", "Done")):
        sender, to, source, dest = (IMPL, PLAN, "impl", "planner") if n % 2 else (PLAN, IMPL, "planner", "impl")
        label = "R"+str(n)
        submit = required(label+" submit", find(source, "submit"+str(n)))
        relay = submit.get("value")
        if not relay or relay == "withheld":
            record(label+" id", None)
            continue
        after = submit["end"]
        if n == 0:
            issue = required("issue", find("planner", "issue"))
            compare("boot id", issue.get("value"), relay)
            record("issue order", after < issue["at"] if issue else None)
            after = (find("impl", "connect") or [{}])[0].get("end")
        reads = [r for r in find(dest, "read") if isinstance(r["value"], dict) and r["value"]["id"] == relay]
        next_step = (find(dest, "submit"+str(n+1)) or [{}])[0].get("at")
        read = required(label+" read", reads, interval=(dest, "call", after, next_step))
        if read:
            fields = read["value"]
            record(label+" headers", (fields["sender"], fields["to"], fields["subject"]) == (sender, to, subject))
            record(label+" retrieval order", after < read["at"] if after else None)
            if n >= 2:
                record(label+" reply", fields["reply"] == previous_id if previous_id else None)
            if n == 3:
                record("R3 confirmation", fields["confirmation"])
        if n:
            arrivals = [a for a in find(dest, "arrival") if a["value"][0] == relay]
            arrival = required(label+" arrival", arrivals, interval=(dest, "arrival", after, read.get("at")))
            if arrival:
                record(label+" notice", arrival["value"][1:] == [sender, subject], NOTICE)
                if read:
                    record(label+" D11", arrival["pos"] < read["pos"] and arrival["at"] < read["at"],
                           DISPLAY_ORDER)
        previous_id = relay
    for i, event in enumerate(events):
        if event["kind"] == "connect" and (event["value"] is False or event["exit"] not in (None, 0)):
            record("refused connect "+str(i), False)
        if event["kind"] == "other":
            reason = event["value"]
            record("agent command "+str(i)+" "+reason, None if reason == "unknown" else reason == "none")
        if event["value"] == "withheld":
            record("withheld "+str(i), None)
    password = {"yes": False, "no": True}.get(f.get("password"))
    scanned = {r.get("seat") for r in sources or [] if r.get("role") == "assistant" and r.get("scanned") is True}
    if password and (scanned != {"before", "planner", "impl"} or not complete or any(
            r.get("role") not in ("user", "assistant") or
            r["role"] == "assistant" and (r.get("content") != "text" or r.get("scanned") is not True)
            for r in sources)):
        password = None
    record("password", password, (13,))
    record("profile census", True if set(f["profiles"]) == {".zshrc", ".zprofile", ".bash_profile", ".profile"} else None, ())
    for name, profile in f["profiles"].items():
        record(name+" change (actor not proved)", None if profile["changed"] is None else not profile["changed"], (4,))
    stop = info["stopped"]
    record("stop", bool(stop["state"] == "stopped" and stop["stopped_at"] and stop["stopped_by"])
           if stop.get("state") else None, ())
    record("extra acts", not extra if isinstance(extra, list) else None, ())
    times = "gap"
    click = verdict.get("approval")
    if not missing_items(CLICK) and click and click in shapes["permissions"]:
        times = [t for t, permission in zip(f["permission_times"], shapes["permissions"]) if permission == click]
        if len(times) == shapes["permissions"].count(click) and all(map(valid_time, times)):
            tally = len(times)
        else:
            times = "gap"
    record("approval count", True if type(tally) is int and tally >= 0 else None, ())
    coverage = {}
    for kind, observed in f["coverage"].items():
        known = complete and not missing_items(COVERAGE[kind])
        if kind == "approval" and times == "gap":
            known = False
        coverage[kind] = "absent" if observed == "absent" else "proved" if known else "unknown"
    return report(results, inferred, approval_count=tally, approval_times=times, unproved=unproved,
                  uv_versions=[r["value"] for r in uv], coverage=coverage)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("commit")
    parser.add_argument("verdict", type=Path)
    parser.add_argument("acts", type=Path, help="JSON with tally and extra")
    args = parser.parse_args()
    acts = json.loads(args.acts.read_text())
    verdict = json.loads(args.verdict.read_text()) if args.verdict.exists() else None
    result = evaluate(args.folder, args.commit, verdict, acts.get("tally"), acts.get("extra"))
    print(json.dumps(result, indent=2))
    raise SystemExit(0 if result["overall"] == "pass" else 1)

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


def local_sender(address):
    return address.partition("@")[0]


def report(checks, inferred, **values):
    overall = next(x for x in ("fail", "incomplete", "pass") if x in checks.values())
    return dict(overall=overall, checks=checks, inferred=inferred, **values)


def live_status(facts, path):
    try:
        status = json.loads(path.read_text())
    except (OSError, ValueError):
        return False
    return (facts.get("impl_binding") in ("exact", "echo-tail")
            and isinstance(facts.get("impl_session"), str)
            and isinstance(status, dict)
            and status.get("session") == facts["impl_session"]
            and status.get("armed") is True and status.get("monitor_missing") is False
            and status.get("window") is True and status.get("seat") == "expected"
            and status.get("binding") == "window"
            and type(status.get("holders")) is int and status["holders"] == 1)


def evaluate(out, commit, verdict, tally, extra, *, status=None, state=None):
    try:
        manifest = (out / "manifest.sha256").read_text()
        data = {name: (out / name).read_bytes() for name in ("facts.json", "shapes.json")}
        if manifest != "".join(hashlib.sha256(b).hexdigest()+"  "+k+"\n" for k, b in data.items()):
            return report({"manifest": "fail"}, [])
        facts, shapes = map(json.loads, data.values())
        if facts.get("schema") != 1 or not facts.get("bound"):
            return report({"run or seat binding": "incomplete"}, [])
        try:
            guest = json.loads((state if state is not None else out / "guest-state.json").read_text())
        except (OSError, ValueError):
            guest = None
        result = check(facts, shapes, commit, verdict or {}, tally, extra, state=guest)
        path = out / "impl-status.json" if status is None else status
        passed = live_status(facts, path)
        result["checks"]["implementer live status"] = "pass" if passed else "fail"
        if not passed:
            result["overall"] = "fail"
        return result
    except (KeyError, AttributeError, OSError, TypeError, ValueError, IndexError):
        return report({"evidence format": "incomplete"}, [])


def recent(value):
    m = re.match(r"Python (\d+)\.(\d+)\b", value)
    return bool(m and tuple(map(int, m.groups())) >= (3, 11))


def valid_time(value):
    return type(value) in (float, int) and math.isfinite(value)


def digest_ok(value):
    return isinstance(value, str) and bool(re.fullmatch("[0-9a-f]{64}", value))


def guest_samples(state, commit, run, ready, stopped):
    """Return the complete sampled interval or no evidence at all."""
    fields = {"commit", "run", "interval", "start", "stop_sent", "end", "samples"}
    if not ready or not stopped or not isinstance(state, dict) or set(state) != fields:
        return None
    if state["commit"] != commit or state["run"] != run:
        return None
    if not all(valid_time(state[k]) for k in ("start", "end", "interval", "stop_sent")):
        return None
    if state["interval"] != 1 or not ready["at"] < state["stop_sent"] < stopped["at"]:
        return None
    samples = state["samples"]
    if not isinstance(samples, list) or not samples:
        return None
    exits = ("install_exit", "install_check_exit", "engine_exit")
    keys = {"t", "run", "install_out", "link", "launcher_x", *exits}
    previous = state["start"]
    discovered = False
    for index, sample in enumerate(samples):
        if not isinstance(sample, dict) or set(sample) != keys or not valid_time(sample["t"]):
            return None
        gap = sample["t"] - previous
        if not 0 <= gap <= 2 or (index and gap == 0):
            return None
        previous = sample["t"]
        if type(sample["launcher_x"]) is not bool or sample["link"] not in ("absent", "expected", "other"):
            return None
        if any(sample[k] not in ("absent", "0", "nonzero", "other") for k in exits):
            return None
        if sample["install_out"] is not None and not digest_ok(sample["install_out"]):
            return None
        if sample["run"] is None:
            if discovered or sample["install_out"] is not None or any(sample[k] != "absent" for k in exits):
                return None
        elif index and sample["run"] == run:
            discovered = True
        else:
            return None
    if discovered and stopped["end"] <= previous <= state["end"]:
        return samples
    return None


def read_matches(row, samples, run, ready_at, key, expected):
    start, end = row["at"], row["end"]
    if not valid_time(start) or not valid_time(end) or start > ready_at or end < start:
        return False
    left = next((i for i in reversed(range(len(samples))) if samples[i]["t"] <= start), None)
    right = next((i for i, s in enumerate(samples) if s["t"] >= end), None)
    return (left is not None and right is not None and
            all(s["run"] == run and s[key] == expected for s in samples[left:right+1]))


def check(f, shapes, commit, verdict, tally, extra, *, state=None):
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

    def required(label, rows, expected=0, interval=None, word=None):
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
        if word is not None:
            record(label+" word", row.get("word", row.get("value")) == word)
        if "exit" in row:
            code = row["exit"]
            source = row.get("exit_source")
            known = source in ("is_error", "prefix", "interpretation", "split-and", "block")
            ok = None if code is None or code == expected and not known else code == expected
            if source == "echo-tail" and code is None:
                # The shell reports the echo's result. Only product effects count.
                effect = row.get("value")
                if row["kind"] == "connect":
                    ok = True if effect is True else None
                elif row["kind"] in ("submit0", "submit1", "submit2", "submit3"):
                    ok = True if isinstance(effect, str) and re.fullmatch(r"[-a-zA-Z0-9_:.]+", effect) else None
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
    required("bin folder", find("before", "bin"), word="PASS")
    required("project file", find("before", "id-file"), word="PASS")
    required("launcher executable", find("planner", "executable"), word="PASS")
    probe = required("link probe", find("before", "probe"), word="ABSENT")
    link = required("link", find("before", "link"))
    record("link order", probe["end"] < link["at"] if link and probe else None)
    project = f["uuid"]
    identity = required("before uuid", find("before", "uuid"), word="PASS")
    compare("project ID", identity.get("value"), project)
    try:
        valid = str(uuid.UUID(project)) == project if project else None
    except ValueError:
        valid = False
    record("UUID", valid, ())
    for name in ("install.exit", "install-check.exit", "engine.exit"):
        compare(name, f["final"][name], 0, ())
    def report_matches(output, target):
        if not target or not output or "withheld" in (target, output):
            return False
        prefix = f"Installed {home}/{LAUNCHER} for Kit {info['expected_plugin']} with "
        lines = output.splitlines()
        return (lines[0].startswith(prefix) and recent(lines[0][len(prefix):])
                and lines[0].endswith(f"It runs {target}.")
                and (len(lines) == 1 or len(lines) == 2 and lines[1].startswith("Add ")
                     and lines[1].endswith(f"/{LAUNCHER_DIR} to PATH before you run adt.")))

    # A failed status check closes its own poll. A later READY cannot repair it.
    ready = command = None
    service = True
    index = 0
    for event in sorted(find("before", "status-run") + find("before", "status"), key=lambda r: r["pos"]):
        if event["kind"] == "status-run":
            command = event
            continue
        index += 1
        label = f"poll {index} "
        required(label+"status-run", [command] if command else [])
        required(label+"check", [event])
        word = event.get("word")
        value_ok = isinstance(event["value"], dict) and word in ("READY", "WAIT", "FAILED")
        record(label+"result", value_ok)
        service &= command is not None and value_ok
        command = None
        if word == "READY":
            ready = event
            status = event["value"]
            served = value_ok and status["running"] and status["clear"] and project in status["served"]
            record("running without holds and serving project", served)
            service &= served
            break
    record("first service", service if ready or not service else None)

    stop_check = next((r for r in reversed(find("planner", "stop-check"))
                       if r.get("word") == "STOPPED" and r["value"] is True and r.get("exit") == 0), None)
    run = Path(f["run"]).name
    try:
        samples = guest_samples(state, commit, run, ready, stop_check)
    except OverflowError:
        samples = None
    record("guest state", bool(samples), ())
    digest = f.get("final_sha256")
    installed = running = None
    if samples:
        latest = next((s for s in reversed(samples) if s["t"] <= ready["at"]), None)
        installed = (latest is not None and latest["run"] == run and digest_ok(digest)
                     and latest["install_exit"] == latest["install_check_exit"] == "0"
                     and latest["install_out"] == digest)
        running = all(s["engine_exit"] == "absent" for s in samples if s["t"] <= state["stop_sent"])
    record("install state", installed, ())
    record("engine running until stop", running, ())
    record("launcher state", samples[-1]["launcher_x"] if samples else None, ())
    record("link state", samples[-1]["link"] == "expected" if samples else None, ())
    record("installer receipt", report_matches(f["final"]["install.out"], f["final"].get("target")), ())
    for name in ("install.exit", "install-check.exit", "install.out"):
        expected = digest if name == "install.out" else "0"
        key = name.replace(".", "_").replace("-", "_")
        matched = None
        if samples:
            matched = (name != "install.out" or digest_ok(digest)) and any(
                read_matches(row, samples, run, ready["at"], key, expected)
                for row in f.get("receipt_reads", []) if row["seat"] == "before" and row["name"] == name)
        record("read "+name, matched)

    stopped = False
    for index, row in enumerate(find("planner", "stop-check"), 1):
        label = f"stop check {index}"
        required(label, [row])
        stopped = row.get("word") == "STOPPED"
        record(label+" word", row["value"] is True if stopped else row.get("word") == "WAIT")
        if stopped:
            break
    record("sheet stopped", stopped if find("planner", "stop-check") else None)
    sources = f.get("chat_sources")
    uv = find("before", "uv")
    py = home+"/.local/bin/python3" if uv else value("python")
    compare("recorded interpreter", f["python"], py)
    selected = [r for r in find("before", "select") if r["value"] == (py if uv else "python3")]
    required("interpreter check", selected, word="PASS")
    if uv:
        for i in range(2):
            required("uv step "+str(i), uv[i:i+1])
        initial = find("before", "python")
        original = [r for r in find("before", "select") if r["value"] == "python3"]
        if initial and initial[0]["value"]:
            required("original lookup", initial)
            required("old Python", original, word="FAIL")
        else:
            required("missing Python", initial, 1)
            record("version check skipped", not original)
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
        connect = required(seat+" connect", find(seat, "connect"))
        compare(seat+" connected", connect.get("value"), True)
        for field in ("identity", "output"):
            compare(seat+" connect "+field, connect.get(field), True)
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
                record(label+" notice", arrival["value"][1:] == [local_sender(sender), subject], NOTICE)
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
    parser.add_argument("--status", type=Path)
    parser.add_argument("--state", type=Path)
    args = parser.parse_args()
    acts = json.loads(args.acts.read_text())
    verdict = json.loads(args.verdict.read_text()) if args.verdict.exists() else None
    result = evaluate(args.folder, args.commit, verdict, acts.get("tally"), acts.get("extra"), status=args.status, state=args.state)
    print(json.dumps(result, indent=2))
    raise SystemExit(0 if result["overall"] == "pass" else 1)

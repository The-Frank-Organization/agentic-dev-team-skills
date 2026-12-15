"""Run once on debianHome. Keep the build receipt outside the output directory."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import signal
import subprocess
import tempfile
import time
import uuid

HERE = Path(__file__).resolve().parent
DOCKERFILE = HERE / "Dockerfile"


def write(path, value):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(value, indent=2) + "\n")
    tmp.replace(path)


def command(*args, **kwargs):
    return subprocess.run(args, check=True, stdout=subprocess.PIPE, text=True,
                          timeout=kwargs.pop("timeout", 120), **kwargs).stdout.strip()


def docker(*args, **kwargs):
    return command("docker", *args, **kwargs)


def tag_for(contents):
    return "adt-first-use:" + hashlib.sha256(contents).hexdigest()


def resolve(receipt, build, run=docker):
    source = DOCKERFILE.read_text()
    tag = tag_for(source.encode())
    expected = {"tag": tag, "base": source.split("FROM ")[1].split()[0]}
    for key, pattern in (("VERSION", r"[0-9]+\.[0-9]+\.[0-9]+"), ("SHA256", "[a-f0-9]{64}")):
        values = re.findall(rf"^ENV CLAUDE_{key}=(.*)$", source, re.M)
        if len(values) != 1 or not re.fullmatch(pattern, values[0]):
            raise RuntimeError(f"Invalid Claude Code {key} pin")
        expected["claude_" + key.lower()] = values[0]
    pins = run("image", "ls", "--no-trunc", "--quiet", tag).splitlines()
    if not pins:
        if not build or receipt.exists():
            raise RuntimeError("No matching image. A fresh build needs authority.")
        with tempfile.TemporaryDirectory(dir=receipt.parent) as temp:
            iid = Path(temp) / "id"
            log = run("build", "--iidfile", str(iid), "-t", tag, "-",
                      input=source, stderr=subprocess.STDOUT, timeout=1200)
            image = iid.read_text().strip()
            built = dict(expected, image=image)
            receipt.with_suffix(".build.log").write_text(log + "\n" + json.dumps(built) + "\n")
            write(receipt, built)
            pins = run("image", "ls", "--no-trunc", "--quiet", tag).splitlines()
    record = json.loads(receipt.read_text())
    if (not isinstance(record, dict) or record != dict(expected, image=record.get("image"))
            or not isinstance(record.get("image"), str) or pins != [record["image"]]
            or not re.fullmatch(r"sha256:[a-f0-9]{64}", record["image"])):
        raise RuntimeError("Image differs from build receipt")
    return record


def checkout(bundle, commit, clone):
    command("git", "init", "-q", str(clone))
    git = ("git", "-C", str(clone))
    command(*git, "bundle", "verify", str(bundle))
    heads = command("git", "bundle", "list-heads", str(bundle)).splitlines()
    if not any(row.split()[0] == commit for row in heads):
        raise ValueError("Candidate must be a bundle head")
    command("git", "clone", "--no-local", "--no-checkout", str(bundle), str(clone / "candidate"))
    candidate = clone / "candidate"
    command("git", "-C", str(candidate), "checkout", "-q", "--detach", commit)
    return candidate


def launch(candidate, out, image, run=docker, *, commit=None, tag=None):
    name = "adt-first-use-" + uuid.uuid4().hex
    args = ["run", "--rm", "--network", "none", "--pull", "never", "--name", name, "-i"]
    if commit:
        args.extend(["-e", "WALK_COMMIT=" + commit])
        if tag:
            args.extend(["-e", "WALK_TAG=" + tag])
    for source, target, mode in ((candidate, "/candidate", "ro"), (HERE / "walk.py", "/walk.py", "ro"),
                                 (out, "/walk-out", "rw")):
        args.extend(["-v", f"{source}:{target}:{mode}"])
    report = dict(name=name, started=time.time(), image=image, removed=False,
                  networks_created=[], volumes_created=[], exit=None)
    if commit:
        report.update(host=os.uname().nodename, candidate=commit, tag=tag,
                      scope="Offline CLI plugin, launcher, operator check, engine start and stop, "
                            "and adt retrieval without Claude sign-in or live arrival")
    try:
        run(*args, image["image"], input=secrets.token_hex(32) + "\n",
            stderr=subprocess.DEVNULL, timeout=1200)
        report["exit"] = 0
    except subprocess.CalledProcessError as error:
        report["exit"] = error.returncode
    except subprocess.TimeoutExpired:
        report["deadline"] = True
        report["exit"] = 124
    finally:
        try:
            query = ("ps", "-aq", "--filter", f"name=^/{name}$")
            if run(*query):
                run("rm", "-f", "-v", name)
            report["removed"] = not run(*query)
        finally:
            report["ended"] = time.time()
            write(out / "driver.json", report)
    if not report["removed"]:
        raise RuntimeError("Container cleanup failed")
    if report.get("deadline"):
        for number in range(1, 9):
            path = out / f"{number}.json"
            if path.exists():
                row = json.loads(path.read_text())
                if not row["passed"]:
                    row.update(reason="Whole walk deadline expired", ended=report["ended"])
                    write(path, row)
                    break
    if report["exit"] == 0:
        for number in range(1, 9):
            row = json.loads((out / f"{number}.json").read_text())
            if row["step"] != number or not row["passed"]:
                raise RuntimeError("Incomplete walk")
    return report["exit"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bundle", type=Path)
    parser.add_argument("commit")
    parser.add_argument("receipt", type=Path)
    parser.add_argument("out", type=Path)
    parser.add_argument("--build", action="store_true", help="Allow one initial build")
    parser.add_argument("--sheet", action="store_true", help="Follow llms-install.md offline")
    parser.add_argument("--tag", help="Root-approved replacement for the sheet TAG positions")
    args = parser.parse_args()
    if args.tag and not args.sheet:
        parser.error("--tag requires --sheet")
    if not re.fullmatch("[0-9a-f]{40}", args.commit):
        parser.error("Use the full candidate commit")
    if os.getuid() == 0:
        parser.error("Use a regular account")
    args.out.mkdir(mode=0o700)
    with tempfile.TemporaryDirectory(dir=args.out.parent) as temp:
        candidate = checkout(args.bundle.resolve(), args.commit, Path(temp).resolve())
        image = resolve(args.receipt, args.build)
        return launch(candidate, args.out.resolve(), image,
                      commit=args.commit if args.sheet else None, tag=args.tag)


def interrupt(signum, frame):
    raise KeyboardInterrupt


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, interrupt)
    signal.signal(signal.SIGHUP, interrupt)
    raise SystemExit(main())

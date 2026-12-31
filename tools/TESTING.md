# Testing practice

Use `wait_until` to wait for a test event, with a ceiling of at least 60 seconds.
Report the last observed state if the wait expires.
List each wait that must stay short in `tools/release_check_tests/wait_ceilings.json` with its class and reason.

This file is the one home of the kit's test practice (DD-v3-tests § 3.1); other documents point here instead of restating it.

## Everyday

Aim for five minutes of command time for the checks of one edit.
If the checks take longer, run them all.
Report which checks took the most time and why you needed them.

Run every test through a guarded runner on every host.
Use `release-check.py batch` for a batch stage and `release-check.py full` for a full leg.
For a bounded run on debianHome, the main Mac or the Mac mini, use `PYTHONDONTWRITEBYTECODE=1 python3 -B tools/release-check.py guarded --out DIR -- COMMAND...`.
On debianHome, invoke the wrapper through `remote-run` so the metadata comes from the account that runs the tests.
`remote-run` sets a long `TMPDIR`, and a test that opens a Unix socket below it can fail with `AF_UNIX path too long`.
For tests on debianHome, make a short private folder with `mktemp -d /tmp/adt.XXXXXX` in the remote command and set `TMPDIR` to it.
Before the first test, measure the resolved path of this folder plus the longest socket name of the selected tests.
Count the bytes, and include each folder that a test makes itself.
Linux permits 107 bytes and macOS permits 103 bytes.
Do not measure only one socket of a module: in `test_identity_matrix` the longest name needs 34 bytes below `TMPDIR`, and the first one needs 25.
Check the free space of `/tmp` first, because it is small on debianHome.
Keep `--out` and all evidence in the folder that `remote-run` assigns.
After the run, remove the short folder with `rmdir`.
If it is not empty, keep it and report it.
Choose a new evidence directory outside the approval-seal folder.
Except with `--private`, the runner records metadata only before and after the tests.
It never opens files in the seal folder and never lists `keys`.
Without `--barrier` or `--private`, a metadata difference stops the run after the last test step.
Without one of these options, the guard detects changes and does not isolate test children from the account's folder.

Run the test modules for what you changed, and check the trap list below for tests that read your paths from elsewhere.
When you are unsure which modules apply, run the whole engine suite.
A plan's verification lines name test modules, never the whole suite.
No test session runs over 30 minutes (R265).
Every check names the decision its result can change, or it does not run (R250.5).
No test asserts a wall-clock duration as pass or fail.
Run batch and helper scripts under Bash, or avoid naming any variable `path`, `status`, `argv` or `pipestatus`, which zsh uses for its own state.
A test that starts a long-lived child (a daemon, a server, a watcher) passes it the inherited environment, because the release check finds a step's leftover descendants by an environment marker (`ADT_RELEASE_STEP`) or by the step's process group; a child started in a new session with an environment built from scratch escapes that sweep.
On macOS the sweep cannot see the environment of platform binaries (`/bin`, `/usr/bin` and the other system directories), so a detached shell or system tool cannot be attributed to its step.
The mac leg lists such processes that started during the leg with a working directory in the repository or the leg's output directory as `unattributed` in `results.json`, and never kills them; the linux leg stops them like any other leftover.
A test that detaches such a child stops it itself.

Run one engine module from the repository root, with the results environment the engine tests require (`test_e2e_chain` skips its census test without it).
Replace `<run>` with a unique name for a new evidence directory in the guarded commands below.

    PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=tools PYTHONWARNINGS=error::ResourceWarning RELAY_ENGINE_RESULTS_ROOT="$(mktemp -d "$HOME/.cache/relay-engine-results.XXXXXX")" RELAY_ENGINE_MATRIX_RUN="$(python3 -B -c 'import uuid; print(uuid.uuid4())')" python3 -B tools/release-check.py guarded --out "$HOME/.cache/adt-engine-proof-<run>" -- python3 -B -m unittest relay_engine.tests.<module>

Check out under umask 022 to preserve the tracked file modes Git records, because `generate-plugins.py --check` and `check-generate-plugins.py` refuse mode drift.
Use `-B` to prevent the test commands from writing bytecode caches.
Every driver that runs counted tests, a seat's own proof driver included, sets `PYTHONDONTWRITEBYTECODE=1` in the environment of each step, because `-B` does not reach a child process that a test starts with `sys.executable`.
`release-check.py guarded` passes the caller's environment to its command unchanged, so a caller sets the variable before it runs `guarded`.
A driver that runs a test module under a chosen interpreter puts first on `PATH`, for the module's step, a directory in which `python3` resolves to that interpreter, such as a shim directory, records `python3 --version` on that `PATH` before the first module and stops on a mismatch, because `tools/adt` and a test that starts `python3` by name run the first `python3` on `PATH`.
The flag does not prevent Python from reading a cache.
The ordinary checkout guard refuses untracked or ignored bytecode to keep it out of the test inputs.

The summary must read `OK` with no `skipped=` count; the release check fails a module that skips a test or runs none.
The release check runs `relay_engine.tests.test_act_hook_binding` only on Linux because the test requires a store-free account.
On a Linux host, also set `RELAY_ENGINE_ACL_DIR` to a folder on a file system that accepts a default ACL (the release image uses `/var/tmp`); the ACL tests fail, never skip, without it.

The engine suite's `test_api_schema` compiles the generated Rust and TypeScript bindings, so it needs three pinned toolchains: rustc, node, and TypeScript with its native package for the platform.
It looks for them under `$ADT_TOOLCHAINS`, else `~/.local/share/adt-toolchains`, at `rust-1.99.1/bin/rustc`, `node-v26.13.0/bin/node` and `typescript-7.0.2/node_modules/typescript/bin/tsc`, with the native package at `typescript-7.0.2/node_modules/@typescript/typescript-<platform>`.
It checks each version exactly: rustc and node by their whole banners, so a rustc build whose banner is not `rustc 1.99.1 (58cf8f9c3 2026-10-13)` fails, and tsc by its `Version` line.
The test never names the native package, so a missing one shows as tsc failing, not as a missing file.
`$ADT_TOOLCHAINS` replaces the default folder rather than adding to it, and an empty value resolves to the current directory.
Without the toolchains `test_api_schema` fails or errors; no other test module needs them.
The linux leg installs the same versions, with pinned digests, in its image (`tools/release-check.Dockerfile`), so only the mac leg and a contributor's machine need a local install.
The copy that `remote-run` makes has no Git history.
These five engine modules read commit `cbc8f07` and fail in such a copy: `test_finding_tags`, `test_fold_contract`, `test_history_audit`, `test_judgment_store` and `test_routed_notice`.
Run them in a checkout with full history on this Mac, natively or in the container form of "Kit tests and plugin checks" below.
A container program that clears the environment also removes the settings of the image.
Set `ADT_TOOLCHAINS=/opt/adt-toolchains` again before `test_api_schema`.
Before you assign a host, compare what each module needs with what the host has: Git history, the pinned toolchains, `ps`, a folder with a default ACL and a private account home.
A module that fails because one of these is missing gets no credit, and its record stays.
The Linux image also carries Playwright and playwright-core 1.62.1 and Chromium headless shell 151.0.7922.34 (revision 1234) at `/opt/adt-toolchains/page-toolchain-1.62.1`, with npm tarballs checked against their SHA-512 integrity values and browser archives pinned by architecture to SHA-256 values measured for this image.
After any change to the API registry, its definitions or `tools/generate-api.py` itself, run `python3 -B tools/generate-api.py --write` first and `python3 -B tools/generate-plugins.py` second, because the plugin generator copies the four generated API files into `plugins/`; in the other order the plugin copies stay stale and `generate-plugins.py --check` fails.
`python3 -B tools/generate-api.py --check` verifies the generated files without writing them.

Run the release runner's own tests (they need Docker):

    PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=tools python3 -B tools/release-check.py guarded --out "$HOME/.cache/adt-runner-proof-<run>" -- python3 -B -m unittest discover -s tools/release_check_tests -v

### Checks on two hosts before the release

For a module in `tools/host_coverage.json`, a complete run on debianHome and the named tests on this Mac can replace the complete run on this Mac.
Use this for a combined integration and for the combined tree before a pull request, if the order selects the row before the first run.
Do not use it for `full`, a release check or a plan that was locked before this rule.

1. Run `python3 -B tools/release_check_integration.py plan --reference COMMIT --module MODULE --linux-out DIR --out OUT` in the clean checkout of the candidate.
   DIR is a new folder on debianHome, in the folder that `remote-run` assigns and outside the copy of the source.
   The order names COMMIT, the reference. This is a commit with an accepted complete run of the module on this Mac.
   The command refuses the row if a path in `full_on_mac` differs from the reference, or if there is no reference.
   If it refuses, or if you are not sure about a change, select the complete run of the module on this Mac and leave this procedure.
   The order names the digest that the command prints.
2. Run the three printed commands once, each on its host and in the printed order.
   Start the next command only after exit 0.
   Each command uses `guarded` without `--barrier` and without `--private`.
   On debianHome it runs the complete module, on this Mac the names in `mac` and then the names in `mac_support`.
   At its end, each command also shows that no process of the run remains.
3. Copy DIR unchanged from debianHome to `OUT/linux`, without a second folder level.
   Do not use `remote-run --pull`, because it writes into the checkout.
4. Run `python3 -B tools/release_check_integration.py check --plan DIGEST --reference COMMIT --linux-close DIGEST --out OUT`.
   The plan digest and the reference are in the order.
   The other digest is in the output of the command on debianHome.
   Accept the row only with exit 0.

The printed commands for this Mac set a soft limit of 256 open files, because one test checks that the limit grows.
The hard limit must permit 2048 open files.
A failure on one host is a failure of the row.
Do not repeat it and do not replace it with a run on the other host.
A result of `isolated` or `--private` gives no credit here.
Some faults on macOS can first show in the release check, because the other tests of the module run only on debianHome.

### Review command output

Before a run, compare the reader with saved successes and failures for the same command and host when available.
For missing samples or changed inputs, check the source, including called programs and host conditions.
Record any gaps.
Check stdout and stderr separately, including the driver's start and completion lines.
Match each test ID once in order, including any second header line from its docstring.
Check the producer, order and count of diagnostics within each stream, including text between `...` and `ok`.
Assign a diagnostic to a test method only when the evidence identifies that method.
Never infer the method from the relative arrival times of buffered stdout and stderr.
Check variable fields against their source and limits.

Keep the exact summary, exit, guard, seal, source and cleanup checks.
Stop for unexpected failures, warnings, exceptions or resource changes.
Report unknown output separately from test failures and retain all reasons.
Withhold credit until the output is explained and the applicable checks pass.
Preserve both streams and the original verdict.
Compare the saved records with the source before anyone orders another run.
An output review cannot override a required check or authorize a repeat.

Keep every required host check and both complete release legs.
For unknown effects, select full coverage before the run.
Use only the output forms approved for the command.
Match each test ID and any recorded short description to one header.
Require exactly one final `ok` for each passing test.
It follows the last header separator or stands alone after the required diagnostic output.
Reject a missing, repeated or unassigned result.
Reject missing or misplaced diagnostics, warnings, tracebacks and extra output in a split check.
For combined logs, never infer the producer from the position of buffered output.
Do not repeat a passing test solely to correct a reader.

### Schedule development runs

Follow the approved plan, timer and run order.
A scheduling rule does not authorize a run or prove isolation.
Identify the resources each job uses and check for conflicts before it starts.
Use one immutable source per job, separate worktrees and private paths.
Never sync into a running job or change a shared worktree during a run.
Run independent jobs concurrently within the four-worker limit.
Keep private reviews and independent work active during strict runs unless a dependency or the approved protocol prevents them.

For a verified private guard, independent Debian job or isolated Docker job, omit the global wait and seat notices.
Do not reserve the Mac or its approval records for these jobs.
Check the outer command even when the tests start containers.
On this Mac, `guarded` without `--private` or `--barrier` compares approval metadata before and after the tests.
Treat it as a strict native guard.
Reserve shared Git only for conflicting writes.
Reserve only the Docker resources that conflict.
Name each conflicting resource and arrange a direct handoff with its owner.
For strict native guards, exclude changes to approval records and keep all required checks.
If an approved plan or fixed timer requires more, report the exact clause once.
Follow that clause until an explicit correction applies.

Before reserving this Mac, name the behavior that requires this Mac.
For example, a macOS process identity check needs the native process interface.
Reserve the whole Mac only when a narrower reservation cannot protect the result.
Name the competing operation and how it would invalidate the result.
Coordinate only with the owners of the affected resources.
Keep required notices, receipt checks and timers.
A receipt proves delivery only.
Verify authority and the previous owner's return separately.
Require no clearance from unrelated seats.

Use this table for an authorized development check during an approval write on this Mac.
Verify the host, outer command, inputs, mounts, outputs, capacity and cleanup scope first.
Keep all other restrictions on each command.

| Check | Can it overlap the write? |
|---|---|
| Independent debianHome job | Yes. Keep the remote account's own guard and its approval records stable. |
| Approved `isolated` module | Yes. The worker uses a synthetic seal. |
| Reviewed Kit or checker container below | Yes. Its inner guard uses a private home. Keep both Git mounts stable. |
| Native `--private` | Yes, even in the same project. Require one exact name from `PRIVATE` and successful isolation checks. |
| Native `--barrier` | Only for an authorized unrelated project outside the quiet set. Use one approved row. Only existing unrelated project directories may change `mtime_ns`. |
| Strict native guard, including a strict outer wrapper | No. Keep the account's approval records stable even for an unrelated project. |

Keep an unlisted native command strict.
A private temporary folder or child home alone cannot remove a strict outer guard's dependency.
A new private command needs reviewed runner support and isolation evidence before it can use that exception.
Keep mandatory reviews, production protections and complete native release checks.

After success, failure or interruption, preserve the verdict and evidence.
Verify process exit, descendant cleanup, protected inputs and the required removal of owned resources.
Return each resource as soon as its cleanup and required handoff checks are complete.
If proof is incomplete, retain the affected resources and report the missing evidence.
A return gives no test credit or permission to retry.

Keep all host restrictions, commands, admission checks, evidence, failure stops and cleanup checks.
Keep each command's records and verify closure even when commands share one interval.
Keep both complete release legs.

## Approval protection for a bounded Mac run

Try debianHome or the isolated command first for a new test.
Give the macOS reason in the order for a native run.
For a test in `PRIVATE`, use `--private` as described below.
Use `--barrier` only when the order permits approvals in unrelated projects during the run.
Keep every other command strict, including the integrated candidate and the release check.

The host check (C13, #29340) covers only the Codex host on macOS build 25F80.
It gives no proof for a Claude session.
Before use on another host, repeat C13 there.
After a macOS update, repeat the host check and the barrier controls before using the option.
The guard requires `/usr/bin/sandbox-exec` and must start outside a sandbox.

### Protect the project

Run from the checkout root with the results environment in Everyday.
Set `PY` to the output of `python3 -B -c 'import sys; print(sys.executable)'`.
Do not use `-S` there, because Homebrew sets this path in its site files.
Set `OUT` to a new evidence directory outside the seal folder.
Set `PROJECT_ID` to your project's canonical UUID from the order.
Give the guard standard input from `/dev/null`, because it refuses an open file that no longer has a path.

    PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=tools "$PY" -B tools/release-check.py guarded --out "$OUT" --barrier --quiet-project "$PROJECT_ID" -- "$PY" -B -m unittest -v relay_engine.tests.test_strings_gate </dev/null

A quiet project must have no approvals during the run.
Always protect your own project.
Repeat `--quiet-project ID` for each additional protected project.
Each ID must name a project directory in the first seal record.
The guard cannot tell whether an existing ID is the right one.
Both the order and the driver must name the IDs.
The driver must compare them with `barrier.quiet` in `result.json`.

### Choose one approved module

Use one or more module, class or test names from a single row of `APPROVED` in `tools/seal_barrier.py`.

| Module | Child processes |
|---|---|
| `relay_engine.tests.test_strings_gate` | None |
| `relay_engine.tests.test_version` | The same interpreter for `relay version` and an import of `relay_engine.rules` |

Use the same absolute interpreter path twice, with the same spelling.
The child accepts `-B -m unittest`, optional `-v`, then the names.
The first entry in its `PYTHONPATH` must be `tools` or the absolute path to this checkout's `tools`.
The child command can also start with `/usr/bin/env`, optional `-i` and one or more `NAME=VALUE` assignments.
Use each name once.
The guard resolves those assignments itself and starts the interpreter directly through the sandbox launcher.
A module that opens a network connection to a port outside its own test gets no row.

Each row pins the SHA-256 of the test and its direct and indirect support files under `relay_engine/tests`.
A mismatch gives exit 2 with the file and its new digest.
Review the changed files, imports and child processes before updating the row.
The digests exclude product code, which can introduce new helpers.
The version test also loads `generate-plugins.py` and `check-generate-plugins.py`.
The sandbox denies known helpers, so a change can cause a test error.
The rules against Apple events and against opening programs through LaunchServices have no direct proof, because a real test would ask another program to act.
The controls show only that the profile starts with these rules.
These two rows do not establish coverage for a larger suite.

### Read the evidence

Compare `seal-before.json` and `seal-after.json`.
The guard records metadata differences and cannot count or identify approvals.
An approval in a quiet project stops the run.
Only `mtime_ns` may change, and only on existing directories of unrelated projects.
For a normal exit with complete checks, such a change preserves the test exit code, even for a failed test.
A signal or setup failure with any difference stops the run with exit 2.

In `result.json`, `foreign_changes` lists unrelated project IDs with both times when only those timestamps differ.
`seal_difference` remains true for an accepted change.
`seal_stop` records a seal refusal.
Compare the requested `argv` and actual `start` in `guarded-child.json` and `result.json`.
The `barrier` record in `result.json` gives the quiet IDs, row, macOS build, profile digest and checks.
`barrier.json` records the launch inputs.
The launcher has 10 seconds to write `barrier-checks.json`.
`barrier-refused.json` can explain a failed check.

Missing checks or `barrier-failed.json` mean the test did not start.
Read the cause in `result.json` if the guard created it.
For a refusal before the guard creates the directory, read the argument error on standard error.
A signal to the guard can leave a child status without proof that the test started.
Give no credit for a signal, a guard error or incomplete checks.
For an expected failure, compare each test name and its exact cause with the order.
Stop on any unexpected denial, including `EPERM`.

The limits: a write through a hard link that existed before the start is not shown by the record, and the barrier may not stop it.
A direct write that changes only the content of an existing file is not shown by the record.
The barrier must stop it.

### Run a listed test with a private approval folder

Use `--private` for one exact test name from `PRIVATE` in `tools/seal_barrier.py`.
Approvals in every project and other private runs can go on at the same time.
The guard does not read the account's approval folder or its metadata.
The sandbox denies this folder and the account's `.adt` folder to the test and all its descendants.
Each run has its own account home with its own approval folder below `/private/tmp`.

    PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=tools "$PY" -B tools/release-check.py guarded --private --out "$OUT" -- "$PY" -B -m unittest -v relay_engine.tests.test_catalogue.TestCatalogue.test_catalogue_opens_wal </dev/null

Set `PY` as described above and use it in both places.
Use a Python interpreter with `os.waitid` and its exit constants for `--private`.
The guard refuses another path to the same interpreter.
Set `OUT` to a new folder outside the account's approval folder and its `.adt` folder.
Its path must not contain a symbolic link.
For a temporary path, use a new folder below `/private/tmp` and not below `/tmp`.
Use one run for each test name, with its own `OUT`.
Do not combine this option with `--barrier` or `--quiet-project`.
If this Mac has a `docker` command, the guard must know its socket, so that it can deny it to the test.
It knows `/var/run/docker.sock` and `~/.docker/run/docker.sock`.
For another place, such as Colima, set `DOCKER_HOST` for the guarded run to the output of this command:

    docker context inspect --format '{{.Endpoints.docker.Host}}'

If the guard finds a `docker` command and no known socket, it refuses with `no known Docker socket`.
The guard proves the isolation before each start.
If a check fails, it gives exit 2 and never starts the test in another mode.
If the guard refuses before it creates `OUT`, there is no `result.json`.
Then read the cause on standard error.

The `private` record in `result.json` gives the row, macOS build, checks, profile digest, worker folder and cleanup.
There is no `seal-before.json`, `seal-after.json` or `seal_difference`, because the guard does not look at the account's folder.
So a private result cannot replace a required strict check, an integrated candidate or a release check.
The guard checks the group before it collects the child.
After collection, only "no such process" proves the group empty.
If the guard cannot prove this after a start attempt, it exits with code 2 and names the folders it kept.

After a stop or a startup error, the guard can need up to 34 seconds to finish.
Allow more than 34 seconds before a supervisor stops the guard.
Exit 2 also applies if a process survived the grace period or the guard could not remove a folder.
Before you add a name to `PRIVATE`, review its files, imports, child processes and account lookups.

### A private test with a detached child

For each new name, check the source for starts outside the test group.
A child in another session can outlive a green test.
An undeclared detached child can still leave exit 0, as `test_private_detached_descendant_stays_denied` shows.
The sandbox continues to deny that child access to the protected folders.

For a declared custodian, list the exact stages in order on its row.
The fixture records one start and passes a shared lock to the child.
Only a successful retirement after a real wait permits the fixture to record the PID and exit code.
Each session leader records its own account check and stage.
The guard compares the stages with the row and the PID with the wait record.
A free lock alone cannot prove that the child ended.

After GO the guard must verify that the original group is empty.
It must also get an exclusive lock and verify both original files before removal.
A row without a custodian requires empty files.
An incomplete proof gives exit 2 and leaves the worker folders in place.
The result keeps the original command status and any signal.

Read `private.custody` in `result.json`.
Each file record includes at most 65536 bytes in `raw`, mapped one byte per character with Latin-1.
For an unknown fixture, a folder can remain without a known name.
For a known fixture, only a missing path gives `named, gone`.
A failed metadata check gives `named, unchecked`.
The guard never removes that fixture.
After independent verification that no child can use a retained folder, a person can remove the exact named folder by hand.
Do not infer a folder name from raw records.

## Isolated Linux development checks

Use this command for a short development check of an approved module on local Docker with linux/arm64.
The command needs the existing release check image and a local Unix socket.
Unset `DOCKER_HOST`, `DOCKER_CONTEXT` and any other Docker variables the command names.
It uses only the current local context.
It does not pull or build an image.
Each worker uses a private container, a synthetic approval seal and the approved files from one Git tree.

    python3 -B tools/release-check.py isolated --name delivery-1 tools.adapters.tests.test_delivery_interface=3

Use a new name of at most 40 lowercase letters, digits or hyphens.
The default source is HEAD and requires clean tracked files.
Use `--commit OID` for a specific commit or `--tree OID` for a tree, such as the result of `git write-tree`.
Use a full object ID.
Use `--image sha256:ID` to require a specific resolved image.
The default is two workers and a limit of 1200 seconds per module.
Use `--workers` for one to four workers and `--cap-seconds` for the time limit.
Share a maximum of four active workers with native checks.
Give native work priority.
The isolated command needs no native guard or pause in approvals because it does not read the native approval seal.

Find the plan, worker records and final `isolated.json` under `~/adt-isolated/NAME` in the account home directory.
The command keeps the records of each run.
Remove old result folders when you no longer need them.
Exit 0 means all modules passed.
Exit 1 means a test failed with intact evidence.
Exit 2 means setup, isolation, cleanup or evidence failed and takes precedence over exit 1.
Without a count for each module, the report says `evidence: false`.
The report includes this notice.

    Linux development check. No macOS, integration or release evidence. Process identity uses /proc on Linux.

Only `APPROVED` in `tools/release_check_isolated.py` selects eligible modules and their input files.
Each row gives the test file, input patterns, expected module origins and permitted environment settings.
Only `test_api_service` and `test_operator_daemon_join` select all tracked files under `tools`.
In all other rows, patterns can select only reviewed files such as `tools/adt` or files in `tools/adapters`, `tools/kit_tests` and `tools/relay_engine`.
The service tests inspect the complete set of tools.
The join tests also need `plugins/adt-orchestrator`, `skills`, `shared`, `vendor`, `LICENSE` and `LICENSES`.
They compare the plugin inventory and file modes with the canonical sources before installation.
One Git batch supplies all distinct blobs.
Each path keeps its own mode and digest.

The runner compares the ordered test names with the staged definitions before module setup, class setup or the first test.
It writes `first test started ID` once to `output.log` when the first test starts.
The runner collects orphans that exit during the tests.
It still checks for living orphans after the test process exits.

| Approved module | Tests |
|---|---:|
| `tools.adapters.tests.test_delivery_interface` | 3 |
| `tools.adapters.tests.test_shell_lex` | 8 |
| `test_kit_requirements` | 4 |
| `relay_engine.tests.test_no_bridge_runtime` | 18 |
| `relay_engine.tests.test_store_create_request` | 26 |
| `relay_engine.tests.test_api_service` | 171 |
| `relay_engine.tests.test_operator_daemon_join` | 62 |

Run each of the last two modules alone with one worker.
Use a limit of 900 seconds for the service tests and 600 seconds for the join tests.
For these two modules, the command and `isolated.json` list each accepted worker’s known coverage differences by test name.
These notes do not change the result.

- The service tests check the cache tag on Linux.
  The `tmutil` branch and the two checks for a remaining `.adt/run` folder require macOS.
- The join tests use HTTP for the guarded reply.
  The projects test omits its browser checks.
  The notifier test uses `/proc` for the custodian inventory.
  The browser half of `test_waiver_context_from_real_producer` does not run.
  The image has no `ps`, so cleanup that needs it can fail.
- Keep the native checks, including the checks with a browser and the macOS process checks.

These Engine modules also have a row.
Take the number of tests from the source that you check.
The second column names what the Linux run does not prove.

| Approved module in `relay_engine.tests` | Native run only |
|---|---|
| `test_store_cli` | macOS sync calls, `renameatx_np`, macOS access lists, the ledger path from `F_GETPATH` |
| `test_records_census` | the SQLite library of the Mac |
| `test_seal_secret_messages` | the macOS branches of the disk sync and the backup exclusion |
| `test_seal_worker` | macOS sync calls |
| `test_principal_construction` | |
| `test_draft_shape` | the digit U+16130, which Python 3.11 does not know |
| `test_queue_saga` | macOS sync calls, the volume UUID |
| `test_checkout_route` | macOS sync calls, the process start and boot value from macOS calls |
| `test_xproject_answer_entry` | macOS sync calls, the volume UUID |
| `test_queue_ingest` | macOS sync calls |
| `test_provisioning_claim` | macOS disk sync calls and SQLite full sync settings |

For `test_provisioning_claim`, check all 26 names in order, including `ClaimTests.test_new_team_refuses_every_existing_team`.
Run the 26 tests serially in one process in one private container for this module.
Keep its `/tmp`, `HOME` and `XDG_RUNTIME_DIR` private.
Two tests temporarily change `fixture.PROJECT`.
Keep both clients in the claim race and the full native Mac checks.

`test_seal_secret_messages` runs other test modules inside its one test.
They get no separate credit.
The image has Python 3.11, which gives no warning for a SQLite connection that is not closed.
A native run with Python 3.13 or newer shows such a leak.

For a new module, add a row and have the pair that owns the module review it.
Run the module alone to prove that its row supplies all inputs.
Modules in the same command share the staged files.
Keep all other checks native until a reviewed row and a passing isolated run cover them.

Each additional Engine module needs its own reviewed row and a passing isolated run.
The tests in `test_isolated.Containers` require local Docker with linux/arm64.

In `isolated.json`, `test_overlap` measures the time inside the test suites.
The separate `container_overlap` measures the time between container start and finish.
Only `test_overlap` can show that two suites ran at the same time.
Each record gives the maximum number active at once (`peak`) and the total nanoseconds with at least two active (`ns`).
When an interval is missing or test clocks differ, both records are null and `overlap_reason` gives the reason.

For Adapter, keep the shell portion of `test-adapter.sh` native.
Also keep `test_window`, `test_hook_files` and `test_hooks_cli` native.
Keep `test_connect` and `test_window_key_upgrade` native because they start real followers or processes.
For a pull request or an integrated candidate, a complete set of parts can replace the complete script.
Use a split set only if the order selects it and the integration rules below permit it.
Keep all other native checks unchanged.
See the note on test-adapter.sh in the trap list.
Each release check keeps the complete script.

### Adapter modules with a short Mac list

For a development check, run each of these modules complete on debianHome, with `guarded` and `-v`.
This is a run on the host and not the isolated Docker command above.
Then run its short list on this Mac, with `guarded` and without `--barrier`.
Require every name of the module in the Linux log, no skip and equal seals.

| Module in `tools.adapters.tests` | On this Mac |
|---|---|
| `test_act_contract` | none |
| `test_pre_tool_use` | `KeyFolderTests.test_key_folders_supplied` |
| `test_authority_hooks` | in `GitHookTests`: `test_section_9_git_rows`, `test_reftx_prepared_only`, `test_prepush_every_line`, `test_reftx_new_versus_reachable`, `test_reftx_new_versus_reachable_detached_head`, `test_one_deadline_git` |
| `test_relay_monitor` | `WindowLockTests.test_leader_record_matches_live_process`, `WindowDoorbellTests.test_real_window_path_uses_the_host_record`, `IdleCostTests.test_idle_bound_doorbell_spawns_nothing_per_poll`, `BoundedStatusTests.test_status_bounded_with_hung_ps`, `FifoCallersTests.test_each_unreadable_form_is_a_snapshot_error`, `LandedWindowBindingTests.test_cc_relay_never_rings`, `LandedWindowBindingTests.test_resumed_codex_seat_gets_one_wake`, `ReaderCheckTests.test_real_pipes`, `LocalDoorbellTests.test_holder_results`, `ArmedLineTests.test_encoded_limit_includes_lf`, in `DoorbellExitTests`: `test_window_gone_exits_with_one_line`, `test_unbound_doorbell_still_exits_when_window_goes`, `test_pid_reuse_is_not_alive`, `test_sigterm_cleans_up`, in `ApiFollowerProcessTests`: `test_replaced_follower_preserves_its_exit_with_full_pipe`, `test_closed_stdout_records_transport_failure_and_releases_lock`, in `CodexReaderExitTests`: `test_closed_reader_ends_without_a_relay`, `test_slow_reader_keeps_the_follower` |

These tests use the real macOS form of the process start, `ps`, kqueue, pipes, signals, process groups, the approval folder path, the service identity or the installed Git and shell.
The list of `test_relay_monitor` relies on `test_window`, which stays complete on this Mac.

For development checks, run the complete module on this Mac if a change affects any file in the following list.

- `test_relay_monitor`: `tools/adapters/window.py`, `tools/adapters/window_record.py`, `tools/adapters/doorbell_note.py`, or the signal, wait or output code of `tools/adapters/relay-monitor.py`.
- `test_pre_tool_use` and `test_authority_hooks`: `tools/adapters/authority_hooks.py`, `authority-hook.py`, `pre_tool_use.py` or `hook_files.py` in the same folder, or `tools/relay_engine/approval_seal.py`.

If you are not sure, run the complete module on this Mac.
A test that fails on Linux and passes on this Mac needs a review of its cause and may join the list.
Do not repeat it to get a pass.
When you add or change a test in these modules, say if it needs macOS and update the list.

#### Integration checks

For a pull request or an integrated candidate, use this table instead of the development file list.
Each row includes the test file itself.
For `test_relay_monitor`, the entire `relay-monitor.py` file counts.

| Module | Files for an integration check |
|---|---|
| `test_authority_hooks` | `tools/adapters/tests/test_authority_hooks.py`, `tools/adapters/authority_hooks.py`, `tools/adapters/authority-hook.py`, `tools/adapters/pre_tool_use.py`, `tools/adapters/hook_files.py`, `tools/adapters/window.py`, `tools/relay_engine/approval_seal.py` |
| `test_pre_tool_use` | `tools/adapters/tests/test_pre_tool_use.py`, `tools/adapters/authority_hooks.py`, `tools/adapters/authority-hook.py`, `tools/adapters/pre_tool_use.py`, `tools/adapters/hook_files.py`, `tools/adapters/window.py`, `tools/relay_engine/approval_seal.py` |
| `test_act_contract` | `tools/adapters/tests/test_act_contract.py` |
| `test_relay_monitor` | `tools/adapters/tests/test_relay_monitor.py`, `tools/adapters/window.py`, `tools/adapters/window_record.py`, `tools/adapters/doorbell_note.py`, `tools/adapters/relay-monitor.py` |

The order must name an accepted complete Mac run of each selected module.
The reference commit must be an ancestor of the candidate.
A split run cannot serve as a reference.
Before first use, both Console seats and Adapter must verify the reference run, its commit and the listed files.
The program checks ancestry and requires the same Git type, mode and blob for each file in both commits.
It cannot verify acceptance of the reference run.
If a file is missing or changed, run the complete module on this Mac.
The same rule applies if only the file mode or type changed.
The author of the order must also check the macOS branches in the engine files that the module uses.
If a macOS branch changed or you have any doubt, run the complete module on this Mac.
If a listed test or its expected output changes, review the Mac list with Adapter.
Update the matching data in `tools/adapter_parts.py` in the same change.

### Kit tests and plugin checks

This default applies only to reviewed development checks on this Mac.
By default, use the two container commands and the native Claude check below.
Run the containers concurrently when the order permits it and two workers are available.
Give each container separate evidence and private scratch space.
Use the guard inside each container without a second native guard.
Keep the native Claude check strict.
For a pull request or an integrated candidate, keep both complete native commands unless the short form below applies.
Keep complete native coverage for the guide change itself, earlier locked plans, batch and both release legs.

Create a linked worktree with full Git history under umask 022.
Use a clean checkout.
Verify mode 0644 for each tracked regular file and 0755 for each tracked executable.
The monitor declarations require mode 0644.
Start each command at its root in a fresh shell with `set -e`.
Stop if any setup command fails.
Record HEAD, `git --no-optional-locks status --short` and the SHA-256 digest of the worktree index before each run.
Use `git rev-parse --git-path index` to locate that index.
Keep the common Git directory outside the checkout.
Verify that the worktree points to the correct common directory.

Use local Docker with user ID 501 for the container checks.
The image maps this ID to the home directory `/scratch` in its password database.
The container guard checks its own approval directory below `/scratch`.
Mount both the checkout and the common Git directory read-only.
Some Kit tests need old commits.
One plugin check reads the Git index.
Do not use the copy on debianHome for these commands.
That copy lacks Git history and the index.
An empty Git repository can give a false pass because the index check sees no files.

Set `IMAGE` to the approved immutable image ID.
Before each container command, set `OUT` to a new, empty, writable evidence directory outside both source mounts.
Use absolute paths.
Keep separate records of standard output, standard error and exit status for each command.

Run the Kit tests.

```sh
COMMON="$(git rev-parse --path-format=absolute --git-common-dir)"
docker run --rm --init --pull=never --network none --user "$(id -u):$(id -g)" \
  --tmpfs /scratch:rw,exec,mode=1777 \
  --mount "type=bind,src=$PWD,dst=$PWD,readonly" \
  --mount "type=bind,src=$COMMON,dst=$COMMON,readonly" \
  --mount "type=bind,src=$OUT,dst=/evidence" \
  -e HOME=/scratch -e TMPDIR=/scratch -e PYTHONDONTWRITEBYTECODE=1 -e PYTHONPATH=tools \
  -w "$PWD" "$IMAGE" \
  python3 -B tools/release-check.py guarded --out /evidence/record -- python3 -B -m unittest discover -v -s tools/kit_tests </dev/null
```

Run the plugin checks that do not need Claude.

```sh
COMMON="$(git rev-parse --path-format=absolute --git-common-dir)"
docker run --rm --init --pull=never --network none --user "$(id -u):$(id -g)" \
  --tmpfs /scratch:rw,exec,mode=1777 \
  --mount "type=bind,src=$PWD,dst=$PWD,readonly" \
  --mount "type=bind,src=$COMMON,dst=$COMMON,readonly" \
  --mount "type=bind,src=$OUT,dst=/evidence" \
  -e HOME=/scratch -e TMPDIR=/scratch -e PYTHONDONTWRITEBYTECODE=1 -e PYTHONPATH=tools \
  -w "$PWD" "$IMAGE" \
  python3 -B tools/release-check.py guarded --out /evidence/record -- python3 -B tools/check-generate-plugins.py --without-claude </dev/null
```

Run the Claude check under the strict guard on this Mac.
Use the registered checkout for acceptance.
The validator needs a Git root.
For this check alone, a private copy without a Git root needs one empty `git init` at its root.
Verify the absolute Claude executable from PATH against the approved validator before the run.
Keep PATH unchanged.
Replace `<run>` with a unique identifier for the evidence directory.

```sh
CLAUDE="$(python3 -B -c 'import os, shutil; print(os.path.realpath(shutil.which("claude")))')"
CHILD_HOME="$(mktemp -d "$HOME/.cache/adt-claude-home-XXXXXX")"
PYTHONDONTWRITEBYTECODE=1 python3 -B tools/release-check.py guarded \
  --out "$HOME/.cache/adt-claude-proof-<run>" -- \
  /usr/bin/env HOME="$CHILD_HOME" CLAUDE_BIN="$CLAUDE" \
  python3 -B tools/check-generate-plugins.py --claude-only </dev/null
```

After the run, you can remove the new private home directory of the child.
Do not inspect its contents.
Keep the evidence directory.

Compare HEAD, `git --no-optional-locks status --short` and the digest of the index before and after.
Require unchanged values, equal guard seals and exit zero for each command.
Require no skipped test and no output line that starts with `FAIL`.
On any failure, stop and retain all evidence.
Do not repeat a command to obtain a pass.

#### Short native checks for Kit integration

Only a later ordinary pull request or integrated candidate can use this exception.
The order must select it before the first run.
Some macOS faults can first appear in the release check because the other Kit tests run only in the container.
Keep every other applicable check, including the native generator checks.
The two-host module rule does not cover these commands.

Use the merge that introduced this rule as the first reference.
Require the exact merged tree to have accepted complete Kit and checker results in the container and on this Mac.
Require both short commands to match those native results on the same tree.
For the complete native Kit reference, use the discovery command below without the 32 `-k` pairs.
Keep `-v`, the same environment and input redirection.
This counts as the complete native Kit run.
Do not repeat the trap example.
Require the two full verbose Kit streams to agree, including descriptions, order, counts and OK.
Ignore only elapsed seconds on the test count line.
Use the retained full results for comparison.
Only another merge with the same proofs can replace the reference.
The order names the reference commit and tree, command, environment, input and output digests, host tools, immutable image and approved validator.

Compare the whole candidate with its reference ancestor, including merged and generated changes and file modes.
Keep both complete native checks if any of these inputs changed or if you are unsure.

- Any file under `tools/kit_tests`, the iTerm launcher, window, monitor, hook, account, service fixture or seal behavior.
- The CLI entry points, their imports, parsing, lint, reference output, `llms-install.md`, executable examples or selection rules.
- Commands extracted by `TestAlphaEngine.test_documented_command_paths_parse` from any of its sources.
  Compare occurrences in order per file before combining identical paths.
  Unrelated prose alone does not trigger full coverage.
  Still check the Everyday text, guide examples and trap list.
- Generators, checker, guard, imports, execution environment, modes, links, filesystem behavior, locale, time zone, image or validator.
- Git settings, index rules or historical inputs used by `test_kit_b_rulebook.py` and `test_kit_stage_a.py`.
  Verify both pinned commits, all referenced objects and the absent paths.

Run the two complete container commands above on the candidate.
Use the registered checkout for native checks.
Use fresh private output and temporary folders for each command.
Keep the reference environment, including the interpreter, PATH and bytecode settings.
Use the strict guard without a barrier.
Keep both complete native checks for any unverified input before launch.
Never use the short form to establish its own reference.

1. Require all 528 Kit IDs once in reference order.
   Hash the UTF-8 IDs with one LF after each ID.
   Require SHA-256 `41bba106e8b9fa6e51170d65f1f2057c48ed9e20bd4864c58a9d31d17d87cf37`.
   Require empty standard output and the complete verbose reference on standard error, including descriptions and OK.
   Ignore only elapsed time in the test count line.
2. Verify the 32 literal IDs after `-k` in command order against SHA-256 `bb80908161db56df49622bb2fc40c4c7f15c9f8fe92dedf9eb5d939171560796`.
   Each literal ID must match exactly one full ID by substring.
   Use a new `OUT` and this command.

```sh
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=tools python3 -B tools/release-check.py guarded --out "$OUT/guard" -- python3 -B -m unittest discover -v -s tools/kit_tests \
  -k test_kit_b_authority_docs.TestJoinedDelivery.test_reconnect_routes \
  -k test_kit_engine.TestAlphaEngine.test_public_command_paths_parse \
  -k test_kit_grant_text.TestTemplateAdmission.test_direct_impl_needs_membership \
  -k test_kit_grant_text.TestTemplateAdmission.test_membership_gives_no_authority \
  -k test_kit_grant_text.TestTemplateAdmission.test_missing_issuer_needs_a_new_request \
  -k test_kit_grant_text.TestTemplateAdmission.test_refusal_files_and_recovery \
  -k test_kit_grant_text.TestTemplateAdmission.test_revised_file_with_new_name \
  -k test_kit_grant_text.TestTemplateAdmission.test_standalone_operator_issue \
  -k test_kit_grant_text.TestTemplateAdmission.test_template_b_ref_exists_at_submission \
  -k test_kit_grant_text.TestTemplateAdmission.test_template_d_delegation_reaches_impl \
  -k test_kit_iterm_seats.RealShellCase.test_boot_commands_are_broken \
  -k test_kit_iterm_seats.RealShellCase.test_boot_launcher_controls \
  -k test_kit_iterm_seats.RealShellCase.test_boot_pane_through_the_landed_seam \
  -k test_kit_iterm_seats.RealShellCase.test_long_command_keeps_the_words \
  -k test_kit_iterm_seats.RealShellCase.test_no_boot_path_as_key_operand \
  -k test_kit_iterm_seats.RealShellCase.test_prompt_quoting \
  -k test_kit_iterm_seats.TestCallerFacts.test_failed_load_is_unreadable \
  -k test_kit_iterm_seats.TestCallerFacts.test_load_writes_no_bytecode \
  -k test_kit_iterm_seats.TestCallerFacts.test_process_reader_with_a_stand_in \
  -k test_kit_iterm_seats.TestCallerFacts.test_window_load_in_every_tree \
  -k test_kit_iterm_seats.TestItermProcess.test_process_text_asks_for_no_arguments \
  -k test_kit_iterm_seats.TestItermProcess.test_process_text_failures \
  -k test_kit_iterm_seats.TestItermProcess.test_process_text_with_a_stand_in \
  -k test_kit_iterm_seats.TestProgress.test_progress_pipe_keeps_only_complete_lines \
  -k test_kit_iterm_seats.TestQuoting.test_prompt_reaches_the_client_unchanged_through_interactive_zsh \
  -k test_kit_new_team_claim.TestNewTeamClaim.test_prompt_claim_on_the_service \
  -k test_kit_retire_tools.TestColdInstall.test_battery_runs_no_old_linter \
  -k test_kit_retire_tools.TestColdInstall.test_cold_install_without_linter \
  -k test_kit_seat_replies.TestSeatReplies.test_cross_project_lines \
  -k test_kit_setup_sheet.TestSheetHook.test_boot_read_passes_hook \
  -k test_kit_setup_sheet.TestSheetHook.test_key_controls \
  -k test_kit_setup_sheet.TestSheetHook.test_sheet_commands_pass_hook </dev/null
```

3. Require empty standard output.
   Match standard error to those 32 native records in order, the 32-test summary and OK.
   Include all descriptions.
   Ignore only elapsed seconds on the test count line.
   Run the native Claude command above with a fresh child home.
   Require exactly the reference validator identity and Claude pass lines.
   Insert those two lines before the final coherence line of the 46 container lines.
   Require an exact match with the 48 native checker lines and empty checker error streams.
4. Require zero exits, unchanged sources, index and seals, and verified cleanup of owned groups, containers and temporary paths.
   Stop on any difference, skip, warning or failure.
   Keep all evidence and do not repeat a failed command.

The lane that adds, removes or renames a Kit test must update the counts, names, command and both digests in the same change.
Review the full list and the native selection again.
Require complete checks until a new reference qualifies.

## Ordinary batch driver

On debianHome, run the changed test modules, every test module that imports a changed module, and every trap-list target for a changed path, leaving out the modules the release check excludes.
Always run every whole-tree scanner, including the census, registry and inventory tests and both generator checks, regardless of what the importer selection picks.
If changed paths cannot be mapped with certainty, run the whole kept roster once on debianHome and record why in the batch note.
On the main Mac, run only the named macOS witnesses, such as the Adapter shell suite and launch or host-environment checks that Linux cannot cover.
Both full legs run only at the first combined integration of the remaining stages and at the alpha release candidate.
Those milestones use `release-check.py full` with its existing verdict rules.

Attribute a red to the code site its failure names, not the failing test's file.
When the site is in one member's code, remove that member and have the Tests Planner reissue the note and rerun the rest from the top under the rerun grant.
A red that names no member's code, or a listed test failing at its recorded signature, goes to Quarantine and does not stop the batch once classified.
When the site cannot be named, stop and report to the Tests Planner and root.
Nothing is rerun past a red.

For a stage specified by an admitted batch, invoke `python3 -B tools/release-check.py batch STAGE --file MANIFEST.json --out OUT` from its dedicated linked worktree.
Use the same manifest and evidence path for every stage, and keep `OUT` under the operator's home and outside the worktree.
The staged driver orders `assembly`, `admission`, `mac`, `entry` and `full`, but the ordinary cadence does not call for a Docker entry pass or the full legs.
Admission finds Claude Code using the caller's `CLAUDE_BIN` or `PATH` and records the resolved executable for subsequent stages.
For macOS discovery witnesses and for single-module entry runs when the stage is invoked, require a clean final unittest status on stderr, with at least one test and no skips or expected failures.
Reuse a debianHome result in place of repeating the whole engine roster on debianHome before the Mac claim only when its tree is exactly the batch tip's tree and its environment, image, selector and outcome all match.
If an interrupt or low disk space stops `full`, the driver gives the full runner time to stop its own steps and labelled container before escalating.
The separate `native` stage needs the sealed assembly and a grant for the configured host.
Run staged `report` only when all six stage receipts exist and pass, not for ordinary batches that omit stages.
The operator claims and releases test hosts through the existing relay process, outside this command.
A failed stage is sealed as stopped and is never overwritten or accepted as input.

The JSON file names the full base OID, members in replay order, each predicted replay tree, selectors, native base evidence, and immutable local image ID.
For example, the object shape is:

```json
{
  "base": "<40-hex base commit>",
  "members": [{"name": "member-label", "donor": "<40-hex donor commit>", "tree": "<40-hex replay tree>"}],
  "entry_modules": {"relay_engine.tests.test_addresses": ["member-label"]},
  "kit_modules": ["test_kit_b_rulebook"],
  "native_base": "/absolute/path/to/sealed/native-base",
  "native": {"host": "debianHome", "expected": {"os": "Linux debian 13 x86_64", "python": "3.13.5", "git": "git version 2.47.3", "uid": 1000}},
  "image": "sha256:<64-hex local image ID>",
  "differences": {}
}
```

Omit unchanged differences.
The options are `adapter_shell` (default true), `mac_generator_fixture` (default false unless a generator script changed), `workers` (4), `cap_seconds` (1500), `removed_steps`, `native_added_steps`, and `full_added_steps`.
The three difference lists default to empty.
Native list entries are group/module names, such as `engine/test_retired`.
Full list entries are the existing full check's step IDs, such as `relay_engine.tests.test_new`.
The full stage invokes the existing ordinary full check without changing its step table, exclusions, or verdict rules.
A batch report is ordinary integration evidence, not a release verdict.

### Native cadence stages

Use the native stages for a batch note that names `debianhome` and `mac-witness`.
Use a clean Git checkout of the exact tip and set umask 022 before making the checkout.
Do not mark files assume-unchanged or skip-worktree.
Use a checkout with no untracked or ignored modules under `tools/`.
The manifest uses this shape:

```json
{
  "tip": "<40-hex tip>",
  "linux": ["relay_engine.tests.test_addresses"],
  "mac": ["test-adapter.sh", {"selector": "tools.release_check_tests.test_batch", "python": "/absolute/path/to/python3"}]
}
```

Set `linux` to `"kept"` to run the whole kept Linux roster.
The Linux stage adds its census, registry, inventory, and generator checks to either selection.
The Mac stage runs only the named witnesses.
Use an absolute interpreter path for a witness that requires a specific Python.

On debianHome, set `RELAY_ENGINE_ACL_DIR` to an owned directory with working default ACLs.
Keep the checkout and output under `~/remote-work/` on debianHome.
Run from the checkout on each host:

```sh
python3 -B tools/release-check.py batch debianhome --seat SEAT --file MANIFEST.json --out LINUX_OUT
python3 -B tools/release-check.py batch mac-witness --seat SEAT --file MANIFEST.json --out MAC_OUT --linux-evidence COPIED_DEBIANHOME_DIR
```

Copy the complete sealed `LINUX_OUT/debianhome` directory to the Mac and use its local path for `--linux-evidence`.
The Mac stage checks the seal and manifest and reads the upstream stage status.
It does not interpret another stage's step logs.
Each step retains its command, output, exit code, and timed stderr lines.
The Mac stage records sleep and wake in the power log.
If a step raised a stop, a later power fault does not change the stop.
The power receipt records the separate fault.
Inspect `stage.json` for the final result and stop kind.
Send a verified red to the existing batch classification process.

#### Host claims

Keep using WIDE QUIET to request a slot.
Use the holder's seat for `--seat`.
The native driver waits for the host lock before it runs preflight or starts a step.
An interrupt during that wait does not acquire a claim.
Do not remove the lock file.

The host writes `claims.jsonl` under `~/remote-work/host-claims/` on debianHome or `~/.adt-evidence/v3/host-claims/` on macOS.
Each claim has one row with its ID, seat, tip, stage, plan hash, output path, start, end, and exit.
The driver appends the complete row with a newline and syncs it to disk.
Steps do not inherit the lock.
The checkout guard refuses untracked or ignored modules and packages that the checkout root could supply to a step.
The checkout root stays on the import path for the tracked `tools` namespace.
The checkout guard rejects every untracked or ignored `.pyc` in the checkout, including files in `__pycache__`.
From the checkout root, remove untracked bytecode in caches or under `tools/` with `git ls-files --others -z -- ':(top,glob)**/__pycache__/*.pyc' ':(top,glob)tools/**/*.pyc' | xargs -0 rm -f --`.
The guard also rejects untracked or ignored links to package directories under `tools/`.
The driver records a dedicated group leader in `active.json` before it releases the step to run.
The group leader stays alive after the workload exits so a later driver can identify the group.
The driver stops the group and checks that no live member remains before it continues.
The step's `group.json` records each live leftover member's PID and command before cleanup.
The stage lists steps with leftovers, even when they pass.
A process that leaves the step session with `setsid` escapes group cleanup.
If that process keeps stderr open, the step stops as incomplete unless its unittest receipt proves a verified red.
The step receipt records held stderr beside the verified red when both occur.
A root folder without `__init__` can still satisfy an optional namespace import.
Compare the row's tip, stage, and plan hash with the sealed `stage.json` under the recorded output path.
The stage receipt has its own start and end, plus its status and any stop.
The claim row separately records the seat and the process exit.

If the driver dies, the operating system releases its lock.
Leave a valid `active.json` for the next driver to reconcile under the lock.
The next driver stops any recorded live step group before admitting a new claim.
The driver checks the leader's start time in UTC and its claim token before it signals a recovered group.
If the inventory fails or the recorded leader does not match, the driver refuses the claim without sending another signal.
A pre-`4cf9bfef` record can fail recovery on locale or time zone, which the `leader_start` format and local and UTC `ps` output can help identify.
Under the existing host lock, inspect that group with `ps` in the record's original time zone and locale.
Stop the group only if you verify ownership, or wait for it to exit before you retry the claim.
For a persistent refusal, acquire the existing host lock before inspecting the recorded group.
Read the recorded group ID, leader start time, and token from `active.json`.
Compare them with an independent process listing.
Stop only a workload whose ownership you can verify.
If ownership remains uncertain, leave the group untouched and wait for it to exit.
Leave the claim record for the next driver after you check that no live member remains.
If `active.json` lacks an end, the driver records the prior row with null end and exit.
The driver adds the prior ID to the new row's `previous_missing_end` field.
If the log already contains the active row at its tail, the driver does not append it again.

If the last log row is damaged, stop new claims on the host.
Acquire the existing lock before repairing the ledger.
Save copies of `claims.jsonl` and `active.json` before changing either file.
Remove only the damaged last row if a valid `active.json` can supply it.
Leave `active.json` for the driver to recover the row on its next claim.
If there is no valid recovery record, report the missing evidence before resuming claims.

Keep WIDE START and WIDE END until the harness lands and a real batch uses it successfully on both hosts.
After that, the claim log replaces WIDE START and WIDE END for native harness runs only.
Runs outside the harness still use both relays.

## Quarantine

Each batch note and builder reads this list at the tip.
Each entry records the unittest ID, the failure's signature line, the date added, and the relay or plan that owns the fix.
The list holds at most five entries.
A sixth finding that would enter Quarantine stops the batch for the Tests Planner and root to resolve.
Remove an entry in the commit that lands its fix and run the whole test module in that commit's verification.
A quarantined test still runs and its result is reported alongside the batch's other results.
Quarantine only changes whether the recorded failure blocks the batch.
Classify each FAIL or ERROR block in the unittest output on its own; one test can print several blocks, one for each failing subtest and one for each error in setup or cleanup.
A block's unittest ID is the dotted name in parentheses on its header line; subtest parameters after it do not change the ID.
A block's exception line is the first line after its Traceback (most recent call last): line that does not start with a space; every frame line, the File line, its source line and any ^ or ~ marker line, starts with a space, and later message lines and notes are not part of it.
An entry matches a block only when the block's header line starts with FAIL:, the first line after the block's dashed separator line starts with Traceback (most recent call last): and no later line in the block starts with it, the block's unittest ID is the entry's, its exception line starts with AssertionError:, and a regular-expression search of the entry's signature finds a match in that line.
Every block that no entry matches is red.
A test that runs on one host by design and skips elsewhere by its own guard is not a quarantine entry.
Run it on its designated host at the milestone full runs, and name it as a batch witness on that host when a member's changed paths reach it.

| Unittest ID | Failure signature | Date added | Owner item |
| --- | --- | --- | --- |

## The release check

The check never builds or pulls the release image.
It resolves the local tag, then starts each Linux container by the resolved immutable image ID with `--pull=never`.
Use `full --image sha256:<64 lowercase hex digits>` to require the same ID on the host Linux leg and in the macOS leg's Docker tests.
If the tag does not resolve on the native platform, or it resolves to a different ID than the pin, the Linux leg stops at setup and the macOS `release_check_tests` step fails at class setup.
Use `python3 -B tools/release-check.py image show` to see the lookup record.

A separately authorized image build uses `python3 -B tools/release-check.py image build --operator-verified-absent --out DIR`, where `DIR` is a new directory under `$HOME`.
Verify the tag's absence on the live image store before using the flag.
The command refuses a resolving tag and keeps the verification statement and lookup in `before.json` before it starts the write, then records the outcome in `after.json`.
If an idle Docker client hides an existing image and the caller confirms absence, the build can replace the image behind that tag.

Use the release check at the first combined integration of the remaining stages and at the alpha release candidate:

    python3 -B tools/release-check.py full --out <a directory under $HOME>

It runs every step on two legs side by side: `mac` on this host and `linux` in a Docker container built from `tools/release-check.Dockerfile` (Python 3.11, linux/aarch64 on this machine).
Each leg is cut at 30 minutes, and anything unfinished at the cap counts as failed.
A failure on either leg fails the check, and the runner never turns a failure green.
The results go to `<out>/release-check.json`, with one `results.json` per leg; `--out` must be under `$HOME`, since macOS purges `/tmp` and `/var/folders`.
Each leg's `results.json` records the runner's soft and hard open-file limits as `open_files`, read before the first step, since a test that opens many descriptors depends on them.
At the release head, add `--release`, which requires both legs, a cap of at most 1800 seconds per leg, and an exact match to the reviewed exclusion paths, reasons and omitted steps.
A mismatch or uncovered discovered unit stops the run before either leg starts.
The release summary records `release`, `cap_seconds`, the legs run and the validated literal exclusions also written to the Linux plan and both leg results.
Every `test_*.py` under `tools/` is a discovered unit, so a new test module or directory refuses the start until a step runs it or the exclusion table names it.

### After a SIGKILL

An interrupt (Ctrl-C, SIGTERM, SIGHUP) stops every step and the container and writes results, but a SIGKILL of the runner itself cannot run that stop path: its running steps and its linux container keep running, and no `release-check.json` or `results.json` is written.
Two files exist from the start: `linux/container.json` holds the run's container label, and each leg's `started.jsonl` holds one line per started step (`id`, `pid`, `marker`).
List what the killed run left (set `OUT` first):

    OUT=<the run's --out directory>
    docker ps -q --filter "label=$(python3 -B -c 'import json, sys; print(json.load(open(sys.argv[1]))["label"])' "$OUT/linux/container.json")"
    python3 -B -c 'import json, sys; [print(row["pid"], row["marker"]) for row in map(json.loads, open(sys.argv[1]))]' "$OUT/mac/started.jsonl"

Stop each listed container with `docker stop <id>`.
For each `<pid> <marker>` line, check the group still runs that step (`ps -o pid,pgid,command -g <pid>`), stop it with `kill -TERM -- -<pid>`, which also reaches its members whose environment macOS hides, then stop by pid anything still carrying the marker, as listed by `ps -E -ww -o pid=,command= -U "$(id -u)" | grep -F "ADT_RELEASE_STEP=<marker>"`.

If SIGKILL stops the bounded `guarded` runner, it cannot write its after-record or stop its child session.
Read the child PID, process group ID and command from `guarded-child.json` in the evidence directory.
Set `OUT` to the bounded run's evidence directory.
Set `PGID` with `PGID=$(python3 -B -c 'import json, sys; print(json.load(open(sys.argv[1]))["pgid"])' "$OUT/guarded-child.json")`.
Use `ps -o pid,pgid,command -g "$PGID"` to check that the recorded group still runs that command.
If the group does not match or the receipt is absent, do not signal an unverified group.
Stop the verified group with `kill -TERM -- "-$PGID"`.

## Trap list

Each line names changed paths whose dependent tests live elsewhere, so a run of only the obvious modules would miss them.
Every row uses one rule: a test module or check is listed when its own code reads the row's path, or when it imports a helper or loads a script whose code it uses does; modules the release check excludes are left out.
The rows were measured on the tree against the v3 test audit's reverse map.

- `skills/**`, `shared/**`, `vendor/**`, `LICENSE*`, `tools/generate-plugins.py` → `test_e2e_chain`, `test_cold_install`, `test_version`, `check-generate-plugins.py`, `generate-plugins.py`, `tools/kit_tests`
- `plugins/**` → `test_version`, `test_e2e_chain`, `check-generate-plugins.py`, `generate-plugins.py`, `tools/kit_tests`
- `tools/relay_engine/*.py` → `test_version`, `test_e2e_chain`, `test_cold_install`, `test_relay_monitor`, `test_strings_gate`, `test-adapter.sh`, `check-generate-plugins.py`, `generate-plugins.py`, `tools/kit_tests`
- `tools/relay` → `check-generate-plugins.py`, `test-adapter.sh`, `test_relay_monitor`, `tools/kit_tests`
- `tools/**/*.py` → `test-adapter.sh`
- `tools/**` → `check-generate-plugins.py`, `test_identity_matrix`, `test_version`
- `tools/adapters/**` → `test-adapter.sh`, `check-generate-plugins.py`, `generate-plugins.py`, `tools/kit_tests`
- `tools/relay_engine/errors.py`, `tools/relay_engine/strings.py` → `test_errors`, `test_strings_gate`, `test_api_registry`
- `tools/relay-engine-fixtures/**` → `test_bootstrap_tools`, `test_draft_shape`, `test_draft_shape_admission`, `test_draft_shape_lint`, `test_finding_tags`, `test_fold_contract`, `test_history_audit`, `test_human_gate`, `test_jcs`, `test_judging`, `test_judging_agreement`, `test_lint_relay_root_record`, `test_migrate`, `test_plan_contract`, `test_plan_shape_warnings`, `test_projections`, `test_root_lint_corrections`, `test_routed_notice`, `test_rules_order`, `test_show_diagnostics`
- `tools/measure-plan-shape.py` → `test_plan_shape_warnings`
- `tools/relay_engine/tests/test_api_service.py`, `tools/host_coverage.json` → `tools/release_check_tests/test_integration.py`
- `README.md`, `llms-install.md`, every other README.md outside the top-level plugins and docs folders and outside any folder whose name starts with a dot, `CHANGELOG.md`, `tools/TESTING.md`, `tools/check-generate-plugins.py` → `tools/kit_tests`

Notes on the entries:

- The `tools/**/*.py` row has one exception.
  It applies only to edits of existing Python tests or helpers in `tools/release_check_tests` or `tools/kit_tests`.
  Run these three methods of `tools.adapters.tests.test_seat_record.SeatRecordTests` in place of `test-adapter.sh`.
  1. Check sign-in with `test_every_sign_in_caller_writes_the_seat_record_first`.
  2. Check record removal with `test_no_record_removal_outside_restore`.
  3. Check the reader list with `test_only_two_adapter_tests_read_all_tools`.

  Report that you did not run `test-adapter.sh`.
  Keep all other applicable rows, all whole-tree scans, both generator checks and `check-generate-plugins.py`.
- Run the full `test-adapter.sh` for a new file, removed file, renamed file, mode change or type change.
  Run it if coverage is unclear or for a combined integration.
  Run it on the combined tree before a pull request and for each release candidate.

- The parts of `test-adapter.sh` can replace the complete script in an ordinary run whose order selects them.
  This includes a combined integration and the combined tree before a pull request.
  Keep the complete script for `full`, `batch`, each release check and each change that edits the script.
  The checker accepts only a complete set of all parts.
  For a development check of single modules, use the selection rules for ordinary runs and not this checker.
  The following procedure is the default when you omit `--select FILE`.

  1. Run `python3 -B tools/adapter_parts.py plan --out OUT`.
     It prints the commands of this tree.
     If it has no shell reference for this script, use the complete script.
  2. Run `python3 -B tools/adapter_parts.py bytecode --out OUT before`.
     Then run each printed command once, in order, on the unchanged checkout.
     The commands can be divided into turns.
     Release the approval folder between two turns.
     Repeat the bytecode command with `client` after part 2 and before part 3, and with `after` when all parts ended.
     Let no other writer use `tools` in this checkout between the first and the last record.
  3. Run `python3 -B tools/adapter_parts.py check --out OUT`.
     Accept the set only with exit 0.

  For a split set, replace the default procedure with the following steps.
  `OUT` is the folder on this Mac and `SERVER_OUT` is the folder on debianHome.
  Use the strict guard on both hosts without `--barrier` or `--private`.
  Keep the checkout unchanged throughout the set.
  Use a new `OUT` outside the checkout and `/tmp`.
  Keep `FILE` outside the checkout.

  1. Prepare a JSON file `FILE` with exactly three fields.
     Set `tree` to the candidate Git tree ID.
     Set `server` to an object with `host` (`debianHome`), `user`, `path` (the exact server PATH), `repo` and `out`.
     Set `repo` and `out` to separate absolute paths in the assigned area for the source copy and `SERVER_OUT`, respectively.
     Set `modules` to an object keyed by the full names of one to four eligible modules, such as `tools.adapters.tests.test_authority_hooks`.
     Each value must contain exactly `reference` and `record`.
     Use the full reference commit ID and the SHA-256 of the accepted run’s `plan.json`, respectively.
  2. On this Mac, use `python3 -B tools/adapter_parts.py plan --out OUT --select FILE` instead of the default plan command.
     The first line of standard output gives the SHA-256 of the new `plan.json`.
     Record this value as `DIGEST` in the order or its verified handoff before the first server command.
  3. Copy the exact candidate files to the server source folder with their recorded modes.
     Keep the runner stamp, Git metadata and evidence outside this folder.
     Copy `plan.json` to `SERVER_OUT`.
     Verify its digest.
     On debianHome, use Python 3.13 or later.
     Run each printed server command once from the source copy.
     For example, part 4 uses `python3 -B tools/adapter_parts.py server --out SERVER_OUT --plan DIGEST 4`.
     Use the printed part number from 4 through 7.
     Each command runs the complete module and must exit 0.
     Never repeat a failed or interrupted server half in the same set.
  4. Copy each `NN-linux` folder to `OUT` on this Mac and verify the file digests.
     Keep `host.json`, the guard records, the witness and both streams.
     For each split attempt on either host, keep stderr in `log` and stdout in `stdout`, even when empty.
     Add `--plan DIGEST` after `--out OUT` in each `bytecode` command and in `check`.
     Run the `before` check of all server records on this Mac.
     Require exit 0 before the first Mac part.
  5. Run the printed Mac commands once in order, with the same `client` and `after` checks as above.
     A selected module runs only its Mac list here.
     Run all other parts in full on this Mac.
     A split part 6 has no Mac command or Mac attempt folder.
     Finally, run `check` and require exit 0 for the complete set.
     A good result on one host cannot replace a missing or failed result on the other.

  For either procedure, stop at the first failure or interruption.
  Do not repeat a part and do not change to the complete script in the same run.
  Only a Mac part can have a second attempt, and it needs a separate order for that part.
  Its first attempt had exit 0 inside and exit 2 from the guard.
  Its result has the matching seal_stop, and its only difference is one changed time (mtime_ns) below projects in the approval seal records.
  All other checks of this part are good.
  Then run the second attempt from `plan.json` once.
  Run the client group, `test_authority_hooks`, `test_pre_tool_use` and `test_act_contract` alone.
  Do not run the client group or `test_relay_monitor` beside a check that lists `/tmp` or watches the whole account.
  The server command removes its two temporary loader folders, including after a loader error.
  Keep all other records after a stop.
  The owner of the server run must verify the copied folders on this Mac.
  Wait for `check` to finish.
  Only then can that owner remove the server’s private roots, source copy and `SERVER_OUT`.
  On this Mac, the owner removes the private root and `OUT` when the evidence is no longer needed.

- A new or removed engine module also changes the engine roster (`version.py` `ROSTER`) and `LOCKED_ENGINE_SET` in `check-generate-plugins.py`, which those tests compare.
- A new error code also joins `_CODE_VALUES` (`tools/relay_engine/strings.py`), the all-members list the string gate checks.
- A change to the legacy error registry (`errors.ERRORS`, `errors.ERROR_VARIANTS`, `errors.POLICY_CODES` or `strings._CODE_VALUES`) moves the digest that `test_api_registry`'s `test_legacy_registry_unchanged` pins, so the change updates that pin in the same commit.
- Engine modules and `tools/adapters/` ship into `plugins/` (`generate-plugins.py` `ENGINE_SET` and `TOOLS_SET`), so a change there also needs regenerated plugins and `generate-plugins.py --check`.
- The `tools/**` row names the modules that copy the whole `tools/` tree, so they are not repeated on the other rows.
- `test_cold_install` reads `skills/` through `ruled_manifest`, which it imports from `test_e2e_chain`, and `test_version` reads `skills/`, `shared/`, `vendor/` and `LICENSE*` through the generator's `generate_tree`.
- The `tools/kit_tests` target is the Kit tests' directory, run as one command: `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=tools python3 -B tools/release-check.py guarded --out "$HOME/.cache/adt-kit-proof-<run>" -- python3 -B -m unittest discover -s tools/kit_tests`.
  For the reviewed integration exception only, use “Short native checks for Kit integration” above instead of this native Kit command and the full native checker.

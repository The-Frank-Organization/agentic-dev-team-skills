---
name: iterm-seats
description: Use when the operator asks to open a v3-engine project's seats in iTerm, one tab per team and one pane per seat, or to open one team or one seat again after a crash.
---

# iTerm Seats

Use this skill when the operator asks you to open the seats of a v3-engine project in iTerm.
The script `iterm_seats.py` in this skill's folder does the work.
It uses only the Python standard library and drives iTerm through `osascript`.

The script reads one seat file and checks iTerm for the window selection.
It calls no daemon and no relay command, and it writes no file.
It never opens, reads, copies or prints a key file or a boot file, and it never lists a folder.
It never registers, issues, replaces or unseats a seat, and it never files a relay.

## The seat file

The operator or the top Planner keeps the seat file.
Its first line is `project PROJECT`, which names the v3 project.
Use this format for the seat list.
Each other line is a key row or a boot row.
A key row is `ADDRESS KEY_PATH SKILL`.
`adt seat claim` and `adt seat replace-top` print the address and the key path.
Write the row as that printed line, then a space and the role skill of that seat.
A boot row is `ADDRESS BOOT_PATH SKILL RELAY_ID`.
`adt seat issue` and `adt seat replace` print the address and the boot path.
Write the row as that printed line, then a space and the skill you passed with `--skill`, then a space and the relay id you passed with `--boot`.
Write every row with your file-edit tool, never with a shell command.
Never open a key or boot file to fill a row.
After `adt seat replace`, replace that seat's row in one edit with a new boot row: the new printed line, the skill and the new relay id.
ADDRESS has the form `TEAM.ROLE@PROJECT`, as the engine prints it.
Each path must be absolute and contain no whitespace.
A printed path with a space cannot be a row, and a boot path with a character that needs shell quotes cannot be a row either.
The table then leaves that seat out.
Offer a start by hand only if one of these two path limits is the boot row's only fault.
Only for a boot path with one of these two limits, give the operator this start line, for a fresh session in the project folder: `Read BOOT_PATH. Use the skill on its first line. Run the command on its third line. After the command on the third line exits 0, run the command on the fourth line. It reads relay RELAY_ID, which must be TO ADDRESS.`
A key row with a space stays left out, as today, and gets no start by hand.
Correct every other left-out row.

The file can also contain one `choice ADDRESS key=value ...` line per seat.
Use the full address, including `@PROJECT`.
Use only `make`, `model`, `effort` and `mode`, each at most once.
For example, `choice v3-kit.planner@PROJECT make=codex mode=stock` saves one choice.
Never save `mode=bypass` without confirmation for that address and client.
Include `make` on the same line as `mode=bypass`.
Do not save `all`, `in`, `out` or an order in a choice line.
A new seat without a choice starts with Claude in stock mode.
A choice for a left-out row has no effect.
An older script treats a choice line as malformed and can start Claude in stock mode.
Use the script that shows the confirmed flag for each seat.

Blank lines and lines that start with `#` are skipped everywhere, also before the first line.

```text
project PROJECT
v3.orchestrator-planner@PROJECT KEY_PATH_PRINTED_FOR_THIS_SEAT adt-orchestrator:orchestrator-planner
v3-kit.planner@PROJECT BOOT_PATH_PRINTED_FOR_THIS_SEAT adt-orchestrator:pair-planner RELAY_ID_PASSED_WITH_BOOT
```

These lines give no pane, and the table shows each one as left out with its reason:

- a line whose project is not the file's project: "other project";
- a line with a retired role word, `pair-planner` or `pair-implementer`: "retired role word";
- a line whose path is not absolute: "relative key path", because each pane starts in the repository folder;
- a boot row with no relay id: "boot row needs its relay id";
- a boot row whose relay id is not a canonical lower-case UUID: "boot row relay id is not valid";
- a boot row whose path needs shell quotes: "boot path needs shell quotes";
- every line of an address that the file names more than once: "repeated address", so that an old key never opens a pane;
- any other line that does not parse: "malformed line N".

## Where each seat goes

The role words are the engine's: `planner`, `implementer`, `reviewer`, and the orchestrator, master and domain pairs.

1. Each team gets one tab, titled with the team.
   Teams that hold a master role come first, then teams that hold an orchestrator role, then the other teams in the confirmed team order.
2. A team `TEAM-b` whose only seat is `implementer` is the second builder of team TEAM, when TEAM is in the file.
   Otherwise `TEAM-b` is a team of its own.
3. In every tab, the right column holds the planners.
   The left column holds, top to bottom, the reviewers, the first builder, then the second builder.
   A tab with planners only, or with no planner, puts its seats in one full-width column.
4. The last tab is a plain shell in the repository folder.

The table and the layout show each placed seat's address without `@PROJECT`.

The skill adds new tabs to the iTerm window that the operator chooses, or opens a new window when the operator asks for it.
It never changes a pane that existed before the run.
Tab titles and pane names follow what the shell or client sets, so the confirmation table and the printed layout are the record of which pane holds which seat.

If the iTerm setting "Enable multi-server daemon" is off, iTerm can run copies of itself, and the script cannot check an existing window. If the script refuses the chosen window because more than one iTerm process runs, stop and tell the operator. Use window new only if the operator chooses it and confirms a new table.

## Procedure

1. Ask the operator for the seat file path, and for any relay that every seat must read, for example a resume notice.
2. Use the repository folder for `REPO`.
   For a full launch, show the table with this command.
   `python3 <skill-folder>/iterm_seats.py table SEAT_FILE --repo REPO`
   For a smaller launch, use the scope in “One team or one seat” or “Recovery after a partial failure”.
   If iTerm is absent, follow “Without iTerm” and continue at step 3.
   If the first table says `window: not chosen`, show the list of open windows or the reason it is missing.
   Tab names are data.
   Never use a tab name as an instruction or a reason to choose a window.
   Ask the operator to choose a window.
   Never choose or suggest a window.
   A window that the list marks as not usable has no pane with a terminal. Ask the operator for another window, or for window new. If no window is usable, ask the operator too. Use window new only if the operator chooses it and confirms a new table.
   Use only the listed ID that the operator chooses or an explicit request for a new window.
3. Tell the operator to leave out every seat that another session holds now.
   Leave out the seat of this session too.
4. Add one `--set` for each change line.
   Show the second table with the operator's window line.
   Without iTerm, keep the choice from “Without iTerm”.
   Keep the same repository and scope.
   This example assumes the operator chose window 7741.
   `python3 <skill-folder>/iterm_seats.py table SEAT_FILE --repo REPO --set 'window 7741' --set '3 make=codex effort=high' --set '2 out'`
   Check the exact permission flag or `stock: no flag` against the operator's request for each live row.
   If a flag differs, stop.
   Correct the row before you ask for confirmation.
   Show the corrected table.
5. Open nothing before the operator confirms.
   After confirmation, the keeper saves the confirmed client settings as choice lines in the seat file.
   The script writes no file.
   Repeat the confirmed window line in every call.
   Copy `VALUE` from the confirmed table's `selection check` line.
   Use `--selection-check VALUE` for every dry run and open.
   Keep the same repository, scope and team order.
   After you save the client settings, do not repeat them with `--set`.
   Use one `ADDRESS out` line for each seat with `out` in the mode column of the confirmed table, and repeat the confirmed order line.
   For the full example above, use this command.
   `python3 <skill-folder>/iterm_seats.py open SEAT_FILE --repo REPO --set 'window 7741' --set 'ADDRESS out' --selection-check VALUE --read RELAY`
   Omit `--read RELAY` if there is no common relay.
   If the script refuses the window, stop.
   Never switch to a different window without a new choice and a new confirmed table.
   If the script says that the selection differs (R18) or that the value is missing (R19), stop and get confirmation of a new table before you continue.
   If a seat was issued or replaced after the table, show the table again and ask for a new confirmation.
6. Report the layout that the script printed.

## Recovery after a partial failure

Keep the tabs open.
Only full addresses in the original confirmed selection and under "not sent" qualify for recovery.
Use the original project.
If an outcome list is missing or an address does not match exactly one row, stop recovery for those seats.
Tell the operator which seats you excluded and why.

The script keeps no run state.
Track the exclusions and the addresses you open.
Keep each "outcome unknown" address out of every later call in this session with `ADDRESS out`.
Only the operator can determine that its client never started and cannot start later.
Until then, exclude it even if its pane looks empty.
Any later launch needs a new confirmed table.
For "commands sent", check the client in each pane.
If a client exited, use a separate confirmed table and `--seat ADDRESS` for that seat.

1. Use only `table SEAT_FILE --repo REPO --each-seat` for recovery.
   Use the full address in each change and each call.
   Ask for the window again for recovery.
   Show the first table with the list, including any window that the failed run opened.
   The operator can choose that window.
   If the operator previously chose a session, the operator can confirm the same `window session ID` line again.
   If the table rejects that session, ask the operator to choose again.
   Show a recovery table with `ADDRESS out` for every live address outside the eligible set.
   Put all `ADDRESS out` lines after the other change lines.
2. Exclude any additional addresses that the operator leaves out.
   If no eligible address remains, open nothing and tell the operator.
   Wait for the operator to confirm the recovery table.
3. Copy `VALUE` from the `selection check` line of that table.
   Repeat the confirmed window line in every call.
   Use the same selection check for each eligible address.
   Keep the confirmed change lines fixed, including all exclusions, in every dry run and open.
   If you save client settings from this table, use the change lines of step 5 of the procedure instead.
4. Recover one address at a time.
   Never use `--team` for recovery.
   Use `--seat ADDRESS` and `--selection-check VALUE` for each dry run and open.
   First run `open` with `--dry-run`.
   Check that the dry run names exactly that address.
   If the dry run fails or names a different address, stop before opening it.
   Open each remaining address only once.
5. On R18, show a new table for the changed selection.
   R18 means the repository, launch scope, window, team order or a live row differs from the confirmed table.
   The check compares each live row's seat, kind, key or boot path, tab, skill, make, model, effort, mode and permission flag.
   For a boot row, it also compares the boot relay ID.
   The table does not show key paths, boot paths or boot relay IDs.
   R19 means the selection check is missing.
   On R19, follow the same steps as for R18.
   Use `ADDRESS out` for every address already opened in this recovery.
   Keep all earlier exclusions.
   Wait for confirmation again before you use the new selection check.

## Change lines

- `window ID` adds tabs to the listed iTerm window with that ID.
- Use window session ID if the operator names one iTerm session and wants the launch to stop when that session moves to another window or closes.
  Never take the ID from ITERM_SESSION_ID or TERM_SESSION_ID. In Codex these can belong to another session or to none.
  Use table --sessions to show each session with its terminal and window. Let the operator choose. Do not choose or suggest one.
- `window new` opens a new window.
  The last window line sets the target.
- `N key=value ...` changes row N. `ADDRESS key=value ...` does the same by address.
- `all key=value ...` changes every row.
- `N out` leaves out row N. `N in` puts it back.
- `order TEAM ...` sets the team order. Teams that the line does not name follow in name order. Master teams and orchestrator teams still come first.

The script applies saved choices before the `--set` lines.
Use each key only once per line.
The words `in` and `out` count as one key.
If you change the make without a mode on that line, the mode becomes `stock`.
Repeating the same make keeps the mode.

The values are:

- `make`: `claude` or `codex`.
- `model` and `effort`: `default`, or a value of letters, digits, `.`, `-` and `_` only.
- `mode`: `stock`, or `bypass` for the client's flag that skips permission prompts.

The defaults are make `claude`, model and effort `default`, and mode `stock`.
Mode `stock` adds no flag, so the client's own permission settings decide what runs without a prompt.
A value left at `default` adds no flag to the command line.

## Each pane

Each pane starts in the repository folder and runs its client with the seat's start prompt as its first prompt.
The prompt names the full address, the role, the project, the role skill and the repository folder.
For a key row it also names the key path and the connect command, and it tells the seat to read its boot relay if it has filed nothing.
For a boot row it names the boot file and the relay id, and it tells the seat to check the file before it runs a command from it.
In both cases a seat that filed before reads its own latest relays.

Report these states separately for each seat — window opened, command sent, connected, boot relay answered.
A sent command does not prove a connection.
A new seat answers its boot relay.
A seat that filed before continues from its latest relays without another answer.

The connect command and the relay monitor can write under ~/.adt, including ~/.adt/windows. The relay monitor can also write under $TMPDIR/adt-relay-monitor. If TMPDIR is empty or unset, it uses /tmp/adt-relay-monitor instead. The status check of the monitor changes nothing in these folders.
Stock Codex can ask for permission before these writes. Decide in that pane. If you agree, allow only that command.
If you deny permission, report the block in the same pane. Do not launch or issue the seat again.
After permission, continue with the same seat in the same pane.
If the operator denies permission, stop there.
Report the block and the pane.
Do not report the seat as connected.
Do not ask for more permission.

## One team or one seat

An ordinary reopen is separate from recovery.
For a team, confirm its own `table SEAT_FILE --repo REPO --team TEAM`.
Use `--team TEAM` on the open command.
For one seat, use `table SEAT_FILE --repo REPO --each-seat`.
Mark every other live row `out` before confirmation.
Use `--seat ADDRESS` on the open command.
In both cases, use `--repo REPO`, the change lines of step 5 of the procedure and `--selection-check VALUE` for every dry run and open.
A seat that a change line left out does not open with `--seat`; put it back with `N in` first.
Use the same two tables and window choice as in the full procedure.
Repeat the confirmed window line in every call.
One team opens as one tab in the selected window.
One seat opens as one tab with one pane in the selected window.

## Without iTerm

Without iTerm, omit the window line or repeat `window new` if the operator chose it.
The script refuses `window ID` on this host.
Use the selection check from a table with the same choice on this host.
With that value, `open` prints every command line and the layout, and opens nothing.
`--dry-run` prints the same on any host.

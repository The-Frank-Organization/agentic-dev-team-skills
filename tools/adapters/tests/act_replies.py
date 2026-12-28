"""Check stand-in replies against the exit codes of the real act command."""

from relay_engine import act_cli


MALFORMED = (0, "seat")


def check_reply(status, row, *, malformed=False) -> None:
    if row is None and not malformed:
        return  # A hang, a crash or an empty reply has no outcome.
    outcome = row.get("outcome") if isinstance(row, dict) else None
    pair = (status, outcome)
    # False compares equal to exit code 0. Check the types before membership.
    if type(status) is not int or not isinstance(outcome, str):
        raise AssertionError(f"invalid stand-in reply: {pair!r}")
    protocol = {(code, name) for name, code in act_cli._EXITS.items()}
    if malformed:
        if pair in protocol:
            raise AssertionError(f"malformed reply present in act._EXITS: {pair!r}")
        if pair != MALFORMED:
            raise AssertionError(f"unexpected malformed reply: {pair!r}")
    elif pair not in protocol:
        raise AssertionError(f"unclassified stand-in reply: {pair!r}")

"""One spending ledger for every paid Muse Ember run on this machine (docs/adr/0019).

    python3 probe/ledger.py init --cap 10 --spent 2.49 --note "Where the opening spend comes from"
    python3 probe/ledger.py show
    python3 probe/ledger.py settle RESULTS_DIR

The ledger lives outside the repository, at ~/.config/open-water-search/ledger.json or wherever
OPEN_WATER_SEARCH_LEDGER points. Before a paid run starts, open_water_search.py reserves the run's whole --budget
and refuses the run when that budget does not fit in what remains under the cap. When the run ends, it records what
the run spent and releases the rest. Without a ledger file, a run is limited only by its --budget.

A run killed before it ends keeps its whole budget reserved, so the cap still holds. settle reads what that run
spent from its calls.jsonl and releases the rest.
"""
import argparse
import fcntl
import json
import os
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

NANO = 1_000_000_000


def path():
    return Path(os.environ.get("OPEN_WATER_SEARCH_LEDGER") or Path.home() / ".config" / "open-water-search" / "ledger.json")


def dollars(nanodollars):
    return "$" + format(nanodollars / NANO, ".2f")


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@contextmanager
def opened(file):
    """The ledger, read under an exclusive lock. It is written back only when the block finishes without an error."""
    with file.with_name(file.name + ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        ledger = json.loads(file.read_text())
        yield ledger
        pending = file.with_name(file.name + ".pending")
        pending.write_text(json.dumps(ledger, indent=2) + "\n")
        pending.replace(file)


def totals(ledger):
    """What the ledger has spent, what open runs hold in reserve, and what is left under the cap, in nanodollars."""
    spent = ledger["opening"]["spent_nanodollars"] + sum(run["spent_nanodollars"] for run in ledger["runs"]
                                                         if run["spent_nanodollars"] is not None)
    held = sum(run["reserved_nanodollars"] for run in ledger["runs"] if run["spent_nanodollars"] is None)
    return dict(spent=spent, held=held, remaining=ledger["cap_nanodollars"] - spent - held)


def summary(ledger, file):
    money = totals(ledger)
    line = (f"Spending ledger: {dollars(money['spent'])} spent of the {dollars(ledger['cap_nanodollars'])} cap, "
            f"{dollars(money['remaining'])} left")
    if money["held"]:
        line += f", {dollars(money['held'])} held by runs still open"
    return line + f" ({file})."


def reserve(budget, out):
    """Hold a paid run's whole budget against the cap. Returns the run's ledger id, or None when there is no ledger."""
    file = path()
    if not file.exists():
        return None
    with opened(file) as ledger:
        left = totals(ledger)["remaining"]
        if budget > left:
            raise SystemExit(f"--budget {dollars(budget)} is more than the {dollars(left)} left under the "
                             f"{dollars(ledger['cap_nanodollars'])} cap. Lower --budget, or see "
                             f"python3 probe/ledger.py show.")
        run = dict(id=uuid.uuid4().hex, out=str(Path(out).resolve()), started=now(), reserved_nanodollars=budget,
                   spent_nanodollars=None, settled=None)
        ledger["runs"].append(run)
    return run["id"]


def settle(run_id, spent):
    """Record what an open run spent and release the rest of its reservation. Returns the ledger's summary line."""
    file = path()
    with opened(file) as ledger:
        run = next(run for run in ledger["runs"] if run["id"] == run_id)
        if run["spent_nanodollars"] is not None:
            raise ValueError(f"Run {run_id} is already settled.")
        run.update(spent_nanodollars=spent, settled=now())
        return summary(ledger, file)


def spent_in(out):
    """What a run spent, from the calls.jsonl it writes as each call settles."""
    calls = Path(out) / "calls.jsonl"
    if not calls.exists():
        return 0
    return sum(json.loads(line)["paid_nanodollars"] for line in calls.read_text().splitlines() if line.strip())


def main(arguments=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    start = commands.add_parser("init", help="create the ledger with a cap and the spend that came before it")
    start.add_argument("--cap", type=Decimal, required=True, help="most all paid runs together may spend, in dollars")
    start.add_argument("--spent", type=Decimal, default=Decimal(0), help="spend before this ledger, in dollars")
    start.add_argument("--note", default="", help="where the opening spend comes from")
    commands.add_parser("show", help="print what has been spent and what is left")
    close = commands.add_parser("settle", help="settle a run that stopped before it could settle itself")
    close.add_argument("out", type=Path, help="the run's results folder")
    args = parser.parse_args(arguments)
    file = path()
    if args.command == "init":
        cap, spent = int(args.cap * NANO), int(args.spent * NANO)
        if not 0 <= spent <= cap:
            raise SystemExit("--spent must be from $0 up to --cap.")
        if file.exists():
            raise SystemExit(f"{file} already exists.")
        file.parent.mkdir(parents=True, exist_ok=True)
        ledger = dict(cap_nanodollars=cap, opening=dict(spent_nanodollars=spent, note=args.note, recorded=now()),
                      runs=[])
        file.write_text(json.dumps(ledger, indent=2) + "\n")
        print(summary(ledger, file))
    elif not file.exists():
        raise SystemExit(f"No spending ledger at {file}. Create one with python3 probe/ledger.py init --cap DOLLARS.")
    elif args.command == "show":
        ledger = json.loads(file.read_text())
        print(summary(ledger, file))
        for run in ledger["runs"]:
            if run["spent_nanodollars"] is None:
                print(f"Open since {run['started']}: {dollars(run['reserved_nanodollars'])} held for {run['out']}")
    else:
        ledger = json.loads(file.read_text())
        out = str(args.out.resolve())
        run = next((run for run in ledger["runs"] if run["out"] == out and run["spent_nanodollars"] is None), None)
        if run is None:
            raise SystemExit(f"No open run for {out}.")
        print(settle(run["id"], spent_in(args.out)))


if __name__ == "__main__":
    main()

"""Choose the E2E screenshots to post on a pull request.

The pull request description names them in one hidden line:

    <!-- screenshots: team_club_page, explorer:team_club_created -->

A name is a screenshot's file name without ".png". A name with a shell in
front ("explorer:") is posted from that shell only; a name with no shell is
posted from every shell.

Run with the description on standard input:

    python -I .github/scripts/select_screenshots.py \
        --shell workbook --dir tests/screenshots/workbook < description.md

Each output line is a kind and a value, separated by a tab:

    attach  <path of a file to attach>
    missing <selected name that matched no file>
    over    <selected name left out by the limit>

Names come from text anyone can write, so only names made of letters,
digits, "_", "-" and "." are matched, and a file is attached only if it is
in the shell's directory listing.

Only the standard library is used, so the workflow needs no install step.
"""

import argparse
import re
import sys
from pathlib import Path

LIMIT = 10

SELECTION = re.compile(r"<!--\s*screenshots\s*:(.*?)-->", re.IGNORECASE | re.DOTALL)
NAME = re.compile(r"[A-Za-z0-9_.-]+")


def selected_names(description, shell):
    """Return the names selected for ``shell``, in order, without repeats.

    Every selection line in the description is read. Names are separated by
    commas or white space. A name prefixed with another shell is skipped. A
    name with unsafe characters is returned with them removed, so that it is
    reported as not taken rather than silently dropped.
    """
    names = []
    for match in SELECTION.finditer(description or ""):
        for token in re.split(r"[,\s]+", match.group(1)):
            if not token:
                continue
            prefix, sep, name = token.rpartition(":")
            if sep and prefix != shell:
                continue
            if not NAME.fullmatch(name):
                name = "".join(NAME.findall(name)) or "?"
            if name not in names:
                names.append(name)
    return names


def select(description, shell, directory, limit=LIMIT):
    """Return (attach, missing, over) for one shell's screenshot directory."""
    directory = Path(directory)
    files = {}
    if directory.is_dir():
        files = {path.stem: path for path in directory.glob("*.png")}
    attach, missing, over = [], [], []
    for name in selected_names(description, shell):
        path = files.get(name)
        if path is None:
            missing.append(name)
        elif len(attach) < limit:
            attach.append(path)
        else:
            over.append(name)
    return attach, missing, over


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--shell", required=True, help="the admin shell")
    parser.add_argument("--dir", required=True, help="the shell's screenshots")
    parser.add_argument("--limit", type=int, default=LIMIT)
    args = parser.parse_args(argv)

    attach, missing, over = select(sys.stdin.read(), args.shell, args.dir, args.limit)
    for path in attach:
        print(f"attach\t{path}")
    for name in missing:
        print(f"missing\t{name}")
    for name in over:
        print(f"over\t{name}")


if __name__ == "__main__":
    main()

"""Command-line entry point for the synthetic incident experiments."""

import argparse
import sys

from tracemedic.rl_incidents import data


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m tracemedic.rl_incidents.cli")
    subparsers = parser.add_subparsers(dest="command", required=True)
    data.add_commands(subparsers)
    argv = sys.argv[1:] if argv is None else argv
    command = argv[:1]
    if command not in (["generate"], ["train"]):
        from tracemedic.rl_incidents import evaluation

        evaluation.add_commands(subparsers)
    if command in (["train"], ["--help"], ["-h"], []):
        from tracemedic.rl_incidents import training

        training.add_commands(subparsers)
    args = parser.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()

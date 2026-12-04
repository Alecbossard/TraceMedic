"""Command-line entry point for the authorization and evidence experiments."""

import argparse
import sys


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    parser = argparse.ArgumentParser(prog="python -m tracemedic.constrained_incidents.cli")
    subparsers = parser.add_subparsers(dest="command", required=True)
    if not argv or argv[0] in ("generate", "train", "--help", "-h"):
        from tracemedic.constrained_incidents import training

        training.add_commands(subparsers)
    if not argv or argv[0] not in ("generate", "train"):
        from tracemedic.constrained_incidents import evaluation

        evaluation.add_commands(subparsers)
    args = parser.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()

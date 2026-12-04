"""TraceMedic structured incident experiment CLI."""

import argparse
import sys


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    parser = argparse.ArgumentParser(prog="python -m tracemedic.structured_incidents.cli")
    subparsers = parser.add_subparsers(dest="command", required=True)
    if argv[:1] == ["train"]:
        from tracemedic.structured_incidents import training

        training.add_commands(subparsers)
    elif argv[:1] == ["generate"]:
        from tracemedic.structured_incidents import data

        data.add_commands(subparsers)
    else:
        from tracemedic.structured_incidents import data, evaluation

        data.add_commands(subparsers)
        evaluation.add_commands(subparsers)
        if argv[:1] in ([], ["--help"], ["-h"]):
            from tracemedic.structured_incidents import training

            training.add_commands(subparsers)
    args = parser.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()

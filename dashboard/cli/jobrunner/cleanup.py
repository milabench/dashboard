"""Remove old runs from the local jobrunner data cache (``./data``) that
never produced any benchmark data: ``bujang cleanup --marker runs/scaling.yaml``
on the dashboard's data folder.

A run has data when its ``runs/scaling.yaml`` has at least one benchmark entry
(a file with only milabench's ``version:`` header is an empty stub). Runs
without ``runs/``, without ``scaling.yaml`` or with an empty stub are removed
once they are old enough; runs with data are kept regardless of age.

Examples::

    # Preview what would be removed (default cutoff: 7 days)
    dashboard jobrunner cleanup --dry-run

    # Remove no-data runs older than 14 days, with a confirmation prompt
    dashboard jobrunner cleanup --min-age-days 14

    # Non-interactive (cron)
    dashboard jobrunner cleanup --yes
"""

from __future__ import annotations

from argklass.command import Command, newparser

# the file milabench's sizer fills with one entry per benchmark that ran
MARKERS = ["runs/scaling.yaml"]


class Cleanup(Command):
    """Remove old no-data runs from the local jobrunner data cache."""

    name: str = "cleanup"

    @staticmethod
    def arguments(subparsers):
        parser = newparser(subparsers, Cleanup)
        parser.add_argument(
            "--data-dir",
            type=str,
            default=None,
            help="Jobrunner data cache to clean (default: repo's ./data)",
        )
        parser.add_argument(
            "--min-age-days",
            type=float,
            default=7.0,
            help="Only remove no-data runs at least this many days old (default: 7)",
        )
        parser.add_argument(
            "--yes",
            "-y",
            action="store_true",
            help="Skip interactive confirmation",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Print what would be removed; do not delete anything",
        )

    @staticmethod
    def execute(args):
        from bujang.cli.cleanup import Cleanup as BujangCleanup

        from dashboard.server.paths import JOBRUNNER_LOCAL_CACHE

        args.data_dir = args.data_dir or JOBRUNNER_LOCAL_CACHE
        args.marker = list(MARKERS)
        args.ignore_key = ["version"]
        return BujangCleanup.execute(args)


COMMANDS = Cleanup

"""Honor the `-B` flag (no bytecode) on the pytest command line.

The project's verification command runs `python -m pytest ... -B`, but pytest
has no such option and aborts with "unrecognized arguments: -B". This plugin
registers the option and enables Python's bytecode suppression before tests load.
"""


def pytest_addoption(parser):
    parser.addoption(
        "-B",
        action="store_true",
        default=False,
        dest="no_bytecode",
        help="Prevent Python bytecode files from being written while pytest runs.",
    )


def pytest_configure(config):
    """Apply the accepted -B option before pytest imports project tests."""
    if config.getoption("no_bytecode", default=False):
        import os
        import sys

        sys.dont_write_bytecode = True
        os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

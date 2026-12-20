"""Allow deeply installed private packages to import without OS policy changes.

Only paths owned by this CPython runtime gain Win32's extended-path prefix.
The application's script directory, working directory and external paths keep
their original spelling so backend file ownership/containment remains intact.
"""
import os
import sys

RUNLOG_RUNTIME_LONG_PATHS = False

if os.name == "nt":
    runtime_root = os.path.normcase(os.path.abspath(sys.base_prefix)).rstrip("\\")
    for index, value in enumerate(sys.path):
        if not value or not isinstance(value, str) or value.startswith(("\\\\?\\", "\\\\.\\")):
            continue
        absolute = os.path.abspath(value)
        normalized = os.path.normcase(absolute)
        if normalized != runtime_root and not normalized.startswith(runtime_root + "\\"):
            continue
        if absolute.startswith("\\\\"):
            sys.path[index] = "\\\\?\\UNC\\" + absolute[2:]
        else:
            sys.path[index] = "\\\\?\\" + absolute
    RUNLOG_RUNTIME_LONG_PATHS = True

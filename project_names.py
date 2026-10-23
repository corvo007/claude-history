"""Project display names that survive crossing platforms.

Session metadata stores the project as the cwd string of the machine that
produced it. A Windows path such as ``D:\\onedrive\\codelab\\paper-qa-ui``
must still render as ``paper-qa-ui`` when the database is read on macOS or
Linux, where ``pathlib.Path`` treats backslashes as ordinary characters.
The embedding prefix depends on this, so the rule must be identical
everywhere.
"""

import re
from pathlib import PurePosixPath, PureWindowsPath

_WINDOWS_PATH = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\)")


def project_name(project: str | None, default: str = "unknown") -> str:
    if not project:
        return default
    if _WINDOWS_PATH.match(project) or "\\" in project:
        name = PureWindowsPath(project).name
    else:
        name = PurePosixPath(project).name
    return name or default

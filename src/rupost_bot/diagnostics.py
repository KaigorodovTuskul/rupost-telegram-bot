"""Safe technical diagnostics shared by the IMAP adapter and its supervisor."""

import re
import traceback
from pathlib import Path


def error_details(error: BaseException) -> str:
    """Only technical fields; never include exception text, source lines or locals."""
    reason = getattr(error, "reason", None)
    reason = reason if isinstance(reason, str) and re.fullmatch(r"[A-Z0-9_]{1,80}", reason) else "-"
    number = getattr(error, "errno", None)
    number = number if isinstance(number, int) else "-"
    frames = traceback.extract_tb(error.__traceback__)[-8:]
    stack = " > ".join(f"{Path(f.filename).name}:{f.lineno}:{f.name}" for f in frames) or "-"
    context = type(error.__context__).__name__ if error.__context__ else "-"
    return f"errno={number} ssl_reason={reason} context={context} stack={stack}"

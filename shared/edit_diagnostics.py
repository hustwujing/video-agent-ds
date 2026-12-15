"""Bounded native-script evidence for the private director continuation."""

from . import sandbox_issues
from .telemetry import scrub

PYTHON_FAILURES = sandbox_issues.PYTHON_FAILURES
python_issue = sandbox_issues.python_issue

def continuation(value):
    """Only this evidence goes to DS; public events keep the normalized error."""
    if not isinstance(value, dict):
        return {}
    selected = {key: value[key][-65536:] for key in ('stdout_tail', 'stderr_tail')
                if isinstance(value.get(key), str)}
    if type(value.get('exit_code')) is int:
        selected['exit_code'] = value['exit_code']
    selected = scrub(selected)
    return {**sandbox_issues.diagnostic(selected), **python_issue(selected)}

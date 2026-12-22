"""Keep live telemetry visible through assertions in V6 fixtures."""
from contextlib import contextmanager

from shared import telemetry


@contextmanager
def observed_logs(case, *args, **kwargs):
    """Keep assertLogs assertions while forwarding the original records to capture."""
    with case.assertLogs(*args, **kwargs) as logged:
        yield logged
    for record in logged.records:
        telemetry.log.handle(record)

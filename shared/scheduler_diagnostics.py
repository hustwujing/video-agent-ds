"""Observe completed executions independently of queue availability."""
import logging

from .error_diagnostics import exception_details, report


def reap(futures, phase, **fields):
    for future in tuple(futures):
        if not future.done():
            continue
        futures.remove(future)
        try:
            future.result()
        except Exception as error:
            report('scheduler.execution_failed', level=logging.ERROR, error_phase=phase,
                   error_type=type(error).__name__, **fields, **exception_details(error))

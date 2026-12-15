"""One bounded ready wave shared by image and video execution; no I/O."""


def ready_wave(indexed, remaining, completed, dependencies, limit):
    # A selected repair must produce its new result before dependents start,
    # even when a previous Take was completed before this batch began.
    available = set(completed) - set(remaining)
    ready = []
    for key, item in indexed.items():
        if key in remaining and set(dependencies(item)) <= available:
            ready.append(item)
            if len(ready) == limit:
                break
    return ready

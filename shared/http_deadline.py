"""Absolute deadline for an already bounded HTTP operation."""
from contextlib import contextmanager
import socket
from threading import Event, Timer
from time import monotonic


@contextmanager
def connection_deadline(client,deadline):
    """Interrupt trickled headers/body too; socket read timeouts alone reset."""
    expired=Event();response=[None]
    def interrupt():
        expired.set()
        sock=client.sock
        if sock is None and response[0] is not None:
            sock=getattr(getattr(getattr(response[0],'fp',None),'raw',None),'_sock',None)
        if sock is not None:
            try:sock.shutdown(socket.SHUT_RDWR)
            except OSError:pass
    timer=Timer(max(0,deadline-monotonic()),interrupt);timer.daemon=True;timer.start()
    try:
        try:
            yield response
        except Exception as error:
            if expired.is_set():raise TimeoutError('HTTP total deadline exceeded') from error
            raise
        if expired.is_set():raise TimeoutError('HTTP total deadline exceeded')
    finally:
        timer.cancel();timer.join(timeout=1)

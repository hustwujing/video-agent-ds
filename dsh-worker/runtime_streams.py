"""Own the pinned SDK's read pipes on each client, without global package changes."""
import types


READERS = (('_reader_loop','stdout','_reader_thread'),
           ('_stderr_loop','stderr','_stderr_thread'))


def install(client):
    if getattr(client,'_xiaobai_pipe_owners',False):return
    client._xiaobai_pipe_owners=True

    def owned_loop(original,stream_name):
        def run(instance):
            process=instance._proc
            stream=getattr(process,stream_name,None)
            try:
                return original()
            finally:
                # This thread alone reads this exact process's pipe. Closing it
                # here cannot wait for a different live reader's buffered lock.
                if stream is not None:stream.close()
        return run

    for method,stream_name,_ in READERS:
        setattr(client,method,types.MethodType(owned_loop(getattr(client,method),stream_name),client))

    original_close=client.close

    def close(instance):
        process=instance._proc
        try:
            return original_close()
        finally:
            # A failed thread start never enters its finally. Reclaim that pipe
            # only after the original process exits and no reader can own it.
            if process is not None and process.poll() is not None:
                for _,stream_name,thread_name in READERS:
                    thread=getattr(instance,thread_name,None)
                    stream=getattr(process,stream_name,None)
                    if stream is not None and (thread is None or not thread.is_alive()):
                        stream.close()

    client.close=types.MethodType(close,client)

import logging
import os
import signal
from threading import Event, Thread

from waitress import create_server

from .oracle import attempt
from .store import Store
from .web import make_app


def scheduler(store, stop, path, profile):
    while not stop.is_set():
        task = None
        try:
            task = store.claim()
            if task:
                attempt(store, task, path, profile)
        except Exception as error:
            logging.error('Scheduled check failed (%s)', type(error).__name__)
            if task:
                try:
                    store.finish(task, level='problem', kind='problem',
                                 message='后台发生异常，本轮暂停。请核对服务日志。')
                except Exception as secondary:
                    logging.error('Saving task state failed (%s)', type(secondary).__name__)
        stop.wait(1)


def main():
    os.umask(0o077)
    os.environ.setdefault('SUPPRESS_LABEL_WARNING', 'True')
    logging.basicConfig(level=logging.INFO)
    store = Store(os.environ.get('MONITOR_DB', 'data/monitor.sqlite3'))
    path = os.environ.get('OCI_CONFIG_PATH', '~/.oci/config')
    profile = os.environ.get('OCI_PROFILE', 'DEFAULT')
    app = make_app(store, user=os.environ.get('MONITOR_USER', 'monitor'),
                   password=os.environ.get('MONITOR_PASSWORD', ''),
                   origin=os.environ.get('MONITOR_ORIGIN', 'http://127.0.0.1:8080'),
                   oci_path=os.path.expanduser(path), profile=profile)
    server = create_server(app, host=os.environ.get('MONITOR_BIND', '127.0.0.1'), port=8080,
                           threads=4, max_request_body_size=8192, expose_tracebacks=False)
    stop = Event()
    worker = Thread(target=scheduler, name='oci-scheduler', daemon=True,
                    args=(store, stop, os.path.expanduser(path), profile))

    def shutdown(signum, frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, shutdown)
    worker.start()
    try:
        server.run()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        server.close()
        worker.join(timeout=45)


if __name__ == '__main__':
    main()

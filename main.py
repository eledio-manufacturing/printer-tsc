#!/usr/bin/python3
# -*- coding: utf-8 -*-
import fcntl
import logging
import os
import signal
import ssl
import threading
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

import paho.mqtt.client as mqtt_client

from printer_service import commands, consumables, mqtt, runtime, status, test_preview, worker
from printer_service.config import CONFIG_PATH, AppConfig, BrotherQlPrinterConfig, get_config
from printer_service.printers import brother as brother_printer

LOG_FORMAT = '%(asctime)s %(levelname)-8s %(message)s'
LOG_DATEFMT = '%Y-%m-%d %H:%M:%S'

logging.basicConfig(level=logging.DEBUG, format=LOG_FORMAT, datefmt=LOG_DATEFMT)
logger = logging.getLogger(__name__)


def _configure_file_logging(config: AppConfig) -> None:
    # Applies to console logging too: under systemd the console goes to journald,
    # which is on the same SD card as the log file.
    logging.getLogger().setLevel(config.logging.level)
    if not config.logging.path:
        return

    log_path = Path(config.logging.path)
    if log_path.suffix == "":
        log_path = log_path / "printer-tsc.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)

    handler = RotatingFileHandler(
        log_path,
        maxBytes=config.logging.max_bytes,
        backupCount=config.logging.backup_count,
    )
    handler.setFormatter(logging.Formatter(LOG_FORMAT, datefmt=LOG_DATEFMT))
    logging.getLogger().addHandler(handler)
    logger.info("File logging enabled: %s", log_path)


def _acquire_instance_lock():
    """Exit if another instance already runs with this config.

    Two instances on one config both consume every MQTT message, so each label was
    printed twice and confirmed twice. The lock sits next to the config file, so it
    covers exactly "same config"; the kernel drops it when the process dies.
    Returns the open lock file -- it must stay referenced for the process lifetime.
    """
    lock_path = CONFIG_PATH.with_name('.printer-tsc.lock')
    # open() fds are non-inheritable (PEP 446), so an exec'd restart releases the lock.
    try:
        lock_file = open(lock_path, 'w')
    except OSError as e:
        # flock works on a read-only fd too: a lock file created by another user
        # (e.g. root vs. the service user) must still exclude a second instance.
        try:
            lock_file = open(lock_path, 'r')
        except OSError:
            # A guard, not a requirement: an unwritable config dir must not stop printing.
            logger.warning("Cannot create instance lock %s, running without it: %s", lock_path, e)
            return None
    try:
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        logger.error("Another printer service instance is already running (lock %s held)", lock_path)
        raise SystemExit(1)
    except OSError as e:
        # e.g. ENOLCK on a filesystem without lock support -- still only a guard.
        logger.warning("Cannot lock instance lock %s, running without it: %s", lock_path, e)
        lock_file.close()
        return None
    return lock_file
# Shutdown: how long received print jobs may finish (print, count, confirmPrint)
# before the disconnect, and how long the MQTT loop gets to stop (paho keeps
# reconnecting during a broker outage, overriding disconnect()) before the
# process exits anyway.
SHUTDOWN_PRINT_WAIT = 30.0
SHUTDOWN_GRACE = 5.0
SHUTDOWN_RETRY = 0.5


def _make_shutdown_handler(client, on_stopped=None):
    """SIGTERM/SIGINT: publish serviceOnline false, then disconnect cleanly.

    A clean DISCONNECT suppresses the Last Will, so the false payload is
    published explicitly. paho writes it before the queued DISCONNECT;
    waiting for its ack here would block the network loop running in this
    (main) thread.

    The handler itself only sets an event: it runs on the main thread between
    any two bytecodes, possibly while that thread (the paho loop) holds
    status._lock or a paho lock, and taking them again there would deadlock
    until SIGKILL. A shutdown thread does the publish + disconnect: it first
    stops the print job intake (new jobs are refused, lost as when the service
    is down) and waits up to SHUTDOWN_PRINT_WAIT until the worker is idle --
    received jobs printed, counted and confirmed, so no BITMAP is cut and no
    printed label stays unconfirmed. Waiting for device_lock instead blocked
    the worker's own post-print check and lost the confirmPrint. Then it calls
    disconnect() until the loop ends, and exits the process after
    SHUTDOWN_GRACE. A second signal exits at once.
    """
    stop = threading.Event()
    received: list[int] = []

    def shutdown():
        stop.wait()
        logger.info("Shutting down (signal %s)", received[0] if received else "?")
        worker.stop_intake()
        end = time.monotonic() + SHUTDOWN_PRINT_WAIT
        while not worker.idle() and time.monotonic() < end:
            time.sleep(0.1)
        if not worker.idle():
            logger.warning("Print jobs still pending after %.0f s, shutting down anyway", SHUTDOWN_PRINT_WAIT)
        status.publish_service(online=False)
        client.disconnect()
        if on_stopped:
            on_stopped()
        # During a broker outage paho's reconnect overrides the disconnect and
        # loop_forever() never returns: keep asking, then exit.
        end = time.monotonic() + SHUTDOWN_GRACE
        while time.monotonic() < end:
            time.sleep(SHUTDOWN_RETRY)
            client.disconnect()
        logger.warning("MQTT loop did not stop within %.0f s, exiting", SHUTDOWN_GRACE)
        logging.shutdown()
        os._exit(0)

    threading.Thread(target=shutdown, name="shutdown", daemon=True).start()

    def handler(signum, frame):
        if received:  # a second signal may land inside the first one's stop.set()
            os._exit(128 + signum)  # second signal: exit now (takes no lock)
        received.append(signum)
        stop.set()
    return handler


def start(config: AppConfig, client) -> None:
    """Wire the MQTT client, connect, then start the status thread.

    Connecting comes before any printer I/O: the status thread's probes (an
    unanswered GETSETTING$ key waits for a socket timeout) must never delay
    receiving print jobs.
    """
    status.init(client, config)  # sets the Last Will on <topic>/service, must precede connect()
    client.on_connect = mqtt.on_connect
    client.on_disconnect = mqtt.on_disconnect
    client.on_subscribe = mqtt.on_subscribe
    client.message_callback_add(sub=config.mqtt.topic, callback=mqtt.message_handle)
    client.message_callback_add(sub=commands.cmd_topic(config.mqtt.topic), callback=commands.handle)
    client.message_callback_add(sub=status.service_topic(config.mqtt.topic), callback=status.on_service_message)
    client.user_data_set(userdata=config)
    client.reconnect_delay_set(min_delay=1, max_delay=30)
    # connect_async + retry_first_connection: a broker/network that isn't up yet
    # (e.g. Pi booting faster than the network after a power cut) is retried with
    # the reconnect backoff instead of crashing at startup like connect() does.
    client.connect_async(host=config.mqtt.hostname, port=config.mqtt.port)

    status_thread = threading.Thread(
        target=status.poll_health, args=(status.heartbeat_interval(config),), daemon=True,
    )
    status_thread.start()


if __name__ == "__main__":
    logger.info("Label printer service starting")
    instance_lock = _acquire_instance_lock()
    config = get_config()

    if config:
        _configure_file_logging(config)
        runtime.config = config
        consumables.load()

        if isinstance(config.printer, BrotherQlPrinterConfig):
            brother_printer.check_usb_access(config.printer.identifier)

        worker_thread = threading.Thread(target=worker.print_worker, daemon=True)
        worker_thread.start()

        # Fixed id: the broker drops a previous connection of this printer at once (status.client_id).
        client = mqtt_client.Client(mqtt_client.CallbackAPIVersion.VERSION2, client_id=status.client_id(config.mqtt.topic))
        client.tls_set(tls_version=ssl.PROTOCOL_TLS_CLIENT)
        client.username_pw_set(username=config.mqtt.auth.username, password=config.mqtt.auth.password)
        start(config, client)

        if test_preview.TEST_MODE:
            try:
                import tkinter as tk
            except ImportError:
                logger.error("TEST_MODE requires tkinter (install e.g. python3-tk system package)")
                raise SystemExit(1)

            logger.info("TEST MODE: printed labels will be shown in a preview window instead")
            root = tk.Tk()
            root.withdraw()  # only Toplevel previews are shown, no root window
            root.after(0, test_preview.poll, root)
            handler = _make_shutdown_handler(client, on_stopped=root.quit)
            signal.signal(signal.SIGTERM, handler)
            signal.signal(signal.SIGINT, handler)
            client.loop_start()
            root.mainloop()
            client.loop_stop()
        else:
            handler = _make_shutdown_handler(client)
            signal.signal(signal.SIGTERM, handler)
            signal.signal(signal.SIGINT, handler)
            client.loop_forever(retry_first_connection=True)
    else:
        logger.error("Configuration was not provided")
        raise SystemExit(1)  # non-zero so systemd Restart=on-failure / monitoring notices

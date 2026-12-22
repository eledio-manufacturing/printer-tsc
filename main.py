#!/usr/bin/python3
# -*- coding: utf-8 -*-
import logging
import signal
import ssl
import threading
from logging.handlers import RotatingFileHandler
from pathlib import Path

import paho.mqtt.client as mqtt_client

from printer_service import commands, consumables, mqtt, runtime, status, test_preview, worker
from printer_service.config import AppConfig, get_config

LOG_FORMAT = '%(asctime)s %(levelname)-8s %(message)s'
LOG_DATEFMT = '%Y-%m-%d %H:%M:%S'

logging.basicConfig(level=logging.DEBUG, format=LOG_FORMAT, datefmt=LOG_DATEFMT)
logger = logging.getLogger(__name__)


def _configure_file_logging(config: AppConfig) -> None:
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
    logging.getLogger().setLevel(config.logging.level)
    logger.info("File logging enabled: %s", log_path)


def _make_shutdown_handler(client, on_stopped=None):
    """SIGTERM/SIGINT: publish serviceOnline false, then disconnect cleanly.

    A clean DISCONNECT suppresses the Last Will, so the false payload is
    published explicitly. paho writes it before the queued DISCONNECT;
    waiting for its ack here would block the network loop running in this
    (main) thread.

    The handler itself only sets an event: it runs on the main thread between
    any two bytecodes, possibly while that thread (the paho loop) holds
    status._lock or a paho lock, and taking them again there would deadlock
    until SIGKILL. A shutdown thread does the publish + disconnect.
    """
    stop = threading.Event()
    received: list[int] = []

    def shutdown():
        stop.wait()
        logger.info("Shutting down (signal %s)", received[0] if received else "?")
        status.publish_service(online=False)
        client.disconnect()
        if on_stopped:
            on_stopped()

    threading.Thread(target=shutdown, name="shutdown", daemon=True).start()

    def handler(signum, frame):
        if received:  # a second signal may land inside the first one's stop.set()
            return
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
    config = get_config()

    if config:
        _configure_file_logging(config)
        runtime.config = config
        consumables.load()

        worker_thread = threading.Thread(target=worker.print_worker, daemon=True)
        worker_thread.start()

        client = mqtt_client.Client(mqtt_client.CallbackAPIVersion.VERSION2)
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

import json
import logging
import threading

from printer_service import commands, status, worker
from printer_service.cache import cache_get, cache_set
from printer_service.config import AppConfig
from printer_service.imaging import fetch_image

logger = logging.getLogger(__name__)

# After a reconnect paho replays QoS 1 messages still in flight from before the
# disconnect, right after on_connect returns. Publish the fresh status snapshot
# this long after connecting, so it is the last (retained) one on <topic>/status.
RECONNECT_STATUS_DELAY = 1.0

_connected = False  # paho can report one disconnect through several paths


def message_handle(client, config: AppConfig, message):
    # paho re-raises exceptions from callbacks (suppress_exceptions defaults to False),
    # which ends loop_forever() and with it the whole process -- one malformed message
    # (bad JSON, missing "url", non-numeric width) must not stop printing for everyone.
    try:
        _handle_message(config, message)
    except worker.IntakeStopped:
        # Lost like any job published while the service is down (print topic QoS 0).
        logger.warning("Service shutting down, print job not accepted: %r", message.payload[:500])
    except Exception:
        logger.exception("Failed to handle MQTT message: %r", message.payload[:500])


def _handle_message(config: AppConfig, message) -> None:
    if message.retain:
        # The broker replays a retained message on every (re)subscribe, i.e. after every
        # reconnect -- printing it would reprint the same label each time. Live jobs are
        # always delivered with retain=0.
        logger.warning("Ignoring retained MQTT message: %r", message.payload[:500])
        return

    # Counted as in-flight work (worker.idle) until the job is queued: a service
    # restart must not exec while an image is being fetched.
    with worker.intake():
        msg_rx = json.loads(message.payload.decode("utf-8"))
        logger.debug("MQTT message received: %s", msg_rx)

        url = msg_rx["url"]
        width = int(msg_rx.get("width", 0))
        height = int(msg_rx.get("height", 0))
        print_id = msg_rx.get('printHistoryId') if url.startswith("https://") else None

        key = (url, width, height)
        image_data = cache_get(key)
        if image_data is None:
            try:
                image_data = fetch_image(url)
                cache_set(key, image_data)
            except Exception as e:
                logger.error("Failed to fetch/convert image %s: %s", url, e)
                worker.confirm_all([print_id], status=2, note="image_fetch_failed")
                return
        else:
            logger.debug("Cache hit for %s %dx%d", url, width, height)

        worker.print_queue.put({
            'url': url,
            'width': width,
            'height': height,
            'print_id': print_id,
            'msg_rx': msg_rx,
            'image_data': image_data,
        })


def on_connect(client, obj: AppConfig, connect_flags, reason_code, properties):
    global _connected
    if reason_code.value == 0:
        _connected = True
        logger.info("MQTT: connected")
        # Print topic subscribed exactly, so <topic>/cmd needs its own subscription.
        # Own <topic>/service too: a late Last Will there is overwritten (status.on_service_message).
        client.subscribe([(obj.mqtt.topic, 0), (commands.cmd_topic(obj.mqtt.topic), 1),
                          (status.service_topic(obj.mqtt.topic), 1)])
        # Overwrites a Last Will the broker may have published for a previous connection.
        status.publish_service(online=True)
        # Not published inline: paho's replay of in-flight messages would land after it.
        timer = threading.Timer(RECONNECT_STATUS_DELAY, status.request_refresh)
        timer.daemon = True
        timer.start()
    else:
        logger.error("MQTT: connection failed (reason %s)", reason_code)


def on_disconnect(client, obj, disconnect_flags, reason_code, properties):
    global _connected
    was_connected, _connected = _connected, False
    if reason_code.value != 0 and was_connected:
        logger.warning("MQTT: unexpected disconnect, will reconnect automatically")


def on_subscribe(client, obj, mid, reason_codes, properties):
    logger.info("MQTT: subscribed")

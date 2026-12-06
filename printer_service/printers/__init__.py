import threading

# Serializes all printer I/O: print jobs (worker thread), status probes (status
# thread) and MQTT commands share one TSC socket endpoint / one Brother USB device.
device_lock = threading.Lock()


class UnsupportedSizeError(ValueError):
    """No printer command / label size is known for the job's pixel dimensions."""

    def __init__(self, width: int, height: int, printer: str):
        self.width = width
        self.height = height
        super().__init__(f"No {printer} label matches pixel size {width}x{height}")

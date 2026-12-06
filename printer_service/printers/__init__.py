class UnsupportedSizeError(ValueError):
    """No printer command / label size is known for the job's pixel dimensions."""

    def __init__(self, width: int, height: int, printer: str):
        self.width = width
        self.height = height
        super().__init__(f"No {printer} label matches pixel size {width}x{height}")

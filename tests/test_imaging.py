"""1-bit TSC bitmap conversion."""
import pytest
from PIL import Image

from printer_service import imaging
from printer_service.printers import tsc


@pytest.mark.parametrize("size", [(106, 106), (104, 100)])
def test_blank_label_prints_no_black_dots(size):
    # 106 px isn't a whole number of bytes: the 6 padding bits per row must be white (1),
    # otherwise they print as a black stripe in the gap between tape columns.
    data = imaging.to_bitmap_bytes(Image.new("L", size, 255))
    assert data == b"\xff" * tsc.bitmap_byte_count(*size)


def test_padding_keeps_label_content():
    data = imaging.to_bitmap_bytes(Image.new("L", (106, 2), 0))
    assert data == (b"\x00" * 13 + b"\x3f") * 2

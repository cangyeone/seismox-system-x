import struct
import pytest
from backend.seedlink4 import packet, MAX_PACKET_BYTES


class Socket:
    def __init__(self, data):
        self.data = data

    def recv(self, count):
        # Fragmented TCP reads, not assumed packet-aligned.
        part = self.data[: min(count, 3)]
        self.data = self.data[len(part) :]
        return part


def test_fragmented_frame():
    payload = b"waveform"
    sid = b"GE_MORC"
    frame = (
        b"SE2D" + struct.pack("<IQB", len(payload), 987654321, len(sid)) + sid + payload
    )
    assert packet(Socket(frame)) == (b"2D", "GE_MORC", 987654321, payload)


def test_packet_size_limit_and_disconnect():
    frame = b"SE2D" + struct.pack("<IQB", MAX_PACKET_BYTES + 1, 1, 0)
    with pytest.raises(ValueError):
        packet(Socket(frame))
    with pytest.raises(ConnectionError):
        packet(Socket(b"SE"))

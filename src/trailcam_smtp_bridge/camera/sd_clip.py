"""Provider-independent SD MP4 clip offers, requests and verified transfers."""
import hashlib
import struct
from dataclasses import dataclass

from ..video_jpeg import MAX_CLIP_BYTES
from .contracts import NETWORK_WAKE_EVENT, CameraError, Reason, Recording, Stage

_BLOCK = 1200
_VIDEO = 1


@dataclass(frozen=True, repr=False)
class ClipOffer:
    size: int
    digest: bytes
    filename: str


@dataclass(frozen=True, repr=False)
class VerifiedClip:
    recording: Recording
    filename: str
    data: bytes
    md5_hex: str
    sha256_hex: str
    brand: str


def parse_clip_offer(body: bytes) -> ClipOffer:
    if len(body) < 28 or not 1 <= body[6] <= len(body) - 28 or body[7] != 0:
        raise CameraError(Stage.DOWNLOAD, Reason.INVALID)
    size = int.from_bytes(body[8:12], 'little')
    digest = body[12:28]
    name = body[28:28 + body[6]]
    if (not 0 < size <= MAX_CLIP_BYTES or not any(digest) or not name.strip(b' .')
            or any(c < 32 or c > 126 for c in name) or any(t in name for t in (b'/', b'\\', b'..', b':'))):
        raise CameraError(Stage.DOWNLOAD, Reason.INVALID)
    return ClipOffer(size, digest, name.decode('ascii'))


def unique_videos(records, begin, end):
    """Select one full wire identity per SD second, longest first on collisions."""
    by_time = {}
    for row in records:
        if (row.valid() and 0 < row.length < 65535
                and row.event_type != NETWORK_WAKE_EVENT
                and begin <= row.start_time < end
                and (row.start_time not in by_time or row.key > by_time[row.start_time].key)):
            by_time[row.start_time] = row
    return tuple(by_time[t] for t in sorted(by_time))


class ClipTransfer:
    """The camera may repeat or reorder full blocks and pad the final block."""

    def __init__(self, recording: Recording, offer: ClipOffer):
        self.recording = recording
        self.offer = offer
        self.count = (offer.size + _BLOCK - 1) // _BLOCK
        self.blocks = {}
        self.duplicates = 0

    @property
    def complete(self) -> bool:
        return len(self.blocks) == self.count

    def add(self, body: bytes) -> None:
        if len(body) < 24:
            raise CameraError(Stage.DOWNLOAD, Reason.INVALID)
        stamp, = struct.unpack_from('<I', body, 4)
        if stamp != self.recording.start_time or body[10] != _VIDEO:
            raise CameraError(Stage.DOWNLOAD, Reason.IDENTITY)
        offset, size = struct.unpack_from('<II', body, 16)
        if (offset >= self.offer.size or offset % _BLOCK or size != min(_BLOCK, self.offer.size - offset)
                or len(body) - 24 not in (size, _BLOCK)):
            raise CameraError(Stage.DOWNLOAD, Reason.INVALID)
        chunk = body[24:24 + size]
        if offset in self.blocks:
            if self.blocks[offset] != chunk:
                raise CameraError(Stage.DOWNLOAD, Reason.INVALID)
            self.duplicates += 1
        else:
            self.blocks[offset] = chunk

    def finish(self) -> VerifiedClip:
        if not self.complete:
            raise CameraError(Stage.DOWNLOAD, Reason.INCOMPLETE)
        data = b''.join(self.blocks[offset] for offset in range(0, self.offer.size, _BLOCK))
        if hashlib.md5(data, usedforsecurity=False).digest() != self.offer.digest:
            raise CameraError(Stage.DOWNLOAD, Reason.CHECKSUM)
        if (len(data) < 16 or data[4:8] != b'ftyp'
                or not 16 <= int.from_bytes(data[:4], 'big') <= len(data)):
            raise CameraError(Stage.DOWNLOAD, Reason.INVALID)
        return VerifiedClip(self.recording, self.offer.filename, data, self.offer.digest.hex(),
                            hashlib.sha256(data).hexdigest(), data[8:12].decode('ascii', errors='replace'))


def clip_metadata_request(row: Recording) -> bytes:
    return struct.pack('<4I5xB2xIHBB', 3, 0, 16, 0x0104, _VIDEO, *row.key)


def clip_data_request(recording: Recording, transfer: ClipTransfer) -> bytes:
    return struct.pack('<4I4xIBB1202xIII', 3, 0, 1224, 0x0106, recording.start_time,
                       0, _VIDEO, transfer.count, 0, transfer.offer.size)

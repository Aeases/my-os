import argparse
import array
import asyncio
import logging
import os
import signal
import sys

import pyatv
import pyatv.protocols.raop as raop
from pyatv.const import Protocol
from pyatv.interface import MediaMetadata
from pyatv.protocols.raop.audio_source import AudioSource

RATE = 44100
CHANNELS = 2
SAMPLE_SIZE = 2
FRAME = CHANNELS * SAMPLE_SIZE

BUFFER = int(0.25 * RATE)
SMOOTHING = 0.005
DEADBAND = int(0.01 * RATE)
SKIP_AHEAD = int(0.1 * RATE)
LIVE_DURATION = 24 * 60 * 60
PASSWORD_REQUIRED = 3

log = logging.getLogger("airplay-sender")


class FifoSource(AudioSource):
    def __init__(self, path, name):
        self.name = name
        self.fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
        self.buf = bytearray()
        self.level = None
        self.underruns = self.skips = self.dropped = self.repeated = 0
        asyncio.get_running_loop().add_reader(self.fd, self._read)

    def _read(self):
        try:
            while chunk := os.read(self.fd, 65536):
                self.buf += chunk
        except BlockingIOError:
            pass

    async def readframes(self, nframes):
        size = nframes * FRAME
        buffered = len(self.buf) // FRAME
        if self.level is None:
            if buffered < BUFFER:
                return bytes(size)
            self.level = buffered
        if buffered < nframes:
            self.underruns += 1
            self.level = None
            out = bytes(self.buf) + bytes(size - len(self.buf))
            self.buf.clear()
        else:
            out = self.consume(buffered, nframes)
        samples = array.array("h", out)
        if sys.byteorder == "little":
            samples.byteswap()
        return samples.tobytes()

    def consume(self, buffered, nframes):
        self.level += SMOOTHING * (buffered - self.level)
        error = self.level - BUFFER
        if error > SKIP_AHEAD:
            self.skips += 1
            self.level = BUFFER
            log.info("buffer %.0f ms over target, skipping ahead", error / RATE * 1000)
            take = buffered - BUFFER + nframes
        elif error > DEADBAND:
            self.dropped += 1
            take = nframes + 1
        elif error < -DEADBAND:
            self.repeated += 1
            take = nframes - 1
        else:
            take = nframes
        take = min(take, buffered) * FRAME
        chunk = bytes(self.buf[:take])
        del self.buf[:take]
        size = nframes * FRAME
        if len(chunk) >= size:
            return chunk[len(chunk) - size:]
        return chunk + chunk[-FRAME:] * ((size - len(chunk)) // FRAME)

    async def close(self):
        if self.fd is None:
            return
        asyncio.get_running_loop().remove_reader(self.fd)
        os.close(self.fd)
        self.fd = None

    async def get_metadata(self):
        return MediaMetadata(title=self.name, duration=LIVE_DURATION)

    @property
    def sample_rate(self):
        return RATE

    @property
    def channels(self):
        return CHANNELS

    @property
    def sample_size(self):
        return SAMPLE_SIZE

    @property
    def duration(self):
        return LIVE_DURATION


_open_source = raop.open_source


async def _open_passthrough(source, *args):
    if isinstance(source, AudioSource):
        return source
    return await _open_source(source, *args)


raop.open_source = _open_passthrough


async def find(host, timeout):
    loop = asyncio.get_running_loop()
    for conf in await pyatv.scan(loop, hosts=[host], protocol=Protocol.RAOP, timeout=timeout):
        return conf
    raise SystemExit(f"no AirPlay speaker answered at {host}")


async def run(args):
    conf = await find(args.host, args.scan_timeout)
    if conf.get_service(Protocol.RAOP).requires_password:
        log.error("%s requires a password, which isn't supported: turn it off in its AirPlay settings",
                  conf.name)
        return PASSWORD_REQUIRED
    source = FifoSource(args.fifo, args.title or conf.name)
    log.info("connecting to %s (%s)", conf.name, args.host)
    atv = await pyatv.connect(conf, asyncio.get_running_loop(), protocol=Protocol.RAOP)
    if args.volume is not None:
        await atv.audio.set_volume(args.volume)
    stream = asyncio.ensure_future(atv.stream.stream_file(source))

    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    stopped = asyncio.ensure_future(stop.wait())
    await asyncio.wait([stream, stopped], return_when=asyncio.FIRST_COMPLETED)

    log.info("stopping (underruns %d, skipped ahead %d times, dropped %d and repeated %d frames)",
             source.underruns, source.skips, source.dropped, source.repeated)
    stream.cancel()
    try:
        await stream
    except (asyncio.CancelledError, Exception) as err:
        if not isinstance(err, asyncio.CancelledError):
            log.error("stream failed: %s", err)
    atv.close()
    await source.close()
    return 0 if stop.is_set() else 1


def main():
    parser = argparse.ArgumentParser(description="Stream a PipeWire pipe sink to an AirPlay speaker")
    parser.add_argument("--host", required=True, help="speaker address")
    parser.add_argument("--fifo", required=True, help="FIFO the pipe sink writes into")
    parser.add_argument("--title", help="track title shown on the speaker")
    parser.add_argument("--volume", type=float, help="speaker volume, 0-100")
    parser.add_argument("--scan-timeout", type=float, default=5)
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(levelname)s %(name)s: %(message)s")
    sys.exit(asyncio.run(run(args)))


if __name__ == "__main__":
    main()

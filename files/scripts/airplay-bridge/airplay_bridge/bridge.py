import asyncio
import json
import logging
import os
import re
import signal
import socket
import sys
import time

SINK_PREFIX = "airplay."
RUNTIME_DIR = os.path.join(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"), "airplay-bridge")
RESYNC_SECONDS = 5
BROWSE_TIMEOUT_SECONDS = 5
GONE_GRACE_SECONDS = 60
IDLE_STOP_SECONDS = 15
# Browsers hold video back by the latency the sink reports, so this is the real delay:
# pyatv's 1.5 s ((22050 + 44100) / 44100), the sender's 0.25 s BUFFER, and ~0.07 s in the speaker.
LATENCY_SECONDS = float(os.environ.get("AIRPLAY_LATENCY", 1.5 + 0.25 + 0.07))

log = logging.getLogger("airplay-bridge")


def unescape(name):
    raw = re.sub(rb"\\(\d{3})", lambda m: bytes([int(m.group(1))]), name.encode())
    return raw.decode(errors="replace")


def slug(name):
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "speaker"


async def run(*cmd, check=True, timeout=None):
    proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise
    if check and proc.returncode:
        raise RuntimeError(f"{cmd[0]} {cmd[1]} failed: {err.decode().strip()}")
    return out.decode()


class Speaker:
    def __init__(self, ident, name, host):
        self.ident, self.name, self.host = ident, name, host
        self.key = None
        self.last_seen = time.monotonic()


class Bridge:
    def __init__(self):
        self.speakers = {}
        self.running = set()
        self.idle_since = {}
        self.procs = {}
        self.local_host = socket.gethostname().split(".")[0].lower() + ".local"

    def keys(self):
        return {s.key: s for s in self.speakers.values() if s.key}

    def assign_key(self, speaker):
        taken = self.keys()
        key = slug(speaker.name)
        if key in taken and taken[key] is not speaker:
            key = f"{key}-{slug(speaker.ident)[-4:]}"
        speaker.key = key

    def on_browse(self, line):
        fields = line.rstrip("\n").split(";")
        if fields[0] == "=" and len(fields) >= 9 and fields[2] == "IPv4":
            ident, _, name = unescape(fields[3]).partition("@")
            host, addr = fields[6].lower(), fields[7]
            if host == self.local_host or not name:
                return
            speaker = self.speakers.get(ident)
            if speaker is None:
                speaker = self.speakers[ident] = Speaker(ident, name, addr)
                self.assign_key(speaker)
                log.info("found %s at %s", name, addr)
            speaker.host, speaker.last_seen = addr, time.monotonic()
            self.write_env(speaker)

    async def browse(self):
        proc = await asyncio.create_subprocess_exec(
            "avahi-browse", "-p", "-r", "-k", "_raop._tcp", stdout=asyncio.subprocess.PIPE)
        while line := await proc.stdout.readline():
            self.on_browse(line.decode(errors="replace"))
        raise RuntimeError("avahi-browse exited")

    async def refresh_seen(self):
        try:
            out = await run("avahi-browse", "-p", "-r", "-k", "-t", "_raop._tcp",
                            check=False, timeout=BROWSE_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            log.warning("avahi-browse did not finish, skipping this refresh")
            return
        for line in out.splitlines():
            self.on_browse(line)

    def path(self, key, ext):
        return os.path.join(RUNTIME_DIR, f"{key}.{ext}")

    def write_env(self, speaker):
        path = self.path(speaker.key, "env")
        text = f"HOST={speaker.host}\nTITLE={speaker.name}\n"
        try:
            with open(path) as f:
                if f.read() == text:
                    return
        except FileNotFoundError:
            pass
        with open(path + ".tmp", "w") as f:
            f.write(text)
        os.replace(path + ".tmp", path)

    async def sink_states(self):
        sinks = json.loads(await run("pactl", "-f", "json", "list", "sinks"))
        return {s["name"][len(SINK_PREFIX):]: s["state"] for s in sinks if s["name"].startswith(SINK_PREFIX)}

    def conf(self, key, name):
        delay = (f"config = {{ max-delay = {LATENCY_SECONDS} latency = {LATENCY_SECONDS} }} "
                 'control = { "Delay (s)" = 0.0 }')
        return f"""context.spa-libs = {{
  audio.convert.* = audioconvert/libspa-audioconvert
  support.*       = support/libspa-support
}}
context.modules = [
  {{ name = libpipewire-module-rt flags = [ ifexists nofail ] }}
  {{ name = libpipewire-module-protocol-native }}
  {{ name = libpipewire-module-client-node }}
  {{ name = libpipewire-module-adapter }}
  {{ name = libpipewire-module-pipe-tunnel
    args = {{
      tunnel.mode = sink
      pipe.filename = {json.dumps(self.path(key, "fifo"))}
      audio.format = S16LE
      audio.rate = 44100
      audio.channels = 2
      audio.position = [ FL FR ]
      stream.props = {{
        node.name = "{SINK_PREFIX}{key}.pipe"
        media.class = Audio/Sink/Internal
      }}
    }}
  }}
  {{ name = libpipewire-module-filter-chain
    args = {{
      node.description = {json.dumps(name)}
      audio.channels = 2
      audio.position = [ FL FR ]
      filter.graph = {{
        nodes = [
          {{ type = builtin name = left label = delay {delay} }}
          {{ type = builtin name = right label = delay {delay} }}
        ]
        inputs = [ "left:In" "right:In" ]
        outputs = [ "left:Out" "right:Out" ]
      }}
      capture.props = {{
        node.name = "{SINK_PREFIX}{key}"
        media.class = Audio/Sink
        device.icon-name = audio-speakers
      }}
      playback.props = {{
        node.name = "{SINK_PREFIX}{key}.out"
        media.class = "Stream/Output/Audio/Internal"
        node.passive = true
        target.object = "{SINK_PREFIX}{key}.pipe"
        node.dont-reconnect = true
        stream.dont-remix = true
      }}
    }}
  }}
]
"""

    async def start(self, key, name):
        proc = self.procs.get(key)
        if proc:
            if proc.returncode is None:
                return
            log.warning("output for %s exited (%s), restarting", name, proc.returncode)
            await self.stop_sender(key)
        with open(self.path(key, "conf"), "w") as f:
            f.write(self.conf(key, name))
        self.procs[key] = await asyncio.create_subprocess_exec("pipewire", "-c", self.path(key, "conf"))
        if not proc:
            log.info("added output for %s (%.2f s latency)", name, LATENCY_SECONDS)

    async def remove(self, key):
        await self.stop_sender(key)
        proc = self.procs.pop(key, None)
        if proc and proc.returncode is None:
            proc.terminate()
            await proc.wait()
        for ext in ("fifo", "env", "conf"):
            try:
                os.unlink(self.path(key, ext))
            except FileNotFoundError:
                pass
        log.info("removed output %s", key)

    async def resync(self):
        now = time.monotonic()
        for key, speaker in self.keys().items():
            if now - speaker.last_seen > GONE_GRACE_SECONDS:
                log.info("%s is gone", speaker.name)
                await self.remove(key)
                del self.speakers[speaker.ident]
            else:
                await self.start(key, speaker.name)
        await self.follow_sinks()

    async def start_sender(self, key):
        log.info("%s started playing", key)
        await run("systemctl", "--user", "start", f"airplay-sender@{key}.service", check=False)

    async def stop_sender(self, key):
        self.running.discard(key)
        self.idle_since.pop(key, None)
        await run("systemctl", "--user", "stop", f"airplay-sender@{key}.service", check=False)

    async def follow_sinks(self):
        now = time.monotonic()
        keys = self.keys()
        for key, state in (await self.sink_states()).items():
            if key not in keys:
                continue
            if state == "RUNNING":
                self.idle_since.pop(key, None)
                if key not in self.running:
                    self.running.add(key)
                    await self.start_sender(key)
            elif key in self.running:
                since = self.idle_since.setdefault(key, now)
                if now - since >= IDLE_STOP_SECONDS:
                    log.info("%s idle, stopping sender", key)
                    await self.stop_sender(key)

    async def events(self):
        proc = await asyncio.create_subprocess_exec("pactl", "subscribe", stdout=asyncio.subprocess.PIPE)
        while line := await proc.stdout.readline():
            if b"on sink #" in line:
                await self.follow_sinks()
        raise RuntimeError("pactl subscribe exited; pipewire-pulse went away")

    async def ticker(self):
        while True:
            await asyncio.sleep(RESYNC_SECONDS)
            await self.refresh_seen()
            await self.resync()

    async def shutdown(self):
        for key in list(self.procs):
            await self.remove(key)


async def main_async():
    os.makedirs(RUNTIME_DIR, exist_ok=True)
    bridge = Bridge()
    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    tasks = [asyncio.ensure_future(t) for t in (bridge.browse(), bridge.events(), bridge.ticker())]
    stopped = asyncio.ensure_future(stop.wait())
    done, _ = await asyncio.wait([*tasks, stopped], return_when=asyncio.FIRST_COMPLETED)
    for task in tasks:
        task.cancel()
    await bridge.shutdown()
    failed = [t for t in done if t is not stopped and t.exception()]
    for task in failed:
        log.error("%s", task.exception())
    return 1 if failed else 0


def main():
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    sys.exit(asyncio.run(main_async()))


if __name__ == "__main__":
    main()

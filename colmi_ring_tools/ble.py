"""Bluetooth LE transport for the rings (bleak).

SAFETY: bytes reach a ring through exactly two methods:
  RingSession._write()          16-byte commands; refuses anything that
                                protocol.is_permitted_v1() rejects; writes
                                ONLY to the V1 characteristic (6e400002)
  RingSession._write_bigdata()  big-data requests; refuses anything that
                                protocol.is_permitted_v2() rejects; writes
                                ONLY to the V2 characteristic (de5bf72a)
Do not add another write path. live_heart_rate(), raw_stream() and measure()
at the end of this file send their packets through _write() like everything
else. A ring without the V1 write characteristic is
refused at connect: 16-byte commands are never sent on the big-data
characteristic (some R09 units are reported to want that; ours do not).

Every packet sent or received is written to the CaptureLog before it is parsed.
"""

from __future__ import annotations

import asyncio
import datetime
from dataclasses import dataclass, field
from typing import Any, Callable

from . import protocol
from .capture import CaptureLog

CONNECT_TIMEOUT = 20.0
SETTLE_DELAY = 2.0  # wait after enabling notifications, before the introduction
HANDSHAKE_TIMEOUT = 1.0  # how long to wait for a reply to the introduction (none is documented)
DRAIN_QUIET = 0.3  # before a history request: wait until nothing has arrived for this long
DRAIN_ROUNDS = 10  # ... but give up waiting for quiet after this many rounds
DISCONNECTED_MESSAGE = "The ring disconnected."
SCAN_ATTEMPTS = 3
WINERROR_RADIO_OFF = -2147020577  # ERROR_DEVICE_NOT_READY as an HRESULT

RADIO_OFF_MESSAGE = "Bluetooth is off or not available on this PC. Turn Bluetooth on and try again."


class RingError(Exception):
    """A failure with a plain-language message that is safe to show the user."""


@dataclass(frozen=True)
class FoundRing:
    address: str
    name: str | None
    rssi: int | None
    model: str | None


def not_found_message(address: str) -> str:
    return (
        f"Could not connect to {address}. Is the QRing app or a phone still connected to it? "
        "Is it on the charger / awake? (An R09 stops advertising about 30 s after a disconnect.)"
    )


def friendly_error(exc: BaseException, address: str = "") -> str:
    """Turn a bleak / OS exception into one plain sentence."""
    if isinstance(exc, RingError):
        return str(exc)
    kind = type(exc).__name__
    if kind == "BleakBluetoothNotAvailableError":
        return RADIO_OFF_MESSAGE
    if isinstance(exc, OSError) and getattr(exc, "winerror", None) == WINERROR_RADIO_OFF:
        return RADIO_OFF_MESSAGE
    if kind == "BleakDeviceNotFoundError" or isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return not_found_message(address or "the ring")
    return f"Error talking to {address or 'the ring'}: {kind}: {exc}"


# --- Scanning ---------------------------------------------------------------


async def _bleak_discover(timeout: float) -> dict:
    from bleak import BleakScanner

    return await BleakScanner.discover(timeout=timeout, return_adv=True)


async def scan(
    timeout: float = 10.0,
    all_devices: bool = False,
    *,
    discover: Callable[[float], Any] | None = None,
    on_retry: Callable[[int, int], None] | None = None,
) -> list[FoundRing]:
    """List nearby rings (or every BLE device if all_devices), strongest signal first.

    Rings are matched by advertised name only: the command service UUID is not
    in the advertisement. Windows scanning is unreliable, so an empty result is
    retried up to SCAN_ATTEMPTS times; each attempt takes the full timeout.
    on_retry(attempt, total) is called before every attempt after the first.
    """
    discover = discover or _bleak_discover
    found: list[FoundRing] = []
    for attempt in range(1, SCAN_ATTEMPTS + 1):
        if attempt > 1 and on_retry is not None:
            on_retry(attempt, SCAN_ATTEMPTS)
        try:
            results = await discover(timeout)
        except Exception as exc:
            raise RingError(friendly_error(exc)) from exc
        found = []
        for device, adv in results.values():
            name = adv.local_name or device.name
            model = protocol.ring_model_from_name(name)
            if model is None and not all_devices:
                continue
            found.append(FoundRing(device.address, name, adv.rssi, model))
        if found:
            break
    found.sort(key=lambda r: (-(r.rssi if r.rssi is not None else -999), r.address))
    return found


# --- Session ----------------------------------------------------------------


def _bleak_client(address: str, **kwargs: Any) -> Any:
    from bleak import BleakClient

    return BleakClient(address, **kwargs)


def _text(raw: bytes) -> str:
    return bytes(raw).decode("utf-8", errors="replace").strip("\x00 \r\n")


class RingSession:
    """One connection to one ring. Use as `async with RingSession(address, capture) as ring:`."""

    def __init__(
        self,
        address: str,
        capture: CaptureLog,
        name: str | None = None,
        *,
        client_factory: Callable[..., Any] | None = None,
        connect_timeout: float | None = None,
        settle_delay: float | None = None,
        handshake_timeout: float | None = None,
        drain_quiet: float | None = None,
    ) -> None:
        self.address = address
        self.name = name
        self.capture = capture
        self.hardware: str | None = None
        self.firmware: str | None = None
        self.write_char: str | None = None
        self.bigdata_char: str | None = None  # where big-data requests go, if the ring has it
        self.notify_chars: list[str] = []
        self.unsolicited: list[bytes] = []  # received packets / frames that answered no request
        self.on_packet: Callable[[str, bytes], None] | None = None  # (char uuid, data), rx only
        # Called for every packet sent and received: (direction "tx"/"rx", char uuid, data).
        self.on_raw: Callable[[str, str, bytes], None] | None = None
        self.last_collect_packets = 0  # reply packets fed to the collector by the last collect()
        self.last_collect_refused = False  # the last collect() was ended by an error reply
        self.disconnected = asyncio.Event()
        self._client_factory = client_factory or _bleak_client
        self._connect_timeout = CONNECT_TIMEOUT if connect_timeout is None else connect_timeout
        self._settle_delay = SETTLE_DELAY if settle_delay is None else settle_delay
        self._handshake_timeout = (
            HANDSHAKE_TIMEOUT if handshake_timeout is None else handshake_timeout
        )
        self._drain_quiet = DRAIN_QUIET if drain_quiet is None else drain_quiet
        self._client: Any = None
        self._waiting: tuple[int, asyncio.Future] | None = None
        self._collecting: tuple[int, asyncio.Queue] | None = None  # (reply opcode, packets)
        self._frames: tuple[int, asyncio.Queue] | None = None  # (big-data type, whole frames)
        self._live: asyncio.Queue | None = None  # 1e / 69 packets, while a live session or measurement runs
        self._raw: asyncio.Queue | None = None  # a1 packets, while a raw stream runs
        self._assembler = protocol.BigDataAssembler()
        self._rx_count = 0
        self._request_lock = asyncio.Lock()
        self._stop_written_at: float | None = None  # loop time of the last stop / off packet written

    @property
    def model(self) -> str | None:
        return protocol.ring_model_from_hardware(self.hardware) or protocol.ring_model_from_name(self.name)

    def _event(self, note: str) -> None:
        self.capture.event(self.address, self.name, note)

    # -- connect / disconnect --

    async def __aenter__(self) -> "RingSession":
        await self.connect()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.disconnect()

    async def connect(self) -> None:
        self._event("connecting")
        self.disconnected.clear()
        try:
            self._client = self._client_factory(
                self.address,
                disconnected_callback=self._on_disconnect,
                timeout=self._connect_timeout,
            )
            await self._client.connect()
        except Exception as exc:
            self._event(f"connect failed: {type(exc).__name__}: {exc}")
            raise RingError(friendly_error(exc, self.address)) from exc
        except BaseException:  # Ctrl+C / cancellation: let go of the ring, then re-raise
            self._event("connect interrupted")
            await self.disconnect()
            raise
        try:
            await self._setup()
        except Exception as exc:
            self._event(f"setup failed: {type(exc).__name__}: {exc}")
            await self.disconnect()
            raise RingError(friendly_error(exc, self.address)) from exc
        except BaseException:  # Ctrl+C / cancellation: __aexit__ will not run, so release here
            self._event("setup interrupted")
            await self.disconnect()
            raise

    async def _setup(self) -> None:
        if self.name is None:
            try:
                self.name = self._client.name or None
            except Exception:
                pass
        self._event("connected")
        services = self._client.services

        def has(uuid: str) -> bool:
            return services.get_characteristic(uuid) is not None

        self.hardware = await self._read_string(protocol.CHAR_HW_REV, has)
        self.firmware = await self._read_string(protocol.CHAR_FW_REV, has)
        self._event(f"device info: hardware={self.hardware!r} firmware={self.firmware!r}")

        if has(protocol.CHAR_WRITE_V1):
            self.write_char = protocol.CHAR_WRITE_V1
        elif has(protocol.CHAR_WRITE_V2):
            # Some R09 units reportedly take 16-byte commands on the big-data
            # characteristic. Not verified on our rings, and the safety rule is
            # that only the three big-data requests go there. So: refuse.
            self._event("V1 write characteristic missing; refusing to send commands on V2")
            raise RingError(
                f"{self.address} has only the big-data service, not the command characteristic "
                "(6e400002). colmi-ring-tools does not send commands on the big-data characteristic."
            )
        else:
            raise RingError(
                f"{self.address} has no ring command characteristic. Is it really a Colmi ring?"
            )
        for uuid in (protocol.CHAR_NOTIFY_V1, protocol.CHAR_NOTIFY_V2):
            if has(uuid):
                await self._client.start_notify(uuid, self._on_notify)
                self.notify_chars.append(uuid)
        self._event("notifications on: " + (", ".join(self.notify_chars) or "none"))
        if has(protocol.CHAR_WRITE_V2) and protocol.CHAR_NOTIFY_V2 in self.notify_chars:
            self.bigdata_char = protocol.CHAR_WRITE_V2

        await asyncio.sleep(self._settle_delay)
        # Introduction: some rings ignore everything until they get this.
        await self.request(
            protocol.phone_name_request(), protocol.OP_PHONE_NAME, timeout=self._handshake_timeout
        )
        await self._clear_leftover_raw_mode()

    async def _clear_leftover_raw_mode(self) -> None:
        """Send a1 05 once, before anything else is started. A ring left in raw mode
        (a1 04) by an older colmi-ring-tools / app version or a crash keeps its PPG sensor and
        LEDs on with no notifications, and a disconnect does not end that; a1 05
        does, and it is harmless when raw mode is not on. Written without response;
        never raises and never fails the connect. It does not arm the stop-flush
        wait in disconnect(): every command sends something after it anyway, and a
        plain `battery` should not pay 0.3 s for a precaution."""
        armed = self._stop_written_at
        try:
            await self._write(protocol.raw_stop())
            self._event("connect cleanup: raw stop (a1 05) sent")
        except Exception as exc:
            self._event(f"connect cleanup: raw stop (a1 05) not sent: {type(exc).__name__}: {exc}")
        finally:
            self._stop_written_at = armed

    async def _read_string(self, uuid: str, has: Callable[[str], bool]) -> str | None:
        if not has(uuid):
            return None
        try:
            return _text(await self._client.read_gatt_char(uuid)) or None
        except Exception as exc:
            self._event(f"could not read {uuid}: {type(exc).__name__}: {exc}")
            return None

    async def disconnect(self) -> None:
        client, self._client = self._client, None
        if client is None:
            return
        try:
            await self._let_stop_go_out()
        finally:
            try:
                await client.disconnect()
                self._event("disconnected")
            except Exception as exc:
                self._event(f"disconnect failed: {type(exc).__name__}: {exc}")

    async def _let_stop_go_out(self) -> None:
        """Commands are written without response, so a stop / off packet written
        just before the link is closed may never leave the PC. If one was written
        less than STOP_FLUSH_PAUSE ago, wait out the rest before disconnecting."""
        written, self._stop_written_at = self._stop_written_at, None
        if written is None or self.disconnected.is_set():
            return
        wait = written + STOP_FLUSH_PAUSE - asyncio.get_running_loop().time()
        if wait > 0:
            self._event(f"waiting {wait:.2f} s so the stop packet goes out before disconnecting")
            await asyncio.sleep(wait)

    def _on_disconnect(self, _client: Any) -> None:
        if self._client is not None:
            self._event("connection lost")
        self.disconnected.set()

    # -- receive --

    def _on_notify(self, sender: Any, data: bytearray) -> None:
        packet = bytes(data)
        char_uuid = str(getattr(sender, "uuid", sender))
        # Capture first, parse after.
        self.capture.write(
            direction="rx", address=self.address, name=self.name, char_uuid=char_uuid, data=packet
        )
        self._rx_count += 1
        self._hook("rx", char_uuid, packet)
        if char_uuid == protocol.CHAR_NOTIFY_V2 and (
            self._assembler.pending or packet[:1] == bytes([protocol.OP_BIGDATA])
        ):
            self._on_bigdata(packet)
        else:
            waiting = self._waiting
            collecting = self._collecting
            if waiting is not None and not waiting[1].done() and _answers(packet, waiting[0]):
                waiting[1].set_result(packet)
            elif collecting is not None and _answers(packet, collecting[0]):
                collecting[1].put_nowait(packet)
            elif self._live is not None and _is_live(packet):
                self._live.put_nowait(packet)
            elif self._raw is not None and _is_raw(packet):
                self._raw.put_nowait(packet)
            else:
                self.unsolicited.append(packet)
        if self.on_packet is not None:
            self.on_packet(char_uuid, packet)

    def _on_bigdata(self, fragment: bytes) -> None:
        """One notification of a big-data reply: join fragments, hand over whole frames."""
        frame = self._assembler.feed(fragment)
        for warning in self._assembler.warnings:
            self._event(f"big data: {warning}")
        self._assembler.warnings.clear()
        if frame is None:
            return
        waiting = self._frames
        if waiting is not None and frame[1] == waiting[0]:
            waiting[1].put_nowait(frame)
        else:
            self._event(f"big-data frame type 0x{frame[1]:02x} was not asked for; kept as unsolicited")
            self.unsolicited.append(frame)

    def _hook(self, direction: str, char_uuid: str, data: bytes) -> None:
        if self.on_raw is None:
            return
        try:
            self.on_raw(direction, char_uuid, data)
        except Exception as exc:  # a failing mirror must not stop the transport
            self._event(f"on_raw hook failed: {type(exc).__name__}: {exc}")

    # -- send --

    async def _write(self, packet: bytes) -> None:
        """THE ONLY PLACE 16-BYTE COMMANDS ARE WRITTEN TO A RING. Re-checks the allowlist."""
        if not isinstance(packet, (bytes, bytearray)) or len(packet) != protocol.PACKET_LEN:
            raise ValueError("refusing to send: not a 16-byte packet")
        packet = bytes(packet)
        if packet[0] in protocol.ALLOWED_OPCODES and not protocol.verify_packet(packet):
            raise ValueError("refusing to send: bad checksum")
        if not protocol.is_permitted_v1(packet):
            self._event(f"refused to send {packet.hex()} (not a permitted command)")
            raise protocol.UnsafeOpcodeError(
                f"{packet.hex()} (opcode 0x{packet[0]:02x}) is not a permitted command; refusing to send"
            )
        if self._client is None or self.write_char != protocol.CHAR_WRITE_V1:
            raise RingError("not connected")
        if self.disconnected.is_set():
            raise RingError(DISCONNECTED_MESSAGE)
        if self._assembler.pending:
            self._event("dropped an unfinished big-data frame before sending a new request")
            self._assembler.reset()
        self.capture.write(
            direction="tx",
            address=self.address,
            name=self.name,
            char_uuid=protocol.CHAR_WRITE_V1,
            data=packet,
        )
        self._hook("tx", protocol.CHAR_WRITE_V1, packet)
        await self._client.write_gatt_char(protocol.CHAR_WRITE_V1, packet, response=False)
        if packet[0] == protocol.OP_MEASURE_STOP or packet[:2] in _STOP_HEADS:
            self._stop_written_at = asyncio.get_running_loop().time()

    async def _write_bigdata(self, data: bytes) -> None:
        """THE ONLY PLACE BIG-DATA REQUESTS ARE WRITTEN TO A RING. Three byte strings pass."""
        if not protocol.is_permitted_v2(data):
            shown = bytes(data).hex() if isinstance(data, (bytes, bytearray)) else repr(data)
            self._event(f"refused to send big-data request {shown} (not permitted)")
            raise protocol.UnsafeOpcodeError(
                f"{shown} is not a permitted big-data request; refusing to send"
            )
        data = bytes(data)
        if self._client is None:
            raise RingError("not connected")
        if self.bigdata_char != protocol.CHAR_WRITE_V2:
            raise RingError("this ring has no big-data characteristic")
        if self.disconnected.is_set():
            raise RingError(DISCONNECTED_MESSAGE)
        self.capture.write(
            direction="tx",
            address=self.address,
            name=self.name,
            char_uuid=protocol.CHAR_WRITE_V2,
            data=data,
        )
        self._hook("tx", protocol.CHAR_WRITE_V2, data)
        await self._client.write_gatt_char(protocol.CHAR_WRITE_V2, data, response=False)

    async def _send(self, write: Any) -> None:
        """Await a guarded write; turn transport failures into RingError."""
        try:
            await write
        except (ValueError, RingError):
            raise
        except Exception as exc:
            self._event(f"write failed: {type(exc).__name__}: {exc}")
            raise RingError(friendly_error(exc, self.address)) from exc

    async def _quiet(self) -> None:
        """Let stale packets from the previous request arrive (docs section 6c):
        wait until nothing has been received for one quiet period."""
        for _ in range(DRAIN_ROUNDS):
            seen = self._rx_count
            await asyncio.sleep(self._drain_quiet)
            if self._rx_count == seen:
                return

    async def _next(self, queue: asyncio.Queue, wait: float) -> Any:
        """Next item of `queue` within `wait` seconds (else TimeoutError).
        Raises RingError at once if the ring disconnects while waiting, so a
        dropped link is not sat out as a timeout and reported as "no answer"."""
        if not queue.empty():
            return queue.get_nowait()
        if self.disconnected.is_set():
            raise RingError(DISCONNECTED_MESSAGE)
        if wait <= 0:
            raise TimeoutError
        getter = asyncio.ensure_future(queue.get())
        gone = asyncio.ensure_future(self.disconnected.wait())
        try:
            done, _ = await asyncio.wait(
                {getter, gone}, timeout=wait, return_when=asyncio.FIRST_COMPLETED
            )
        finally:
            for task in (getter, gone):
                if not task.done():
                    task.cancel()
        if getter in done:
            return getter.result()
        if gone in done:
            self._event("the ring disconnected during a request")
            raise RingError(DISCONNECTED_MESSAGE)
        raise TimeoutError

    async def request(self, packet: bytes, reply_opcode: int, timeout: float = 5.0) -> bytes | None:
        """Send a packet and wait for its reply (or its error reply).

        Returns None on timeout: the ring sometimes never answers. Unsolicited
        packets are captured and kept in self.unsolicited but never end the wait.
        """
        async with self._request_lock:
            future: asyncio.Future = asyncio.get_running_loop().create_future()
            self._waiting = (reply_opcode, future)
            try:
                await self._write(packet)
                return await asyncio.wait_for(future, timeout)
            except (TimeoutError, asyncio.TimeoutError):
                self._event(f"no reply to opcode 0x{packet[0]:02x} within {timeout:g} s")
                return None
            except (ValueError, RingError):
                raise
            except Exception as exc:
                self._event(f"write failed: {type(exc).__name__}: {exc}")
                raise RingError(friendly_error(exc, self.address)) from exc
            finally:
                self._waiting = None

    async def collect(
        self,
        packet: bytes,
        reply_opcode: int,
        collector: Any,
        timeout: float = 30.0,
        idle_timeout: float = 8.0,
    ) -> bool:
        """Send one request and feed every 16-byte reply with reply_opcode to
        collector.feed() until collector.done, or nothing matching arrives for
        idle_timeout, or the overall timeout passes, or the ring sends an error
        reply. Returns collector.done.

        Before sending it waits for a quiet moment so stale packets from the
        previous request are not fed. Packets with another opcode (73, 2f, ...)
        are captured and kept in self.unsolicited, never fed.
        self.last_collect_packets says how many packets were fed, and
        self.last_collect_refused whether an error reply ended the wait.
        Raises RingError if the ring disconnects.
        """
        async with self._request_lock:
            await self._quiet()
            queue: asyncio.Queue = asyncio.Queue()
            loop = asyncio.get_running_loop()
            self.last_collect_packets = 0
            self.last_collect_refused = False
            self._collecting = (reply_opcode, queue)
            try:
                await self._send(self._write(packet))
                deadline = loop.time() + timeout
                while not collector.done:
                    wait = min(idle_timeout, deadline - loop.time())
                    try:
                        reply = await self._next(queue, wait)
                    except (TimeoutError, asyncio.TimeoutError):
                        self._event(
                            f"reply to opcode 0x{packet[0]:02x} stopped after "
                            f"{self.last_collect_packets} packets"
                        )
                        break
                    if protocol.is_error_reply(reply):
                        self._event(f"error reply to opcode 0x{packet[0]:02x}")
                        self.last_collect_refused = True
                        break
                    self.last_collect_packets += 1
                    collector.feed(reply)
                return bool(collector.done)
            finally:
                self._collecting = None

    async def bigdata_frames(
        self,
        data: bytes,
        expect_type: int,
        count: int = 1,
        timeout: float = 30.0,
        idle_timeout: float = 5.0,
        first_timeout: float | None = None,
    ) -> list[bytes]:
        """Send one big-data request and return up to `count` whole frames of
        expect_type (header + payload each). The first frame must be complete
        within first_timeout (default: `timeout`), but while pieces of a frame
        are still arriving the wait goes on, up to `timeout` overall. Each
        further frame must follow within idle_timeout. Frames of another type
        are kept in self.unsolicited. The CRC is NOT checked here.
        Raises RingError if the ring disconnects.
        """
        if first_timeout is None:
            first_timeout = timeout
        async with self._request_lock:
            await self._quiet()
            self._assembler.reset()
            queue: asyncio.Queue = asyncio.Queue()
            loop = asyncio.get_running_loop()
            frames: list[bytes] = []
            self._frames = (expect_type, queue)
            try:
                await self._send(self._write_bigdata(data))
                deadline = loop.time() + timeout
                while len(frames) < count:
                    wait = min(deadline - loop.time(), idle_timeout if frames else first_timeout)
                    seen = self._rx_count
                    try:
                        frames.append(await self._next(queue, wait))
                    except (TimeoutError, asyncio.TimeoutError):
                        if (
                            self._assembler.pending
                            and self._rx_count != seen
                            and loop.time() < deadline
                        ):
                            continue  # a frame is still coming in piece by piece
                        self._event(
                            f"big-data type 0x{expect_type:02x}: got {len(frames)} of {count} frames"
                        )
                        break
                return frames
            finally:
                self._frames = None

    async def bigdata_request(
        self, data: bytes, expect_type: int, timeout: float = 30.0
    ) -> bytes | None:
        """Send one big-data request; return the whole reply frame, or None on timeout."""
        frames = await self.bigdata_frames(data, expect_type, count=1, timeout=timeout)
        return frames[0] if frames else None

    # -- high level --

    async def read_setting(self, kind: str) -> protocol.SettingState | None:
        """Read one measurement setting. None if the ring does not answer (or answers oddly)."""
        packet = protocol.setting_read_request(kind)
        reply = await self.request(packet, packet[0])
        if reply is None or protocol.is_error_reply(reply):
            return None
        try:
            return protocol.parse_setting_reply(reply)
        except ValueError:
            return None

    async def read_goals(self) -> protocol.Goals | None:
        reply = await self.request(protocol.goals_read_request(), protocol.OP_GOALS)
        if reply is None or protocol.is_error_reply(reply):
            return None
        return protocol.parse_goals(reply)

    async def battery(self) -> protocol.BatteryInfo | None:
        reply = await self.request(protocol.battery_request(), protocol.OP_BATTERY)
        if reply is None or protocol.is_error_reply(reply):
            return None
        return protocol.parse_battery(reply)

    async def set_time(self, now: datetime.datetime | None = None) -> protocol.Capabilities | None:
        """Set the ring clock to local wall-clock time; the reply is the capability bitmap."""
        if now is None:
            now = datetime.datetime.now()
        offset = now.astimezone().utcoffset()
        self._event(f"set-time local={now.isoformat(timespec='seconds')} utc_offset={offset}")
        reply = await self.request(protocol.set_time_request(now), protocol.OP_SET_TIME)
        if reply is None or protocol.is_error_reply(reply):
            return None
        return protocol.parse_set_time_reply(reply)

    async def find(self) -> None:
        """Flash the LED. The docs list no reply; anything that does arrive is captured."""
        await self.request(protocol.find_device_request(), protocol.OP_FIND_DEVICE, timeout=1.0)

    async def info(self) -> dict:
        capabilities = await self.set_time()
        battery = await self.battery()
        return {
            "name": self.name,
            "address": self.address,
            "model": self.model,
            "hardware": self.hardware,
            "firmware": self.firmware,
            "battery": battery,
            "capabilities": capabilities,
        }


# A stop / off packet (6a .., 1e 02, a1 05, a1 02) is written without response. Closing
# the link right after it may drop it, and the ring would then keep measuring with its
# LEDs on. RingSession.disconnect() waits until this long after the last one.
STOP_FLUSH_PAUSE = 0.3
_STOP_HEADS = (
    bytes([protocol.OP_LIVE_HR, 0x02]),
    bytes([protocol.OP_RAW, 0x05]),
    bytes([protocol.OP_RAW, 0x02]),
)


def _answers(packet: bytes, reply_opcode: int) -> bool:
    # Only a 16-byte packet can be a reply. Odd-length ones (big-data frames on
    # the V2 characteristic) stay in `unsolicited`; they are already captured.
    if len(packet) != protocol.PACKET_LEN:
        return False
    if packet[0] == reply_opcode:
        return True
    return protocol.is_error_reply(packet) and (packet[0] & 0x7F) == reply_opcode


# --- Live heart rate --------------------------------------------------------

LIVE_FIRST_TIMEOUT = 10.0  # no packet at all this long after a start: that method is not working
LIVE_KEEPALIVE_PACKETS = 30  # send "continue" after this many received packets (as Gadgetbridge does)
LIVE_KEEPALIVE_SECONDS = 20.0  # ... and at least this often (the ring stops by itself after ~60 s)
LIVE_FALLBACK_PAUSE = 0.3  # between stopping one method and starting the other
LIVE_STALL_SECONDS = 15.0  # packets were arriving, then none for this long: the stream died, start it again
LIVE_STOP_RETRY_PAUSE = 0.2  # a stop packet that could not be written is tried once more after this

_LIVE_OPCODES = {"1e": protocol.OP_LIVE_HR, "69": protocol.OP_MEASURE}


def _is_live(packet: bytes) -> bool:
    """A packet for the live session: a 1e / 69 reading, or the error reply to one (9e ee / e9 ee)."""
    if len(packet) != protocol.PACKET_LEN:
        return False
    opcode = packet[0] & 0x7F if protocol.is_error_reply(packet) else packet[0]
    return opcode in (protocol.OP_LIVE_HR, protocol.OP_MEASURE)


@dataclass(frozen=True)
class LiveSample:
    """One live heart-rate packet, as handed to on_reading()."""

    hr: protocol.LiveHr  # method, bpm (0 = no value yet), error
    t: float  # monotonic clock (the event loop's) when it arrived
    elapsed: float  # seconds since the live session started


@dataclass
class LiveResult:
    method: str | None = None  # the method that delivered packets ("1e" / "69"), None if neither did
    tried: tuple[str, ...] = ()  # methods started, in order
    samples: tuple[LiveSample, ...] = ()  # every packet received, zeros and errors included
    error_replies: tuple[str, ...] = ()  # hex of each error reply (9e ee .. / e9 ee ..)
    ended: str = "completed"  # "completed" | "disconnected" | "refused" | "no data"
    restarts: int = 0  # times a method was started again because its stream had gone silent
    started: float = 0.0  # monotonic clock at the start of the session

    @property
    def valid(self) -> tuple[LiveSample, ...]:
        """Samples that carry a real value (non-zero bpm, no error)."""
        return tuple(s for s in self.samples if s.hr.valid)

    @property
    def first_bpm_s(self) -> float | None:
        """Seconds from the start to the first real value; None if there was none."""
        valid = self.valid
        return valid[0].elapsed if valid else None


async def live_heart_rate(
    session: RingSession,
    *,
    seconds: float,
    method: str = "auto",
    on_reading: Callable[[LiveSample], None] | None = None,
    first_timeout: float | None = None,
    keepalive_packets: int | None = None,
    keepalive_seconds: float | None = None,
    fallback_pause: float | None = None,
    stall_seconds: float | None = None,
) -> LiveResult:
    """Stream live heart rate from a connected ring for `seconds` seconds in total.

    method "1e": real-time stream (1e 01 start, 1e 03 keep-alive, 1e 02 stop).
    method "69": measurement session (69 01 01, 69 01 03, 6a 01 00 00).
    method "auto": "1e" first; if the ring answers it with an error reply or
    sends no 1e packet at all within first_timeout, stop it and use "69".

    on_reading(LiveSample) is called for every packet, including bpm 0 (no
    value yet) and "69" packets with an error flag. The keep-alive is sent
    after every keepalive_packets packets and at least every keepalive_seconds.

    A stream that dies: if packets were arriving and then none comes for
    stall_seconds (zeros count as packets), the method is stopped and started
    again. If the restarted method sends nothing within first_timeout, it
    counts as "no data" and "auto" goes on to the next method.

    The stop packet of whichever method was started is ALWAYS sent before this
    returns or raises (an exception in on_reading, Ctrl+C, a timeout), as long
    as the ring is still connected. If the ring disconnects, the session ends
    early with ended == "disconnected" and nothing more is sent.

    One thing at a time: the session's request lock is held throughout, so no
    other request (battery, sync) can run until the stop has been sent.
    """
    if method != "auto":
        protocol.live_hr_start(method)  # raises ValueError for an unknown method
    if not seconds > 0:
        raise ValueError(f"seconds must be more than 0, got {seconds!r}")
    methods = protocol.LIVE_HR_METHODS if method == "auto" else (method,)
    first_timeout = LIVE_FIRST_TIMEOUT if first_timeout is None else first_timeout
    keepalive_packets = LIVE_KEEPALIVE_PACKETS if keepalive_packets is None else keepalive_packets
    keepalive_seconds = LIVE_KEEPALIVE_SECONDS if keepalive_seconds is None else keepalive_seconds
    fallback_pause = LIVE_FALLBACK_PAUSE if fallback_pause is None else fallback_pause
    stall_seconds = LIVE_STALL_SECONDS if stall_seconds is None else stall_seconds

    loop = asyncio.get_running_loop()
    result = LiveResult()
    samples: list[LiveSample] = []
    errors: list[str] = []
    tried: list[str] = []

    async def run_one(name: str, queue: asyncio.Queue, deadline: float) -> str:
        """One method from start to stop. Returns "completed", "refused", "no data" or "stalled"."""
        opcode = _LIVE_OPCODES[name]
        started = False
        try:
            if not tried or tried[-1] != name:
                tried.append(name)
            started = True  # from here on a stop is owed, even if the start write itself fails
            await session._send(session._write(protocol.live_hr_start(name)))
            session._event(f"live heart rate: started method {name}")
            begun = last_keepalive = last_packet = loop.time()
            received = since_keepalive = 0
            while True:
                now = loop.time()
                if now >= deadline:
                    return "completed"
                limits = [deadline, last_keepalive + keepalive_seconds]
                if received == 0:
                    limits.append(begun + first_timeout)
                else:
                    limits.append(last_packet + stall_seconds)
                try:
                    packet = await session._next(queue, min(limits) - now)
                except (TimeoutError, asyncio.TimeoutError):
                    now = loop.time()
                    if received == 0 and now >= begun + first_timeout:
                        session._event(f"live heart rate: method {name} sent nothing in {first_timeout:g} s")
                        return "no data"
                    if received and now < deadline and now >= last_packet + stall_seconds:
                        session._event(f"live heart rate: method {name} went silent for {stall_seconds:g} s")
                        return "stalled"
                    if now < deadline and now >= last_keepalive + keepalive_seconds:
                        await session._send(session._write(protocol.live_hr_continue(name)))
                        last_keepalive, since_keepalive = now, 0
                    continue
                if protocol.is_error_reply(packet):
                    if packet[0] & 0x7F != opcode:
                        continue  # a late error reply to the method that was already stopped
                    errors.append(packet.hex())
                    session._event(f"live heart rate: error reply to method {name}")
                    return "refused"
                hr = protocol.parse_live_hr(packet)
                if hr is None or hr.method != name:
                    continue
                received += 1
                since_keepalive += 1
                result.method = name
                now = last_packet = loop.time()
                sample = LiveSample(hr, now, now - result.started)
                samples.append(sample)
                if on_reading is not None:
                    on_reading(sample)
                if since_keepalive >= keepalive_packets:
                    await session._send(session._write(protocol.live_hr_continue(name)))
                    last_keepalive, since_keepalive = loop.time(), 0
        finally:
            if started:
                await _live_stop(session, name)

    async with session._request_lock:
        await session._quiet()
        queue: asyncio.Queue = asyncio.Queue()
        session._live = queue
        result.started = loop.time()
        deadline = result.started + seconds
        try:
            for index, name in enumerate(methods):
                if index:
                    await asyncio.sleep(fallback_pause)
                while True:
                    result.ended = await run_one(name, queue, deadline)
                    if result.ended != "stalled":
                        break
                    # The stream died mid-session (run_one has sent its stop): start it again.
                    await asyncio.sleep(fallback_pause)
                    if loop.time() >= deadline:
                        result.ended = "completed"
                        break
                    result.restarts += 1
                if result.ended == "completed":
                    break
        except RingError:
            if not session.disconnected.is_set():
                raise
            result.ended = "disconnected"
        finally:
            session._live = None
            result.samples = tuple(samples)
            result.error_replies = tuple(errors)
            result.tried = tuple(tried)
    return result


async def _live_stop(session: RingSession, method: str) -> None:
    """Send the stop packet of a live method if the ring is still connected. Never raises."""
    if session._client is None or session.disconnected.is_set():
        session._event(f"live heart rate: no stop sent for method {method} (not connected)")
        return
    for attempt in (1, 2):
        try:
            await session._write(protocol.live_hr_stop(method))
            session._event(f"live heart rate: stopped method {method}")
            return
        except Exception as exc:
            session._event(f"live heart rate: stop for method {method} failed: {type(exc).__name__}: {exc}")
        if attempt == 2 or session._client is None or session.disconnected.is_set():
            return
        # once more: the ring would otherwise keep measuring until its own timeout
        await asyncio.sleep(LIVE_STOP_RETRY_PAUSE)


# --- Shared by the raw stream and the measurements ----------------------------

STOP_RETRY_PAUSE = 0.2  # a stop / off packet that could not be written is tried once more after this


async def _write_stop(session: RingSession, packet: bytes, what: str) -> bool:
    """Write a stop / off packet if the ring is still connected; one retry after
    STOP_RETRY_PAUSE if the write fails. Never raises. True if it was written."""
    for attempt in (1, 2):
        if session._client is None or session.disconnected.is_set():
            session._event(f"{what}: not sent (not connected)")
            return False
        try:
            await session._write(packet)
            session._event(f"{what}: sent")
            return True
        except Exception as exc:
            session._event(f"{what}: write failed: {type(exc).__name__}: {exc}")
        if attempt == 1:
            # once more: the ring would otherwise keep its LEDs on / keep measuring
            await asyncio.sleep(STOP_RETRY_PAUSE)
    return False


def packet_rate(times: Any) -> float | None:
    """Packets per second from arrival times: (n - 1) / (last - first). None below two packets."""
    times = list(times)
    if len(times) < 2 or times[-1] <= times[0]:
        return None
    return (len(times) - 1) / (times[-1] - times[0])


# --- Raw sensor stream (opcode a1, docs section 6) ----------------------------

RAW_FIRST_TIMEOUT = 10.0  # no a1 packet at all this long after "on": raw mode is not working
RAW_OFF_GAP = 0.2  # between the packets of the off sequence (a1 05, a1 05, a1 02)
RAW_OFF_SETTLE = 0.5  # after the off: packets that were already on their way
RAW_OFF_CHECK = 1.5  # ... then listen this long to see whether the ring really stopped


def _is_raw(packet: bytes) -> bool:
    return len(packet) == protocol.PACKET_LEN and packet[0] == protocol.OP_RAW


@dataclass(frozen=True)
class RawEvent:
    """One raw-stream packet, as handed to on_sample()."""

    sample: protocol.RawSample  # kind, fields, hex
    t: float  # monotonic clock (the event loop's) when it arrived
    elapsed: float  # seconds since the raw session started


def raw_counts(events: Any) -> dict[str, int]:
    counts: dict[str, int] = {}
    for event in events:
        counts[event.sample.kind] = counts.get(event.sample.kind, 0) + 1
    return counts


def raw_rates(events: Any) -> dict[str, float | None]:
    """Observed packets per second for each kind, from the arrival times."""
    times: dict[str, list[float]] = {}
    for event in events:
        times.setdefault(event.sample.kind, []).append(event.t)
    return {kind: packet_rate(ts) for kind, ts in times.items()}


@dataclass
class RawResult:
    events: tuple[RawEvent, ...] = ()  # every a1 packet received while the stream was on
    counts: dict = field(default_factory=dict)  # packets per kind
    rates: dict = field(default_factory=dict)  # observed Hz per kind (None below two packets)
    ended: str = "completed"  # "completed" | "disconnected" | "refused" | "no data"
    short_form: bool = False
    error_replies: tuple[str, ...] = ()  # hex of an a1 ee / a1 ff reply, if the ring refused
    # After the off sequence (a1 05, a1 05, a1 02): True = a1 packets kept arriving
    # even after the sequence was sent a second time, False = it went quiet,
    # None = not checked.
    still_streaming: bool | None = None
    off_resent: bool = False  # packets still came after the first off: the sequence was sent again
    hr: tuple[LiveSample, ...] = ()  # with_hr only: the 1e packets that arrived alongside
    hr_error_replies: tuple[str, ...] = ()
    started: float = 0.0  # monotonic clock at the start of the session

    @property
    def hr_rate(self) -> float | None:
        return packet_rate(s.t for s in self.hr)


async def raw_stream(
    session: RingSession,
    *,
    seconds: float,
    short_form: bool = False,
    on_sample: Callable[[RawEvent], None] | None = None,
    with_hr: bool = False,
    on_hr: Callable[[LiveSample], None] | None = None,
    first_timeout: float | None = None,
    off_gap: float | None = None,
    off_settle: float | None = None,
    off_check: float | None = None,
    keepalive_packets: int | None = None,
    keepalive_seconds: float | None = None,
) -> RawResult:
    """Stream raw sensor packets (a1 01 SpO2 channel, a1 02 PPG, a1 03
    accelerometer, anything else as "unknown") for `seconds` seconds.

    on = a1 04 04 (short_form: a1 04). The stream needs no keep-alive. Stock
    firmware sends ONE packet of each kind per second. on_sample(RawEvent) is
    called for every a1 packet. If none arrives within first_timeout the
    session ends with "no data"; an `a1 ee` or `a1 ff` reply ends it with "refused".

    off = a1 05, a1 05, a1 02, off_gap apart (a1 05 is what really ends a1 04
    on RT09CR2_3.00.03; a1 02 is kept for older firmware), ALWAYS before this
    returns or raises (an exception in on_sample, Ctrl+C), as long as the ring
    is still connected; each write is tried once more if it fails. After a
    normal end the ring is then listened to for off_check seconds (0 skips the
    check). If a1 packets still arrive, the whole off sequence is sent once
    more and the ring listened to again: result.off_resent says so, and
    result.still_streaming says whether packets kept coming after that.

    with_hr is the EXPERIMENT: start the 1e live heart-rate stream first, then
    raw on, to learn whether the ring runs both. 1e packets go to on_hr and
    result.hr, 1e 03 is sent as in live_heart_rate(), and both are stopped at
    the end (raw off first, then 1e 02).

    One thing at a time: the session's request lock is held throughout, so a
    measurement, a live session or a sync request cannot run alongside.
    """
    if not seconds > 0:
        raise ValueError(f"seconds must be more than 0, got {seconds!r}")
    on_packet = protocol.raw_on(bool(short_form))
    first_timeout = RAW_FIRST_TIMEOUT if first_timeout is None else first_timeout
    off_gap = RAW_OFF_GAP if off_gap is None else off_gap
    off_settle = RAW_OFF_SETTLE if off_settle is None else off_settle
    off_check = RAW_OFF_CHECK if off_check is None else off_check
    keepalive_packets = LIVE_KEEPALIVE_PACKETS if keepalive_packets is None else keepalive_packets
    keepalive_seconds = LIVE_KEEPALIVE_SECONDS if keepalive_seconds is None else keepalive_seconds

    loop = asyncio.get_running_loop()
    result = RawResult(short_form=bool(short_form))
    events: list[RawEvent] = []
    errors: list[str] = []
    hr_samples: list[LiveSample] = []
    hr_errors: list[str] = []

    async def body(queue: asyncio.Queue, deadline: float) -> str:
        begun = last_keepalive = loop.time()
        since_keepalive = 0
        while True:
            now = loop.time()
            if now >= deadline:
                return "completed"
            limits = [deadline]
            if not events:
                limits.append(begun + first_timeout)
            if with_hr:
                limits.append(last_keepalive + keepalive_seconds)
            try:
                packet = await session._next(queue, min(limits) - now)
            except (TimeoutError, asyncio.TimeoutError):
                now = loop.time()
                if not events and now >= begun + first_timeout:
                    session._event(f"raw stream: nothing arrived in {first_timeout:g} s")
                    return "no data"
                if with_hr and now < deadline and now >= last_keepalive + keepalive_seconds:
                    await session._send(session._write(protocol.live_hr_continue("1e")))
                    last_keepalive, since_keepalive = now, 0
                continue
            now = loop.time()
            if _is_raw(packet):
                if protocol.is_raw_refusal(packet):
                    errors.append(packet.hex())
                    session._event("raw stream: error reply")
                    return "refused"
                sample = protocol.parse_raw(packet)
                if sample is None:
                    continue
                event = RawEvent(sample, now, now - result.started)
                events.append(event)
                if on_sample is not None:
                    on_sample(event)
                continue
            if not with_hr:
                continue
            if protocol.is_error_reply(packet):
                hr_errors.append(packet.hex())
                continue
            hr = protocol.parse_live_hr(packet)
            if hr is None or hr.method != "1e":
                continue
            hr_sample = LiveSample(hr, now, now - result.started)
            hr_samples.append(hr_sample)
            since_keepalive += 1
            if on_hr is not None:
                on_hr(hr_sample)
            if since_keepalive >= keepalive_packets:
                await session._send(session._write(protocol.live_hr_continue("1e")))
                last_keepalive, since_keepalive = loop.time(), 0

    async with session._request_lock:
        await session._quiet()
        queue: asyncio.Queue = asyncio.Queue()
        session._raw = queue
        if with_hr:
            session._live = queue
        result.started = loop.time()
        deadline = result.started + seconds
        raw_owed = hr_owed = False
        try:
            try:
                if with_hr:
                    hr_owed = True  # from here on a stop is owed, even if the start write fails
                    await session._send(session._write(protocol.live_hr_start("1e")))
                    session._event("raw stream: live heart rate (1e) started first [experiment]")
                raw_owed = True
                await session._send(session._write(on_packet))
                session._event("raw stream: on")
                result.ended = await body(queue, deadline)
            except RingError:
                if not session.disconnected.is_set():
                    raise
                result.ended = "disconnected"
            finally:
                try:
                    if raw_owed:
                        await _raw_off(session, off_gap)
                finally:
                    if hr_owed:
                        await _live_stop(session, "1e")
            if result.ended != "disconnected" and off_check > 0:
                result.still_streaming = await _raw_still_streaming(session, queue, off_settle, off_check)
                if result.still_streaming:
                    # The ring is not free yet. Do not count on a disconnect to end raw
                    # mode (it does not): send the whole off sequence once more.
                    session._event("raw stream: sending the off sequence again")
                    result.off_resent = True
                    await _raw_off(session, off_gap)
                    result.still_streaming = await _raw_still_streaming(
                        session, queue, off_settle, off_check
                    )
        finally:
            session._raw = None
            if with_hr:
                session._live = None
            result.events = tuple(events)
            result.counts = raw_counts(events)
            result.rates = raw_rates(events)
            result.error_replies = tuple(errors)
            result.hr = tuple(hr_samples)
            result.hr_error_replies = tuple(hr_errors)
    return result


def raw_off_sequence() -> tuple[bytes, ...]:
    """The raw-off sequence: a1 05 twice (what really ends a1 04 on
    RT09CR2_3.00.03), then a1 02 once (the off of older firmware)."""
    return (protocol.raw_stop(), protocol.raw_stop(), protocol.raw_off())


async def _raw_off(session: RingSession, gap: float) -> None:
    """Send a1 05, a1 05, a1 02, `gap` apart, if the ring is still connected. Never raises."""
    packets = raw_off_sequence()
    for number, packet in enumerate(packets, 1):
        name = "stop a1 05" if packet[1] == 0x05 else "off a1 02"
        await _write_stop(session, packet, f"raw stream {name} ({number} of {len(packets)})")
        if session._client is None or session.disconnected.is_set():
            return
        if number < len(packets):
            await asyncio.sleep(gap)


async def _raw_still_streaming(
    session: RingSession, queue: asyncio.Queue, settle: float, check: float
) -> bool | None:
    """After the off: True if a1 packets are still arriving. None if the ring went away."""
    loop = asyncio.get_running_loop()
    await asyncio.sleep(settle)
    while not queue.empty():
        queue.get_nowait()
    deadline = loop.time() + check
    try:
        while True:
            packet = await session._next(queue, deadline - loop.time())
            if _is_raw(packet) and not protocol.is_raw_refusal(packet):
                session._event("raw stream: packets are STILL arriving after the off sequence")
                return True
    except (TimeoutError, asyncio.TimeoutError):
        return False
    except RingError:
        return None


# --- Everything off (the `sensors-off` command) -------------------------------


def sensors_off_packets(hardware: str | None) -> tuple[bytes, ...]:
    """Every stop / off this code knows, in the order sensors_off() sends them:
    a1 05, a1 05, a1 02 (raw), 1e 02 (live HR), 6a 03 / 08 / 0a 00 00 (SpO2,
    stress, HRV) and 6a 0b 00 00 (temperature) ONLY when the hardware string
    identifies an R09."""
    packets = [*raw_off_sequence(), protocol.live_hr_stop("1e")]
    kinds = ["spo2", "stress", "hrv"]
    if protocol.ring_model_from_hardware(hardware) == "R09":
        kinds.append("temperature")
    packets += [protocol.measure_stop(kind) for kind in kinds]
    return tuple(packets)


async def sensors_off(session: RingSession, gap: float | None = None) -> list[tuple[bytes, bool]]:
    """Send every stop / off packet (sensors_off_packets()), `gap` apart, written
    without response. Never raises for a failed write. Returns (packet, written)
    for each. Holds the request lock, so nothing else runs alongside."""
    gap = RAW_OFF_GAP if gap is None else gap
    sent: list[tuple[bytes, bool]] = []
    async with session._request_lock:
        packets = sensors_off_packets(session.hardware)
        for number, packet in enumerate(packets, 1):
            written = await _write_stop(session, packet, f"sensors off {packet[:2].hex()} ({number} of {len(packets)})")
            sent.append((packet, written))
            if number < len(packets) and session._client is not None and not session.disconnected.is_set():
                await asyncio.sleep(gap)
    return sent


# --- On-demand measurements (69 / 6a, docs section 5) -------------------------

MEASURE_TIMEOUTS = {"spo2": 90.0, "stress": 90.0, "hrv": 150.0, "temperature": 90.0}
MEASURE_FIRST_TIMEOUT = 20.0  # no 69 packet at all this long after the start: not working
MEASURE_KEEPALIVE_SECONDS = 10.0  # 69 <type> 03 at least this often ...
MEASURE_KEEPALIVE_PACKETS = 10  # ... and after this many packets (about one a second)
MEASURE_HOLD = 3  # the same plausible value in this many consecutive packets = the result
MEASURE_SETTLE_SECONDS = 5.0  # a plausible value, then silence this long = the result (HRV sends ONE)


@dataclass(frozen=True)
class MeasureSample:
    """One measurement reply, as handed to on_packet()."""

    measure: protocol.Measure  # kind, error, value, tail_hex, ibi_ms
    t: float  # monotonic clock (the event loop's) when it arrived
    elapsed: float  # seconds since the measurement started


@dataclass
class MeasureResult:
    kind: str
    value: float | None = None  # the result in display units (% / ms / degrees C), None if there was none
    raw: int | None = None  # ... and as the byte the ring sent
    confirmed: bool = False  # True: the value was held for MEASURE_HOLD consecutive packets
    # "value" (held), "single value" (a value, then the ring went quiet), "timeout",
    # "no data" (no reply at all), "refused" (error reply), "disconnected"
    ended: str = "timeout"
    samples: tuple[MeasureSample, ...] = ()  # every reply, zeros and errors included
    error_replies: tuple[str, ...] = ()
    started: float = 0.0

    @property
    def zero_frames(self) -> int:
        """Replies that said "still measuring" (value 0, no error flag)."""
        return sum(1 for s in self.samples if not s.measure.value and not s.measure.error)

    @property
    def first_value_s(self) -> float | None:
        for s in self.samples:
            if s.measure.plausible:
                return s.elapsed
        return None

    @property
    def ibi_values(self) -> tuple[int, ...]:
        """Every non-zero u16 at bytes 6..7 (the unreplicated inter-beat-interval report)."""
        return tuple(s.measure.ibi_ms for s in self.samples if s.measure.ibi_ms)

    @property
    def final(self) -> bool:
        """True if `value` is a result the ring settled on (not just the last thing seen at a timeout)."""
        return self.value is not None and self.ended in ("value", "single value")


async def measure(
    session: RingSession,
    kind: str,
    *,
    timeout: float | None = None,
    on_packet: Callable[[MeasureSample], None] | None = None,
    first_timeout: float | None = None,
    keepalive_seconds: float | None = None,
    keepalive_packets: int | None = None,
    settle_seconds: float | None = None,
    hold: int | None = None,
) -> MeasureResult:
    """One on-demand measurement: kind "spo2", "stress", "hrv" or "temperature".

    start 69 <type> 01, keep-alive 69 <type> 03 (every keepalive_seconds and
    after every keepalive_packets replies; never into the silence after a
    value, and one packet late if it falls due on a value), stop 6a <type> 00 00. Replies are
    69 <type> <err> <value>, about one a second, value 0 = still measuring
    (SpO2 sends ~50 of those first, HRV on an R09 ~114).

    It ends when
      - the same plausible value arrived in `hold` consecutive packets ("value"),
      - a plausible value arrived and the ring then sent nothing for
        settle_seconds ("single value": HRV sends one value and stops),
      - `timeout` seconds passed (default 90, HRV 150). The last plausible value
        seen, if any, is still returned, with confirmed False,
      - no reply at all came within first_timeout ("no data"), the ring answered
        with an error reply ("refused"), or it disconnected.

    on_packet(MeasureSample) is called for every reply. The stop packet is
    ALWAYS sent before this returns or raises, as long as the ring is still
    connected, with one retry if the write fails. The session's request lock
    is held throughout: nothing else runs alongside.
    """
    start = protocol.measure_start(kind)  # raises ValueError for an unknown kind
    timeout = MEASURE_TIMEOUTS[kind] if timeout is None else timeout
    if not timeout > 0:
        raise ValueError(f"timeout must be more than 0, got {timeout!r}")
    first_timeout = MEASURE_FIRST_TIMEOUT if first_timeout is None else first_timeout
    keepalive_seconds = MEASURE_KEEPALIVE_SECONDS if keepalive_seconds is None else keepalive_seconds
    keepalive_packets = MEASURE_KEEPALIVE_PACKETS if keepalive_packets is None else keepalive_packets
    settle_seconds = MEASURE_SETTLE_SECONDS if settle_seconds is None else settle_seconds
    hold = MEASURE_HOLD if hold is None else hold

    loop = asyncio.get_running_loop()
    result = MeasureResult(kind)
    samples: list[MeasureSample] = []
    errors: list[str] = []

    async def body(queue: asyncio.Queue, deadline: float) -> str:
        begun = last_keepalive = last_packet = loop.time()
        since_keepalive = run = 0
        held_back = False  # a keep-alive that was due when a value arrived, put off by one packet
        while True:
            now = loop.time()
            if now >= deadline:
                return "timeout"
            # While a plausible value is pending (run > 0) the keep-alive timer is
            # off: the ring may have delivered its ONE result and gone quiet (HRV),
            # and a continue sent then could start the measurement again.
            limits = [deadline]
            if not run:
                limits.append(last_keepalive + keepalive_seconds)
            if not samples:
                limits.append(begun + first_timeout)
            elif run:
                limits.append(last_packet + settle_seconds)
            try:
                packet = await session._next(queue, min(limits) - now)
            except (TimeoutError, asyncio.TimeoutError):
                now = loop.time()
                if not samples and now >= begun + first_timeout:
                    session._event(f"measure {kind}: no reply in {first_timeout:g} s")
                    return "no data"
                if run and now >= last_packet + settle_seconds:
                    return "single value"
                if not run and now < deadline and now >= last_keepalive + keepalive_seconds:
                    await session._send(session._write(protocol.measure_continue(kind)))
                    last_keepalive, since_keepalive = now, 0
                continue
            if protocol.is_error_reply(packet):
                if packet[0] & 0x7F != protocol.OP_MEASURE:
                    continue
                errors.append(packet.hex())
                session._event(f"measure {kind}: error reply")
                return "refused"
            reply = protocol.parse_measure(packet)
            if reply is None or reply.kind != kind:
                continue  # a heart-rate packet or another type: not ours
            now = last_packet = loop.time()
            sample = MeasureSample(reply, now, now - result.started)
            samples.append(sample)
            since_keepalive += 1
            if reply.plausible:
                run = run + 1 if reply.value == result.raw and run else 1
                result.raw = reply.value
                result.value = protocol.measure_value(kind, reply.value)
            else:
                run = 0
            if on_packet is not None:
                on_packet(sample)
            if run >= hold:
                result.confirmed = True
                return "value"
            if since_keepalive >= keepalive_packets or (run and now >= last_keepalive + keepalive_seconds):
                if run and not held_back:
                    # This may be the ring's one and only value. Wait for one more
                    # packet: if the ring is still sending, the keep-alive goes out then.
                    held_back = True
                else:
                    await session._send(session._write(protocol.measure_continue(kind)))
                    last_keepalive, since_keepalive, held_back = loop.time(), 0, False

    async with session._request_lock:
        await session._quiet()
        queue: asyncio.Queue = asyncio.Queue()
        session._live = queue
        result.started = loop.time()
        owed = False
        try:
            try:
                owed = True  # from here on a stop is owed, even if the start write itself fails
                await session._send(session._write(start))
                session._event(f"measure {kind}: started")
                result.ended = await body(queue, result.started + timeout)
            except RingError:
                if not session.disconnected.is_set():
                    raise
                result.ended = "disconnected"
            finally:
                if owed:
                    await _write_stop(session, protocol.measure_stop(kind), f"measure {kind} stop")
        finally:
            session._live = None
            result.samples = tuple(samples)
            result.error_replies = tuple(errors)
    return result

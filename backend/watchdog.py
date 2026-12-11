"""systemd watchdog heartbeat for the decode loop.

The unit sets WatchdogSec. The decode loop calls the returned function every
pass; if a native decoder call never returns, the heartbeats stop and systemd
restarts the service. Outside systemd (no NOTIFY_SOCKET) it does nothing.
"""
import os
import socket
import time


def heartbeat(interval=2.0):
    address = os.environ.get('NOTIFY_SOCKET', '')
    if not address or not hasattr(socket, 'AF_UNIX'):
        return lambda: None
    if address.startswith('@'):
        address = '\0' + address[1:]
    channel = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    last = [0.0]

    def beat():
        now = time.monotonic()
        if now - last[0] >= interval:
            last[0] = now
            try:
                channel.sendto(b'WATCHDOG=1', address)
            except OSError:
                pass
    return beat

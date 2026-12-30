"""Login shells on pseudo-terminals that outlive the client connections watching them."""
import asyncio
import fcntl
import io
import os
import pty
import re
import signal
import struct
import termios
import threading
import time

SCROLLBACK = 256 * 1024
LOG_DIR = os.path.join(os.environ.get("AGENT_LOGS_DIR") or os.path.join(os.path.dirname(__file__), "logs"), "shells")

_MODE = re.compile(rb"\x1b\[\?([\d;]+)([hl])")

_shells: dict[str, "Shell"] = {}


class Shell:
    def __init__(self, shell_id: str, cwd: str, cols: int, rows: int):
        os.makedirs(LOG_DIR, exist_ok=True)
        # Everything the shell prints, raw; its tail seeds the scrollback so output outlives a server restart.
        self.log = io.open(os.path.join(LOG_DIR, f"{shell_id}.log"), "a+b", buffering=0)
        self.log.seek(max(self.log.seek(0, os.SEEK_END) - SCROLLBACK, 0))
        self.buf = bytearray(self.log.read())
        self.start = 0  # stream offset of buf[0]
        # DEC private modes (alternate screen, mouse tracking) set by output already trimmed from buf.
        self.modes: dict[bytes, bytes] = {}
        self.exited = False
        self.changed = asyncio.Event()
        self._record(f"\r\n\x1b[2m[shell started {time.strftime('%Y-%m-%d %H:%M:%S')} in {cwd}]\x1b[0m\r\n".encode())
        self.pid, self.fd = pty.fork()
        if self.pid == 0:
            try:
                os.chdir(cwd)
                shell = os.environ.get("SHELL") or "/bin/zsh"
                # launchd starts the server without LANG, and zsh then draws UTF-8 as escapes.
                os.execve(shell, [shell, "-l"], {"LANG": "en_US.UTF-8", **os.environ, "TERM": "xterm-256color"})
            finally:
                os._exit(1)
        self._winsize(cols, rows)
        os.set_blocking(self.fd, False)
        threading.Thread(target=os.waitpid, args=(self.pid, 0), daemon=True).start()
        self._loop = asyncio.get_running_loop()
        self._loop.add_reader(self.fd, self._read)

    def _read(self) -> None:
        try:
            data = os.read(self.fd, 65536)
        except BlockingIOError:
            return
        except OSError:
            data = b""
        if data:
            self._record(data)
        else:
            self.exited = True
            self._loop.remove_reader(self.fd)
            os.close(self.fd)
            self.log.close()
        self.changed.set()
        self.changed = asyncio.Event()

    def _record(self, data: bytes) -> None:
        self.log.write(data)
        self.buf += data
        drop = len(self.buf) - SCROLLBACK
        if drop > 0:
            for m in _MODE.finditer(self.buf, 0, drop + 16):
                if m.start() < drop:
                    self.modes.update((mode, m[2]) for mode in m[1].split(b";"))
            del self.buf[:drop]
            self.start += drop

    def since(self, pos: int | None) -> tuple[bytes, int]:
        """Output after stream offset `pos` (the whole scrollback for None or a trimmed offset), and the offset it ends at."""
        end = self.start + len(self.buf)
        if pos is None or pos < self.start:
            # A replay must restore the modes the trimmed output set, or a full-screen app's repaints land in the scrollback.
            return b"".join(b"\x1b[?" + mode + v for mode, v in self.modes.items()) + bytes(self.buf), end
        return bytes(self.buf[pos - self.start:]), end

    async def write(self, data: bytes) -> None:
        while data and not self.exited:
            try:
                data = data[os.write(self.fd, data):]
            except BlockingIOError:
                await asyncio.sleep(0.01)
            except OSError:
                return

    async def resize(self, cols: int, rows: int) -> None:
        """Set the window size; the current size again makes the app repaint, which a client replaying the scrollback needs."""
        if (cols, rows) == self.size:
            # A full-screen app repaints only on a size change, and only if it reads the interim size before the final one.
            self._winsize(cols, rows - 1)
            await asyncio.sleep(0.2)
        self._winsize(cols, rows)

    def _winsize(self, cols: int, rows: int) -> None:
        if not self.exited:
            fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
            self.size = (cols, rows)


def get(shell_id: str) -> Shell | None:
    return _shells.get(shell_id)


def open(shell_id: str, cwd: str, cols: int, rows: int) -> Shell:
    """The running shell with this id, or a new one in `cwd` if there is none or it exited."""
    shell = _shells.get(shell_id)
    if shell is None or shell.exited:
        shell = _shells[shell_id] = Shell(shell_id, cwd, cols, rows)
    return shell


def close(shell_id: str) -> None:
    shell = _shells.pop(shell_id, None)
    if shell and not shell.exited:
        try:
            os.kill(shell.pid, signal.SIGHUP)
        except ProcessLookupError:
            pass

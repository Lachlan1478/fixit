"""Login shells on pseudo-terminals that outlive the client connections watching them."""
import asyncio
import fcntl
import os
import pty
import signal
import struct
import termios
import threading

SCROLLBACK = 256 * 1024

_shells: dict[str, "Shell"] = {}


class Shell:
    def __init__(self, cwd: str, cols: int, rows: int):
        self.buf = bytearray()
        self.start = 0  # stream offset of buf[0]
        self.exited = False
        self.changed = asyncio.Event()
        self.pid, self.fd = pty.fork()
        if self.pid == 0:
            try:
                os.chdir(cwd)
                shell = os.environ.get("SHELL") or "/bin/zsh"
                # launchd starts the server without LANG, and zsh then draws UTF-8 as escapes.
                os.execve(shell, [shell, "-l"], {"LANG": "en_US.UTF-8", **os.environ, "TERM": "xterm-256color"})
            finally:
                os._exit(1)
        self.resize(cols, rows)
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
            self.buf += data
            drop = len(self.buf) - SCROLLBACK
            if drop > 0:
                del self.buf[:drop]
                self.start += drop
        else:
            self.exited = True
            self._loop.remove_reader(self.fd)
            os.close(self.fd)
        self.changed.set()
        self.changed = asyncio.Event()

    def since(self, pos: int | None) -> tuple[bytes, int]:
        """Output after stream offset `pos` (the whole scrollback for None or a trimmed offset), and the offset it ends at."""
        at = max(self.start if pos is None else pos, self.start) - self.start
        return bytes(self.buf[at:]), self.start + len(self.buf)

    async def write(self, data: bytes) -> None:
        while data and not self.exited:
            try:
                data = data[os.write(self.fd, data):]
            except BlockingIOError:
                await asyncio.sleep(0.01)
            except OSError:
                return

    def resize(self, cols: int, rows: int) -> None:
        if not self.exited:
            fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))


def get(shell_id: str) -> Shell | None:
    return _shells.get(shell_id)


def open(shell_id: str, cwd: str, cols: int, rows: int) -> Shell:
    """The running shell with this id, or a new one in `cwd` if there is none or it exited."""
    shell = _shells.get(shell_id)
    if shell is None or shell.exited:
        shell = _shells[shell_id] = Shell(cwd, cols, rows)
    return shell


def close(shell_id: str) -> None:
    shell = _shells.pop(shell_id, None)
    if shell and not shell.exited:
        try:
            os.kill(shell.pid, signal.SIGHUP)
        except ProcessLookupError:
            pass

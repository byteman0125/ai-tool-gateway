import os
import subprocess
import sys
import time
from contextlib import contextmanager
from typing import Iterator

import httpx


def start_server(module: str, port: int, env: dict[str, str] | None = None, stdout=None) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-m", "uvicorn", module, "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning"],
        env={**os.environ, **(env or {})},
        stdout=stdout,
    )


def wait_until_answering(url: str, process: subprocess.Popen, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"server for {url} exited with code {process.returncode}")
        try:
            # Longer than the health check's own 2 s limit, or a slow "unavailable" looks like no answer.
            httpx.get(f"{url}/health", timeout=5.0)
            return
        except httpx.HTTPError:
            time.sleep(0.1)
    raise RuntimeError(f"{url} did not answer within {timeout} s")


def stop_server(process: subprocess.Popen) -> None:
    process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()


@contextmanager
def running_server(module: str, port: int, env: dict[str, str] | None = None, stdout=None) -> Iterator[str]:
    """Start one more server for a single test, and stop it afterwards. Yields its URL."""
    url = f"http://127.0.0.1:{port}"
    process = start_server(module, port, env, stdout)
    try:
        wait_until_answering(url, process)
        yield url
    finally:
        stop_server(process)


class Server:
    def __init__(self, module: str, port: int, env: dict[str, str] | None = None) -> None:
        self.module = module
        self.port = port
        self.env = env
        self.url = f"http://127.0.0.1:{port}"
        self.process: subprocess.Popen | None = None

    def start(self) -> None:
        self.process = start_server(self.module, self.port, self.env)
        wait_until_answering(self.url, self.process)

    def kill(self) -> None:
        """Stop the process at once, with no chance to finish anything, like a crash."""
        self.process.kill()
        self.process.wait(timeout=5)
        self.process = None

    def stop(self) -> None:
        if self.process is not None:
            stop_server(self.process)
            self.process = None

    def restart(self) -> None:
        self.stop()
        self.start()

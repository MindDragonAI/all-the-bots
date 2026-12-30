"""Deadline-bound HTTP to a pinned numeric address, without proxies or redirects."""

import http.client
import socket
import ssl
import threading
import time
from concurrent.futures import Future


def interrupt(sock):
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    sock.close()


class Transport:
    socket_factory = staticmethod(socket.socket)

    def __init__(self):
        self.lock = threading.Lock()
        self.active = set()
        self.closed = threading.Event()
        self.resolvers = threading.BoundedSemaphore(8)

    def close(self):
        self.closed.set()
        with self.lock:
            for sock in self.active:
                interrupt(sock)

    def remaining(self, deadline):
        seconds = deadline - time.monotonic()
        if self.closed.is_set() or seconds <= 0:
            raise TimeoutError()
        return seconds

    def resolve(self, host, port, deadline):
        # getaddrinfo has no timeout. Limit even abandoned resolver threads.
        if not self.resolvers.acquire(False):
            raise TimeoutError()
        result = Future()

        def lookup():
            try:
                result.set_result(
                    socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
                )
            except Exception as exc:
                result.set_exception(exc)
            finally:
                self.resolvers.release()

        threading.Thread(target=lookup, daemon=True).start()
        while not result.done():
            try:
                return result.result(min(0.1, self.remaining(deadline)))
            except TimeoutError:
                self.remaining(deadline)
        return result.result()

    def request(self, url, address, method, path, body, headers, deadline, limit):
        family = socket.AF_INET6 if ":" in address[0] else socket.AF_INET
        conn = http.client.HTTPConnection(url.hostname, address[1])
        sock = self.socket_factory(family, socket.SOCK_STREAM)

        def expire():
            with self.lock:
                interrupt(sock)

        timer = None
        try:
            if url.scheme == "https":
                sock = ssl.create_default_context().wrap_socket(
                    sock, server_hostname=url.hostname, do_handshake_on_connect=False
                )
            with self.lock:
                seconds = self.remaining(deadline)
                self.active.add(sock)
            sock.settimeout(seconds)
            timer = threading.Timer(seconds, expire)
            timer.start()
            sock.connect(address)
            if url.scheme == "https":
                sock.do_handshake()
            conn.sock = sock
            conn.request(method, path, body, headers)
            with conn.getresponse() as response:
                if limit == 0:
                    return response.status, b""
                data = response.read(limit)
                self.remaining(deadline)
                return response.status, data
        finally:
            if timer:
                timer.cancel()
            with self.lock:
                self.active.discard(sock)
            conn.close()
            sock.close()

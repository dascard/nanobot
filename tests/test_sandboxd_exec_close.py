"""进程终态记录保留期间也必须立即释放 Docker Exec 独占的升级连接。"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import socket
import threading

import pytest

from sandboxd.process_manager import DockerExecHandle


class _Response:
    """模拟 SDK 附在 SocketIO 上并持有底层连接的流式响应。"""

    def __init__(self, connection: socket.socket, stream: socket.SocketIO, *, broken: bool):
        self.connection = connection
        self.stream = stream
        self.broken = broken
        self.closes = 0
        self.closed_early = False

    def close(self) -> None:
        self.closes += 1
        self.closed_early = self.stream.closed
        if self.broken:
            raise OSError("关闭响应时连接中断")
        self.stream.flush()
        self.stream.close()
        self.connection.close()


@pytest.mark.parametrize("broken", (False, True))
def test_finished_handles_do_not_retain_connections(broken):
    # 模拟进程账本保留句柄，不依赖删除记录、析构或垃圾回收。
    handles = []
    for index in range(20):
        connection, peer = socket.socketpair()
        with connection, peer, connection.makefile("rb", buffering=0) as stream:
            response = _Response(connection, stream, broken=broken)
            stream._response = response
            handle = DockerExecHandle(None, str(index), stream)
            handles.append(handle)
            assert handle.write(b"ok") == 2
            assert peer.recv(2) == b"ok"
            peer.sendall(b"\x01\0\0\0\0\0\0\x02ok")
            peer.shutdown(socket.SHUT_WR)
            assert list(handle.frames()) == [(1, b"ok")]
            handle.close()
            handle.close()
            assert connection.fileno() == -1 and stream.closed
            assert response.closes == 1 and not response.closed_early
            assert list(handle.frames()) == []
            with pytest.raises(OSError):
                handle.write(b"late")
    assert [item.exec_id for item in handles] == [str(i) for i in range(20)]


def test_shutting_down_a_process_without_response_owner_closes_both_layers():
    connection, peer = socket.socketpair()
    with connection, peer, connection.makefile("rb", buffering=0) as stream:
        handle = DockerExecHandle(None, "sample", stream)
        handle.close()
        assert stream.closed and connection.fileno() == -1


def test_concurrent_finish_and_cancel_only_close_response_once():
    connection, peer = socket.socketpair()
    with connection, peer, connection.makefile("rb", buffering=0) as stream:
        response = _Response(connection, stream, broken=False)
        stream._response = response
        handle = DockerExecHandle(None, "sample", stream)
        start = threading.Barrier(5)

        def close():
            start.wait(timeout=4)
            handle.close()

        with ThreadPoolExecutor(max_workers=5) as pool:
            futures = [pool.submit(close) for _ in range(5)]
            for future in futures:
                future.result(timeout=5)
        assert connection.fileno() == -1 and stream.closed
        assert response.closes == 1 and not response.closed_early


def test_cancellation_wakes_a_waiting_reader_without_new_output():
    connection, peer = socket.socketpair()
    with connection, peer, connection.makefile("rb", buffering=0) as stream:
        handle = DockerExecHandle(None, "waiting", stream)
        received = threading.Event()

        def read_frames():
            frames = handle.frames()
            assert next(frames) == (1, b"ok")
            received.set()
            try:
                return list(frames)
            except (ValueError, OSError):
                # 关闭动作先于下一次读取时，已有的迭代器会遇到已关闭的流。
                return []

        with ThreadPoolExecutor(max_workers=1) as pool:
            reader = pool.submit(read_frames)
            try:
                peer.sendall(b"\x01\0\0\0\0\0\0\x02ok")
                assert received.wait(3)
                handle.close()
                assert reader.result(timeout=3) == []
                assert connection.fileno() == -1
            finally:
                peer.close()

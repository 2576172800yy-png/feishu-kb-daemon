"""跨模块复用的轻量单实例文件锁工具（无重型依赖，保障 GUI 秒开与守护进程防双开）。"""
from __future__ import annotations

import os
from pathlib import Path


class SingleInstanceLock:
    """基于 Windows msvcrt 文件独占锁的单实例保护，防双开抢消息/撞编号。"""

    def __init__(self, lock_path: Path) -> None:
        self.lock_path = lock_path
        self._fp = None

    @staticmethod
    def is_locked(lock_path: Path) -> bool:
        """无副作用探测锁文件是否正被其他进程占用（不修改文件内容）。"""
        if not lock_path.exists():
            return False
        try:
            fd = os.open(lock_path, os.O_RDWR)
        except FileNotFoundError:
            return False
        except OSError:
            return True
        fp = os.fdopen(fd, "r+b")
        try:
            if os.name == "nt":
                import msvcrt

                fp.seek(0)
                msvcrt.locking(fp.fileno(), msvcrt.LK_NBLCK, 1)
                fp.seek(0)
                msvcrt.locking(fp.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(fp.fileno(), fcntl.LOCK_UN)
            return False
        except OSError:
            return True
        finally:
            try:
                fp.close()
            except OSError:
                pass

    def acquire(self) -> bool:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o666)
        fp = os.fdopen(fd, "r+b")
        try:
            if os.name == "nt":
                import msvcrt

                fp.seek(0)
                msvcrt.locking(fp.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            fp.seek(0)
            fp.truncate(0)
            # 字节 0 留作 Windows 强制锁占位符，PID 从字节 1 起写入以便他进程无阻塞读取
            fp.write(f" :{os.getpid()}\n".encode("ascii"))
            fp.flush()
            self._fp = fp
            return True
        except OSError:
            try:
                fp.close()
            except OSError:
                pass
            return False

    def release(self) -> None:
        if self._fp is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                self._fp.seek(0)
                msvcrt.locking(self._fp.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._fp.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            try:
                self._fp.close()
            except OSError:
                pass
            self._fp = None

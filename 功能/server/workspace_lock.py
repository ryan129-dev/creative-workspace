"""Only the owner of a workspace may run its startup recovery."""
from contextlib import contextmanager
import fcntl
from pathlib import Path


class WorkspaceBusyError(RuntimeError):
    pass


@contextmanager
def own_workspace(data_root: Path):
    data_root.mkdir(parents=True, exist_ok=True)
    # Keep the lock file in place. Closing the descriptor releases the kernel lock,
    # including after a crash. Unlinking it could let another process lock a new inode.
    with (data_root / ".workbench.lock").open("a+b") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise WorkspaceBusyError("该工作区已有服务或导入任务在运行。请复用现有工作台，可在资产库点击「扫描工作区」。") from exc
        yield

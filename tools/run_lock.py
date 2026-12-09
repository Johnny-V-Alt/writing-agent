"""OS-released exclusive lock for one public experiment data directory."""
import os
from pathlib import Path


class RunLock:
    def __init__(self,directory):self.path=Path(directory)/'.experiment.lock';self.file=None
    def acquire(self):
        self.file=self.path.open('a+b')
        try:
            self.file.seek(0,2)
            if self.file.tell()==0:self.file.write(b' ');self.file.flush()
            self.file.seek(0)
            if os.name=='nt':
                import msvcrt
                msvcrt.locking(self.file.fileno(),msvcrt.LK_NBLCK,1)
            else:
                import fcntl
                fcntl.flock(self.file.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
        except OSError as exc:
            self.file.close();self.file=None
            raise RuntimeError('Another experiment/recovery owns this data directory; no model call started') from exc
        return self
    def release(self):
        if self.file:
            try:
                self.file.seek(0)
                if os.name=='nt':
                    import msvcrt
                    msvcrt.locking(self.file.fileno(),msvcrt.LK_UNLCK,1)
                else:
                    import fcntl
                    fcntl.flock(self.file.fileno(),fcntl.LOCK_UN)
            finally:self.file.close();self.file=None
    def __enter__(self):return self.acquire()
    def __exit__(self,*args):self.release()

"""One-instance lock with the small part of the fcntl interface the bots use. Works on Linux, macOS and Windows."""
try:
    from fcntl import flock, LOCK_EX, LOCK_NB
except ImportError:
    import msvcrt
    LOCK_EX, LOCK_NB = 2, 4

    def flock(f, flags):
        msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK if flags & LOCK_NB else msvcrt.LK_LOCK, 1)

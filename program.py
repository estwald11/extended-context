"""Runs a program that an agent wrote for its original spreadsheets: python -I program.py <folder to work in> <files.json> < code
It may read those files and write in its own folder; other files, the network and other programs are closed to it.
(A guard against mistakes and against instructions hidden in documents, not a wall against a determined attacker.)"""
import datetime, io, json, math, os, re, sys, warnings
import openpyxl, openpyxl.utils, pandas as pd, xlrd

warnings.simplefilter("ignore")
sys.stdout.reconfigure(encoding="utf8")
code = sys.stdin.buffer.read().decode("utf8")
work = os.path.realpath(sys.argv[1])
files = {int(k): v for k, v in json.load(open(sys.argv[2], encoding="utf8")).items()}
os.chdir(work)
pd.set_option("display.width", 250, "display.max_columns", 60, "display.max_rows", 200, "display.max_colwidth", 80)
norm = lambda p: os.path.normcase(os.path.realpath(os.fsdecode(p)))
READ = tuple(norm(p) for p in [*files.values(), sys.prefix, sys.base_prefix, work])
CLOSED = ("subprocess.", "socket.", "ctypes.", "winreg.", "os.system", "os.exec", "os.spawn", "os.posix_spawn", "os.startfile", "os.kill", "urllib.", "http.", "ftplib.", "smtplib.", "webbrowser.", "shutil.", "_winapi.CreateProcess", "code.__new__", "sys._getframe_")
CHANGE = ("os.remove", "os.rename", "os.rmdir", "os.mkdir", "os.link", "os.symlink", "os.truncate", "os.chmod", "os.utime")


def guard(event, args):
    if event == "open" and isinstance(args[0], (str, bytes, os.PathLike)):
        path, mode, flags = norm(args[0]), args[1] or "", args[2] if len(args) > 2 and isinstance(args[2], int) else 0
        writes = any(c in mode for c in "wax+") if mode else bool(flags & (os.O_WRONLY | os.O_RDWR))
        if not path.startswith((norm(work),) if writes else READ):
            raise PermissionError(f"closed to this program: {args[0]}")
    elif event.startswith(CLOSED):
        raise PermissionError(f"closed to this program: {event}")
    elif event in ("os.listdir", "os.scandir") and not norm(args[0] or ".").startswith(READ):
        raise PermissionError(f"closed to this program: {args[0]}")
    elif event in CHANGE and not norm(args[0]).startswith(norm(work)):
        raise PermissionError(f"closed to this program: {event}")


sys.addaudithook(guard)
exec(compile(code, "program", "exec"), {"files": files, "pd": pd, "openpyxl": openpyxl, "xlrd": xlrd, "re": re, "math": math, "datetime": datetime, "__name__": "__main__"})

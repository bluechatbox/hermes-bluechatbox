"""Offline test of limits.py: the limits on one message's files together. Run: python tests/limits_sim.py"""
import asyncio
import importlib.util
import pathlib
import time

root = pathlib.Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("limits", root / "limits.py")
limits = importlib.util.module_from_spec(spec)
spec.loader.exec_module(limits)
n = 0


def check(ok, what):
    global n
    n += 1
    print(("ok: " if ok else "FAIL: ") + what)
    if not ok:
        raise SystemExit(1)


async def run(count, size=1000, slow=0.0, **kw):
    calls = []

    async def download(a, cap):
        calls.append(a)
        await asyncio.sleep(slow)
        return (a, size, "", False) if size <= cap else (None, 0, f"{a} is over the limit", True)

    m = limits.MessageFiles(download, 4000, **{"files": 5, "total": 10000, "seconds": 5, **kw})
    out = [await m.next(f"f{i}") for i in range(count)]
    return [g for g, _ in out if g], [p for _, p in out if p], m.note(), len(calls)


async def main():
    got, problems, note, _ = await run(3)
    check(len(got) == 3 and not problems and not note, "a normal message: every file")
    got, problems, note, calls = await run(50)
    check(len(got) == 5 and calls == 5 and note.startswith("45 more files"), "too many files: the first ones, and the person is told about the rest")
    got, problems, note, calls = await run(5, size=4000)
    check(len(got) == 2 and calls == 3 and note.startswith("3 more files"), "too much altogether: it stops at the total")
    got, problems, note, _ = await run(1, size=5000)
    check(problems == ["f0 is over the limit"] and not note, "one file over its own limit says so")
    t = time.monotonic()
    got, problems, note, _ = await run(5, slow=0.3, seconds=0.5)
    check(len(got) == 1 and time.monotonic() - t < 0.9 and note.startswith("4 more files"), "slow files: one time limit for the whole message")


asyncio.run(main())
print(f"All {n} checks passed.")

"""
# fastjson.py
JSON backend selection for Rankspy (Washiez Variant).

Parsing prefers, in order:
    1. pysimdjson (SIMD-accelerated parser)
    2. orjson
    3. the standard library ``json`` module

Serialising prefers orjson, then stdlib ``json`` (simdjson cannot serialise).

Both accelerators are optional (see requirements-fast.txt); with neither
installed this module behaves exactly like stdlib ``json``.

Set the environment variable ``RANKSPY_JSON_BACKEND`` to ``simdjson``,
``orjson`` or ``json`` to force a backend (useful for debugging/benchmarks).

Asyncio helpers (``aloads``, ``aload_file``, ``asave_file``)
------------------------------------------------------------
simdjson, orjson and stdlib ``json`` all hold the GIL for the whole of a
``loads``/``dumps`` call, so pushing them onto a thread does NOT unblock the
event loop on a normal (GIL) CPython build; it only adds hop overhead. What a
thread *can* take off the loop is file I/O, because ``read``/``write``
syscalls release the GIL. So:

* file reads/writes always run in the default executor;
* parsing runs inline, unless the interpreter is a free-threaded build with
  the GIL actually disabled *and* the payload is large, where a thread really
  does run in parallel;
* serialising always runs inline: the caller's object is live and mutated by
  the event loop, and serialising it from another thread would race with that.

Uses ``asyncio.to_thread`` where available (Python 3.9+) and falls back to
``run_in_executor`` on 3.8, so it works on every version CI tests.
"""
from __future__ import annotations

import asyncio
import functools
import json as _json
import os
import shutil
import sys
import tempfile
from typing import Any, Callable, Optional

JSONDecodeError = _json.JSONDecodeError

_FORCED = os.environ.get("RANKSPY_JSON_BACKEND", "").strip().lower()

try:
    if _FORCED in ("orjson", "json"):
        raise ImportError
    import simdjson as _simdjson  # type: ignore  # pylint: disable=import-error
except ImportError:
    _simdjson = None

try:
    if _FORCED == "json":
        raise ImportError
    import orjson as _orjson  # type: ignore  # pylint: disable=import-error
except ImportError:
    _orjson = None

if _simdjson is not None:
    _fast_loads: Callable[[Any], Any] = _simdjson.loads
    PARSE_BACKEND = "simdjson"
elif _orjson is not None:
    _fast_loads = _orjson.loads
    PARSE_BACKEND = "orjson"
else:
    _fast_loads = _json.loads
    PARSE_BACKEND = "json"

DUMP_BACKEND = "orjson" if _orjson is not None else "json"


def loads(data: Any) -> Any:
    """Parse JSON from ``str``/``bytes`` using the fastest available backend.

    If the fast backend rejects the input (genuinely malformed JSON, or
    something it is stricter about than stdlib, e.g. integers beyond 64 bits),
    the stdlib parser gets the final say, so callers always see
    ``json.JSONDecodeError`` for bad input and keep stdlib's leniency.
    """
    if _fast_loads is _json.loads:
        return _json.loads(data)
    try:
        return _fast_loads(data)
    except ValueError:
        return _json.loads(data)


def dumps_bytes(
    obj: Any,
    *,
    indent: Optional[int] = None,
    default: Optional[Callable[[Any], Any]] = None,
    sort_keys: bool = False,
) -> bytes:
    """Serialise to UTF-8 encoded JSON bytes."""
    if _orjson is not None and indent in (None, 2):
        option = _orjson.OPT_NON_STR_KEYS  # match stdlib: int keys -> strings
        if indent == 2:
            option |= _orjson.OPT_INDENT_2
        if sort_keys:
            option |= _orjson.OPT_SORT_KEYS
        try:
            return _orjson.dumps(obj, default=default, option=option)
        except TypeError:
            # orjson is stricter than stdlib (non-str keys, ints > 64 bits...)
            pass
    return _json.dumps(
        obj, indent=indent, default=default, sort_keys=sort_keys, ensure_ascii=False
    ).encode("utf-8")


def dumps(obj: Any, **kwargs: Any) -> str:
    """Serialise to a ``str``. Accepts the same keywords as ``dumps_bytes``."""
    return dumps_bytes(obj, **kwargs).decode("utf-8")


# --------------------------------------------------------------------------
# asyncio helpers
# --------------------------------------------------------------------------

# Below this size a thread hop (~50-100 us) costs more than parsing inline.
OFFLOAD_MIN_BYTES = 256 * 1024


def gil_enabled() -> bool:
    """True on a normal CPython build, or if an extension re-enabled the GIL.

    Evaluated at call time on purpose: on free-threaded builds, importing an
    extension that is not free-thread-safe switches the GIL back on at runtime.
    """
    check = getattr(sys, "_is_gil_enabled", None)  # exists on 3.13+
    return True if check is None else bool(check())


_to_thread = getattr(asyncio, "to_thread", None)  # added in Python 3.9


async def _run_blocking(func: Callable[..., Any], *args: Any) -> Any:
    """Run ``func`` in the default executor; prefer ``asyncio.to_thread``."""
    if _to_thread is not None:
        return await _to_thread(func, *args)
    loop = asyncio.get_running_loop()  # Python 3.8
    return await loop.run_in_executor(None, functools.partial(func, *args))


async def aloads(data: Any) -> Any:
    """``loads`` for coroutines. Inline unless a thread would truly run in parallel."""
    if len(data) >= OFFLOAD_MIN_BYTES and not gil_enabled():
        return await _run_blocking(loads, data)
    return loads(data)


def _read_bytes(path: str) -> bytes:
    with open(path, "rb") as f:
        return f.read()


def _write_atomic(path: str, payload: bytes) -> None:
    """Write via temp file + ``os.replace`` so a crash can't leave a torn file."""
    directory = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(
        dir=directory, prefix=os.path.basename(path) + ".", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        if os.path.exists(path):
            shutil.copymode(path, tmp)  # mkstemp creates 0600; keep original perms
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


async def aload_file(path: str) -> Any:
    """Read (in a thread) and parse a JSON file without blocking on disk I/O."""
    return await aloads(await _run_blocking(_read_bytes, path))


async def asave_file(path: str, obj: Any, **kwargs: Any) -> None:
    """Serialise inline (race-free), then write atomically in a thread."""
    payload = dumps_bytes(obj, **kwargs)
    await _run_blocking(_write_atomic, path, payload)

# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation
"""What the fuzz harnesses share: input decoding, output capture, seeds.

Nothing here loads the fuzzing engine. Each harness, a ``fuzz_*.py``
module beside this one, does that itself, inside its ``main``, so the
harnesses import without it and the unit suite can replay every seed.
"""

import atexit
import contextlib
import io
import shutil
import tempfile
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TypeVar

from snapshot_metadata import ActionError
from snapshot_metadata.workflow import emit_error

T = TypeVar("T")


class ContractBroken(AssertionError):
    """The code under test broke the contract a harness checks."""


def decode(data: bytes) -> str:
    """Text from fuzzer bytes, keeping what cannot be decoded.

    UTF-8-encoded surrogates decode to lone surrogates, as JSON's
    ``\\ud800`` escapes do; any other byte that is not UTF-8 decodes
    to one as well, as Python decodes an environment variable.
    """
    try:
        return data.decode("utf-8", "surrogatepass")
    except UnicodeDecodeError:
        return data.decode("utf-8", "surrogateescape")


def attempt(function: Callable[[], T]) -> T | ActionError:
    """Run ``function``, returning the ActionError it documents if raised.

    Any other exception propagates: it breaks the contract.
    """
    try:
        return function()
    except ActionError as exc:
        return exc


def emit_strictly(message: str) -> bytes:
    """Report ``message`` as cli.main does, on a strict UTF-8 stdout.

    The action runs Python with ``-E`` on a UTF-8 runner, so stdout
    refuses a lone surrogate. Returns the bytes written; raises
    ContractBroken when the annotation cannot be written as one line.
    """
    buffer = io.BytesIO()
    stream = io.TextIOWrapper(buffer, encoding="utf-8", newline="\n")
    try:
        with contextlib.redirect_stdout(stream):
            emit_error(message)
    except UnicodeEncodeError as exc:
        raise ContractBroken(f"error annotation is not UTF-8: {exc}") from exc
    written = buffer.getvalue()
    if not written.startswith(b"::error::") or written.count(b"\n") != 1:
        raise ContractBroken(f"error annotation is not one line: {written!r}")
    if b"\r" in written:
        raise ContractBroken(f"error annotation holds a carriage return: {written!r}")
    return written


def fuzz_argv(argv: Sequence[str], seeds: Sequence[bytes]) -> list[str]:
    """libFuzzer's arguments, with a seed directory appended.

    Unless an argument names an existing file, which means "run these
    inputs once", the seeds go to a temporary directory placed after
    any directories given, so libFuzzer keeps new inputs in the first.
    """
    arguments = list(argv)
    if any(Path(a).is_file() for a in arguments[1:] if not a.startswith("-")):
        return arguments
    directory = Path(tempfile.mkdtemp(prefix="fuzz-seeds-"))
    _ = atexit.register(shutil.rmtree, directory, True)
    for index, seed in enumerate(seeds):
        _ = (directory / f"seed-{index:03d}").write_bytes(seed)
    return [*arguments, str(directory)]

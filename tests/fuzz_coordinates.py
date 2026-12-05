# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation
"""Fuzz harness: reactor coordinates, as listed and as recorded.

Run from the repository root with ``python tests/fuzz_coordinates.py``
(Atheris installed); ``-runs=0`` or input files replay without fuzzing.

The first input byte picks the target; the rest is its input.

Even: ``parse_active_profiles`` reads the text as Maven's output.
"Read every module's coordinates from help:active-profiles output",
and "absent fails": it returns a non-empty, sorted, de-duplicated list
of exactly the projects listed, each field valid, or raises
ActionError. Every module accepted yields ``metadata_paths()`` that
stay inside the repository, and a ``record()`` that ``from_record``
reads back as the same module.

Odd: the bytes are fetch's coordinates record, which ``prune`` reads
back through ``_read_record``. "The record sits beside the baseline,
where build code can reach it, so a value that would not have passed
discovery is refused here too." ``_read_record`` returns exactly the
modules a JSON list of valid entries spells, in order, and raises
ActionError for anything else, and ``from_record`` reads each element
of a list as the module it spells or raises ActionError. The harness
reads the record as prune does, but not through ``prune_metadata``:
its coordinate check builds every directory above each module, which
is quadratic in a groupId's length, so a valid record well inside the
fuzzer's input size would exceed the memory a fuzz input may take.

Every ActionError must also reach the job log as cli.main writes it.
"""

# basedpyright bundles Atheris's stubs but not the package, which is
# loaded inside main() alone and never installed for the type checkers.
# pyright: reportMissingModuleSource=false

import json
import string
import sys
import tempfile
from collections.abc import Sequence
from functools import partial
from pathlib import Path
from typing import cast

ROOT = Path(__file__).resolve().parent.parent
for entry in (str(ROOT / "src"), str(ROOT)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from snapshot_metadata import ActionError  # noqa: E402
from snapshot_metadata.coordinates import (  # noqa: E402
    Coordinate,
    from_record,
    parse_active_profiles,
)
from snapshot_metadata.repository import (  # noqa: E402
    COORDINATES_RECORD,
    _read_record,  # pyright: ignore[reportPrivateUsage]
)
from tests.fuzz_support import (  # noqa: E402
    ContractBroken,
    attempt,
    decode,
    emit_strictly,
    fuzz_argv,
)

# groupId, artifactId, version, packaging
Fields = tuple[str, str, str, str]

METADATA = "maven-metadata.xml"
RECORD_KEYS = ("groupId", "artifactId", "version", "packaging")
PROJECT_PREFIX = "Active Profiles for Project '"
PROJECT_SUFFIX = "':"
# "Maven coordinate segments. Anything outside these sets would have
# to be escaped to form a repository path"; spelled out here, not
# taken from the module's patterns
ALNUM = frozenset(string.ascii_letters + string.digits)
GROUP_SEGMENT_CHARS = ALNUM | {"_", "-"}
TOKEN_CHARS = ALNUM | {"_", ".", "-"}
VERSION_CHARS = TOKEN_CHARS | {"+"}


def _spelled_from(value: str, allowed: frozenset[str]) -> bool:
    return bool(value) and all(c in allowed for c in value)


def valid_fields(fields: Fields) -> bool:
    """Whether every field is a coordinate segment discovery accepts."""
    group, artifact, version, packaging = fields
    return (
        all(_spelled_from(s, GROUP_SEGMENT_CHARS) for s in group.split("."))
        and _spelled_from(artifact, TOKEN_CHARS)
        and _spelled_from(version, VERSION_CHARS)
        and _spelled_from(packaging, TOKEN_CHARS)
        and not any(f in {".", ".."} for f in fields)
    )


def strip_colour(text: str) -> str:
    """``text`` without ANSI SGR-style escapes: ESC [ digits/; letter."""
    kept: list[str] = []
    index = 0
    while index < len(text):
        if text.startswith("\x1b[", index):
            end = index + 2
            while end < len(text) and text[end] in "0123456789;":
                end += 1
            if end < len(text) and text[end] in string.ascii_letters:
                index = end + 1
                continue
        kept.append(text[index])
        index += 1
    return "".join(kept)


def expected_profiles(text: str) -> list[Fields] | None:
    """The modules a listing names, in order, or None if it must fail."""
    found: set[Fields] = set()
    for line in strip_colour(text).splitlines():
        line = line.strip()
        shortest = len(PROJECT_PREFIX) + len(PROJECT_SUFFIX)
        if not (
            len(line) >= shortest
            and line.startswith(PROJECT_PREFIX)
            and line.endswith(PROJECT_SUFFIX)
        ):
            continue
        project = line[len(PROJECT_PREFIX) : -len(PROJECT_SUFFIX)]
        if "'" in project:
            continue
        parts = project.split(":")
        if len(parts) != 4:
            return None
        # Maven lists a project as groupId:artifactId:packaging:version
        fields = (parts[0], parts[1], parts[3], parts[2])
        if not valid_fields(fields):
            return None
        found.add(fields)
    return sorted(found) or None


def fields_of(coordinate: Coordinate) -> Fields:
    """A coordinate's fields, after checking it is one."""
    if type(coordinate) is not Coordinate:
        raise ContractBroken(f"{coordinate!r} is not a Coordinate")
    return (
        coordinate.group_id,
        coordinate.artifact_id,
        coordinate.version,
        coordinate.packaging,
    )


def check_profiles(text: str, outcome: list[Coordinate] | ActionError) -> None:
    """parse_active_profiles returned exactly the modules listed."""
    expected = expected_profiles(text)
    if isinstance(outcome, ActionError):
        if expected is not None:
            raise ContractBroken(f"refused a valid listing of {expected}: {outcome}")
        return
    if expected is None:
        raise ContractBroken(f"accepted a listing it must refuse: {outcome}")
    actual = [fields_of(c) for c in outcome]
    if actual != expected:
        raise ContractBroken(f"listed {actual}, not {expected}")


def check_paths(fields: Fields, paths: Sequence[str]) -> None:
    """metadata_paths() names exactly the files the docstring lists.

    Each is relative and '/'-separated, ends in maven-metadata.xml, and
    has no empty, '.' or '..' segment, backslash or '${'.
    """
    group, artifact, version, packaging = fields
    group_path = "/".join(group.split("."))
    expected = [f"{group_path}/{artifact}/{METADATA}"]
    if version.endswith("-SNAPSHOT"):
        expected.append(f"{group_path}/{artifact}/{version}/{METADATA}")
    if packaging == "maven-plugin":
        expected.append(f"{group_path}/{METADATA}")
    if list(paths) != expected:
        raise ContractBroken(f"metadata paths {paths}, not {expected}")
    for path in paths:
        segments = path.split("/")
        if (
            "\\" in path
            or "${" in path
            or segments[-1] != METADATA
            or any(s in {"", ".", ".."} for s in segments)
        ):
            raise ContractBroken(f"metadata path {path!r} could leave the repository")


def check_round_trip(fields: Fields, record: object, back: Coordinate) -> None:
    """record() spells the module under Maven's names; it reads back."""
    expected_record = dict(zip(RECORD_KEYS, fields, strict=True))
    if record != expected_record or type(record) is not dict:
        raise ContractBroken(f"record {record!r}, not {expected_record!r}")
    if fields_of(back) != fields:
        raise ContractBroken(f"record read back as {back!r}, not {fields}")


def expected_entry(entry: object) -> Fields | None:
    """The module a record entry spells, or None if it must be refused."""
    if type(entry) is not dict:
        return None
    values = cast("dict[object, object]", entry)
    if set(values) != set(RECORD_KEYS):
        return None
    group, artifact, version, packaging = (values[k] for k in RECORD_KEYS)
    if not (
        type(group) is str
        and type(artifact) is str
        and type(version) is str
        and type(packaging) is str
    ):
        return None
    fields = (group, artifact, version, packaging)
    return fields if valid_fields(fields) else None


def check_entry(entry: object, outcome: Coordinate | ActionError) -> None:
    """from_record read one entry as the module it spells, or refused it."""
    expected = expected_entry(entry)
    if isinstance(outcome, ActionError):
        if expected is not None:
            raise ContractBroken(f"refused a valid entry {entry!r}: {outcome}")
        return
    if expected is None:
        raise ContractBroken(f"accepted an entry it must refuse: {entry!r}")
    if fields_of(outcome) != expected:
        raise ContractBroken(f"read {outcome!r}, not {expected}")


def parse_record(raw: bytes) -> object:
    """The JSON value of a record, or an exception if it has none."""
    try:
        return cast(object, json.loads(raw))
    except (ValueError, RecursionError) as exc:
        return exc


def expected_record(raw: bytes) -> list[Fields] | None:
    """The modules a record spells, in order, or None if it must fail."""
    entries = parse_record(raw)
    if type(entries) is not list:
        return None
    expected: list[Fields] = []
    for entry in cast("list[object]", entries):
        fields = expected_entry(entry)
        if fields is None:
            return None
        expected.append(fields)
    return expected


def check_record(raw: bytes, outcome: list[Coordinate] | ActionError) -> None:
    """The record read back as exactly the modules it spells, or failed."""
    expected = expected_record(raw)
    if isinstance(outcome, ActionError):
        if expected is not None:
            raise ContractBroken(f"refused a valid record: {outcome}")
        return
    if expected is None:
        raise ContractBroken(f"accepted an invalid record: {outcome!r}")
    actual = [fields_of(c) for c in outcome]
    if actual != expected:
        raise ContractBroken(f"read {actual}, not {expected}")


def _report(outcome: object) -> None:
    if isinstance(outcome, ActionError):
        _ = emit_strictly(str(outcome))


def fuzz_listing(text: str) -> None:
    """Check parse_active_profiles, and every module it accepts."""
    outcome = attempt(lambda: parse_active_profiles(text))
    _report(outcome)
    check_profiles(text, outcome)
    if isinstance(outcome, ActionError):
        return
    for coordinate in outcome:
        fields = fields_of(coordinate)
        check_paths(fields, coordinate.metadata_paths())
        record = coordinate.record()
        check_round_trip(fields, record, from_record(dict(record)))
        stored = cast(object, json.loads(json.dumps(record)))
        check_round_trip(fields, record, from_record(stored))


class RecordReader:
    """A fetch baseline in a temporary directory, for prune's reader."""

    def __init__(self) -> None:
        self._directory: tempfile.TemporaryDirectory[str] = tempfile.TemporaryDirectory(
            prefix="fuzz-record-"
        )
        self.baseline: Path = Path(self._directory.name)

    def read(self, raw: bytes) -> list[Coordinate] | ActionError:
        """Read ``raw`` back as prune reads the record fetch wrote."""
        _ = (self.baseline / COORDINATES_RECORD).write_bytes(raw)
        return attempt(lambda: _read_record(self.baseline))


_reader: list[RecordReader] = []


def fuzz_record(raw: bytes) -> None:
    """Check how prune reads a record, and from_record on each entry."""
    if not _reader:
        _reader.append(RecordReader())
    outcome = _reader[0].read(raw)
    _report(outcome)
    check_record(raw, outcome)
    entries = parse_record(raw)
    if type(entries) is not list:
        return
    # A second parse: from_record gets entries of its own
    own = cast("list[object]", parse_record(raw))
    for entry, copy in zip(cast("list[object]", entries), own, strict=True):
        result = attempt(partial(from_record, copy))
        _report(result)
        check_entry(entry, result)


def fuzz_one(data: bytes) -> None:
    """One input: the first byte picks the target, the rest feeds it."""
    if not data:
        return
    if data[0] % 2 == 0:
        fuzz_listing(decode(data[1:]))
    else:
        fuzz_record(data[1:])


def _listing(*project_ids: str) -> bytes:
    lines = [f"Active Profiles for Project '{p}':\n\n" for p in project_ids]
    return ("[INFO] \n" + "".join(lines) + "[INFO] BUILD SUCCESS\n").encode(
        "utf-8", "surrogatepass"
    )


def _record(*entries: object) -> bytes:
    return json.dumps(list(entries)).encode()


def _entry(group: str, artifact: str, version: str, packaging: str) -> object:
    return dict(zip(RECORD_KEYS, (group, artifact, version, packaging), strict=True))


SEEDS: tuple[bytes, ...] = (
    b"\x00"
    + _listing(
        "org.example:parent:pom:1.0.0-SNAPSHOT",
        "org.example:core:jar:1.0.0-SNAPSHOT",
        "org.example:tool:maven-plugin:2.1",
        "org.example:core:jar:1.0.0-SNAPSHOT",
    ),
    b"\x00\x1b[1mActive Profiles for Project 'g:a:jar:1-SNAPSHOT':\x1b[m\r\n",
    b"\x00" + _listing("org.example:a:jar:${revision}"),
    b"\x00" + _listing("org.example:..:jar:1-SNAPSHOT"),
    b"\x00" + _listing("org..example:a:jar:1", "g:a:1-SNAPSHOT"),
    b"\x00" + _listing("org.${\udc80}:a:jar:1"),
    b"\x00[INFO] Active profile report written to: /x\n",
    b"\x01"
    + _record(
        _entry("org.example", "core", "1.0.0-SNAPSHOT", "jar"),
        _entry("org.example", "tool", "2.1", "maven-plugin"),
        _entry("org.example", "core", "1.0.0-SNAPSHOT", "jar"),
    ),
    b"\x01[]",
    b'\x01[{"groupId": "org.${\\udc80}", "artifactId": "a",'
    + b' "version": "1", "packaging": "jar"}]',
    b"\x01" + _record(_entry("org", "..", "1", "jar"), 1, None, True, "x", []),
    b'\x01[{"groupId": "g", "artifactId": "a", "version": "1"}]',
    b'\x01[{"groupId": "g", "artifactId": "a", "version": 1, "packaging": "j"}]',
    b'\x01{"groupId": "g"}',
    b"\x01[\xff",
    # Deeper than json's C decoder recurses on Python 3.12 and 3.13
    b"\x01" + b"[" * 20000 + b"]" * 20000,
    # A valid groupId of 65536 segments: listing every directory above
    # it, as prune's coordinate check does, would take over 4 GiB
    b"\x01" + _record(_entry(".".join(["g"] * 65536), "a", "1-SNAPSHOT", "jar")),
)


def main() -> None:
    """Fuzz from the seeds, or replay the input files named."""
    import atheris
    from atheris.instrument_bytecode import instrument_all

    instrument_all()
    _ = atheris.Setup(fuzz_argv(sys.argv, SEEDS), fuzz_one)
    atheris.Fuzz()


if __name__ == "__main__":
    main()

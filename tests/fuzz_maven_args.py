# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation
"""Fuzz harness: the maven_args allow-list.

Run from the repository root with ``python tests/fuzz_maven_args.py``
(Atheris installed); ``-runs=0`` or input files replay without fuzzing.

The input is the text of ``maven_args``, or of a workflow-level
``MAVEN_ARGS``. ``split_maven_args`` "Split[s] caller arguments on
whitespace, accepting safe options alone": "a token passes only in a
form listed here; anything else, including every cluster, is
refused", and "-q and --quiet pass the check but are dropped".

So it returns exactly the tokens a walk over the documented tables
keeps, or raises ActionError when that walk refuses one. No option it
returns is one REFUSAL_REASONS names, neither -q nor --quiet survives
as an option, and splitting the joined result gives it back unchanged.
Every ActionError must also reach the job log as cli.main writes it.
"""

# basedpyright bundles Atheris's stubs but not the package, which is
# loaded inside main() alone and never installed for the type checkers.
# pyright: reportMissingModuleSource=false

import sys
from collections.abc import Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for entry in (str(ROOT / "src"), str(ROOT)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from snapshot_metadata import ActionError  # noqa: E402
from snapshot_metadata.maven_args import (  # noqa: E402
    OPTIONAL_VALUE_LONG,
    QUIET_FLAGS,
    REFUSAL_REASONS,
    SAFE_FLAGS,
    SAFE_VALUE_OPTIONS,
    split_maven_args,
)
from tests.fuzz_support import (  # noqa: E402
    ContractBroken,
    attempt,
    decode,
    emit_strictly,
    fuzz_argv,
)

FLAG_NAMES = frozenset(SAFE_FLAGS) | frozenset(SAFE_FLAGS.values())
VALUE_SHORTS = frozenset(s for s in SAFE_VALUE_OPTIONS if s is not None)
VALUE_LONGS = frozenset(SAFE_VALUE_OPTIONS.values())
# Every long option Maven 3 and 4 define, written out here rather than
# taken from long_option_names(), which the code under test relies on:
# a name missing from both would let '-batch-mode' pass unnoticed as
# '-b' with 'atch-mode' attached. From Maven's CommonsCliOptions and
# CommonsCliMavenOptions.
MAVEN_LONG_OPTIONS = frozenset(
    {
        "--activate-profiles", "--also-make", "--also-make-dependents",
        "--at-file", "--batch-mode", "--builder",
        "--cache-artifact-not-found", "--color", "--debug", "--define",
        "--enc", "--errors", "--fail-at-end", "--fail-fast",
        "--fail-never", "--fail-on-severity", "--file",
        "--force-interactive", "--global-settings", "--global-toolchains",
        "--help", "--ignore-transitive-repositories", "--install-settings",
        "--install-toolchains", "--lax-checksums", "--log-file",
        "--no-snapshot-updates", "--no-transfer-progress",
        "--non-interactive", "--non-recursive", "--offline",
        "--project-settings", "--projects", "--quiet", "--raw-streams",
        "--resume", "--resume-from", "--settings", "--shell",
        "--show-version", "--strict-artifact-descriptor-policy",
        "--strict-checksums", "--threads", "--toolchains", "--up",
        "--update-snapshots", "--verbose", "--version", "--yjp",
    }
)  # fmt: skip
# '-batch-mode': a long name after one hyphen, never an attached value
SINGLE_HYPHEN_LONGS = frozenset(name[1:] for name in MAVEN_LONG_OPTIONS)


def option_kind(token: str) -> str | None:
    """How the documented tables read one option token, or None.

    'flag' takes no value, 'attached' carries its own, 'needs-value'
    takes the next token, and 'optional' takes the next token unless
    it begins with '-'. None means the allow-list refuses the token.
    """
    if token in FLAG_NAMES:
        return "flag"
    if token in OPTIONAL_VALUE_LONG:
        return "optional"
    if token in VALUE_SHORTS or token in VALUE_LONGS:
        return "needs-value"
    if any(token.startswith(f"{name}=") for name in VALUE_LONGS):
        return "attached"
    if any(token.startswith(f"{name}=") for name in OPTIONAL_VALUE_LONG):
        return "flag"
    if token.split("=", 1)[0] in SINGLE_HYPHEN_LONGS:
        return None
    if any(token.startswith(s) and len(token) > len(s) for s in VALUE_SHORTS):
        return "attached"
    return None


def walk(tokens: Sequence[str]) -> list[tuple[str, bool]] | None:
    """Each token and whether it is an option, or None when refused."""
    walked: list[tuple[str, bool]] = []
    pending = optional = False
    for token in tokens:
        if pending or (optional and not token.startswith("-")):
            pending = optional = False
            walked.append((token, False))
            continue
        optional = False
        kind = option_kind(token)
        if kind is None:
            return None
        pending = kind == "needs-value"
        optional = kind == "optional"
        walked.append((token, True))
    return None if pending else walked


def expected_split(maven_args: str) -> list[str] | None:
    """The tokens split_maven_args keeps, or None when it must refuse."""
    walked = walk(maven_args.split())
    if walked is None:
        return None
    return [t for t, is_option in walked if not (is_option and t in QUIET_FLAGS)]


def check_split(maven_args: str, outcome: list[str] | ActionError) -> None:
    """split_maven_args kept exactly the allowed tokens, or refused."""
    expected = expected_split(maven_args)
    if isinstance(outcome, ActionError):
        if expected is not None:
            raise ContractBroken(f"refused {maven_args!r}: {outcome}")
        return
    if expected is None:
        raise ContractBroken(f"accepted {maven_args!r} as {outcome}")
    if outcome != expected:
        raise ContractBroken(f"split {maven_args!r} as {outcome}, not {expected}")
    walked = walk(outcome)
    if walked is None:
        raise ContractBroken(f"returned {outcome}, which the allow-list refuses")
    for token, is_option in walked:
        if is_option and (token in REFUSAL_REASONS or token in QUIET_FLAGS):
            raise ContractBroken(f"returned the option {token!r}")


def check_idempotent(result: list[str], again: list[str] | ActionError) -> None:
    """Splitting the joined result gives the same tokens back."""
    if again != result:
        raise ContractBroken(f"re-split {result} as {again}")


def fuzz_one(data: bytes) -> None:
    """One input: the whole of it is maven_args."""
    maven_args = decode(data)
    outcome = attempt(lambda: split_maven_args(maven_args))
    if isinstance(outcome, ActionError):
        _ = emit_strictly(str(outcome))
    check_split(maven_args, outcome)
    if not isinstance(outcome, ActionError):
        joined = " ".join(outcome)
        check_idempotent(outcome, attempt(lambda: split_maven_args(joined)))


SEEDS: tuple[bytes, ...] = (
    b"-B -U -e -X -o -V -C -c -fae -ff -fn -nsu -ntp -itr",
    b"--batch-mode --update-snapshots --strict-checksums --fail-at-end",
    b"-q --quiet -s -q -Dx=-q --define -q -B",
    b"-Drevision=1.0.0-SNAPSHOT -P ci,release -T 4 -T1C --threads=2",
    b"-s settings.xml -gs g.xml -t t.xml -gt gt.xml -is i -it j -ps p",
    b"-sadp lenient -canf true -b smart --fail-on-severity WARN",
    b"--settings=s.xml --activate-profiles=a --color --color never",
    b"--color -q -B --color=always -itrX -sadpX -gsfile",
    b"-qN -pl core -N -rf :x -am -amd -af args -f pom.xml",
    b"--non-r -non-recursive -batch-mode -shell --file=pom.xml",
    b"clean deploy",
    b"-D",
    b"- -B",
    b"-D\xed\xb2\x80 -B\xff \xe2\x80\x83-U\xc2\xa0-e",
    b"\t-B\n-U\x0b-e\x1c-X\x85-o\xe2\x80\xa8-V ",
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

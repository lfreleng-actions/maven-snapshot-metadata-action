# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation
"""Replay every fuzz seed without Atheris, and prove each oracle can fail."""

import importlib
import json
import re
import shutil
import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ET
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import cast
from unittest import mock
from urllib import parse

from snapshot_metadata import ActionError, maven_args, nexus
from snapshot_metadata.coordinates import Coordinate
from tests import fuzz_coordinates, fuzz_maven_args, fuzz_nexus
from tests.fuzz_support import (
    ContractBroken,
    attempt,
    decode,
    emit_strictly,
    fuzz_argv,
)

ROOT = Path(__file__).resolve().parent.parent
Harness = tuple[str, Sequence[bytes], Callable[[bytes], None]]
HARNESSES: tuple[Harness, ...] = (
    ("coordinates", fuzz_coordinates.SEEDS, fuzz_coordinates.fuzz_one),
    ("maven_args", fuzz_maven_args.SEEDS, fuzz_maven_args.fuzz_one),
    ("nexus", fuzz_nexus.SEEDS, fuzz_nexus.fuzz_one),
)
HARNESS_FILES = (
    fuzz_coordinates.__file__,
    fuzz_maven_args.__file__,
    fuzz_nexus.__file__,
)
REFUSED = ActionError("refused")
# urlsplit caches its results; typeshed omits the function that clears them
CLEAR_URL_CACHE = cast(Callable[[], None], vars(parse)["clear_cache"])
CORE = ("org.example", "core", "1.0.0-SNAPSHOT", "jar")
TOOL = ("org.example", "tool", "2.1", "maven-plugin")
LISTING = (
    "Active Profiles for Project 'org.example:tool:maven-plugin:2.1':\n"
    + "Active Profiles for Project 'org.example:core:jar:1.0.0-SNAPSHOT':\n"
    + "Active Profiles for Project 'org.example:core:jar:1.0.0-SNAPSHOT':\n"
)


def coordinates(*fields: tuple[str, str, str, str]) -> list[Coordinate]:
    """Coordinates in the order given, as a wrong parser might return."""
    return [Coordinate(g, a, v, p) for g, a, v, p in fields]


class TestSeedsReplay(unittest.TestCase):
    def test_every_seed_holds(self) -> None:
        for name, seeds, fuzz_one in HARNESSES:
            for index, seed in enumerate(seeds):
                with self.subTest(harness=name, seed=index):
                    fuzz_one(seed)

    def test_the_largest_seeds_reach_the_documented_limits(self) -> None:
        # libFuzzer sizes its inputs from the largest seed
        self.assertGreater(max(map(len, fuzz_coordinates.SEEDS)), 40000)
        self.assertGreater(max(map(len, fuzz_nexus.SEEDS)), 255)

    def test_only_tracked_harnesses_name_the_fuzzing_engine(self) -> None:
        git = shutil.which("git")
        if git is None or not (ROOT / ".git").exists():
            self.skipTest("not a git checkout")
        listed = subprocess.run(
            [git, "ls-files", "-z", "--", "*.py"],
            cwd=ROOT,
            capture_output=True,
            check=True,
        ).stdout
        marker = "import " + "atheris"
        naming = sorted(
            name
            for name in listed.decode().split("\0")
            if name and marker in (ROOT / name).read_text(encoding="utf-8")
        )
        harnesses = sorted(Path(h).relative_to(ROOT).as_posix() for h in HARNESS_FILES)
        tracked = [h for h in harnesses if h in listed.decode().split("\0")]
        self.assertEqual(naming, tracked)


class TestSupport(unittest.TestCase):
    def test_decode_keeps_lone_surrogates(self) -> None:
        self.assertEqual(decode(b"a\xed\xa0\x80"), "a\ud800")
        self.assertEqual(decode(b"a\xff"), "a\udcff")

    def test_emit_strictly_refuses_an_unencodable_annotation(self) -> None:
        self.assertEqual(emit_strictly("a\nb"), b"::error::a%0Ab\n")
        with self.assertRaises(ContractBroken):
            _ = emit_strictly("groupId '\udc80'")

    def test_seeds_are_appended_unless_a_file_is_named(self) -> None:
        with tempfile.TemporaryDirectory() as scratch:
            named = Path(scratch, "input")
            _ = named.write_bytes(b"x")
            argv = ["harness", "-runs=0", str(named)]
            self.assertEqual(fuzz_argv(argv, [b"seed"]), argv)
            seeded = fuzz_argv(["harness", "-runs=0", scratch], [b"a", b"b"])
            self.assertEqual(seeded[:3], ["harness", "-runs=0", scratch])
            seeds = sorted(Path(seeded[3]).iterdir())
            self.assertEqual([p.read_bytes() for p in seeds], [b"a", b"b"])


class TestCoordinateOracles(unittest.TestCase):
    def test_check_profiles_rejects_a_wrong_listing(self) -> None:
        fuzz_coordinates.check_profiles(LISTING, coordinates(CORE, TOOL))
        for wrong in (
            coordinates(CORE),
            coordinates(TOOL, CORE),
            coordinates(CORE, CORE, TOOL),
            REFUSED,
        ):
            with self.subTest(wrong=wrong), self.assertRaises(ContractBroken):
                fuzz_coordinates.check_profiles(LISTING, wrong)
        with self.assertRaises(ContractBroken):
            fuzz_coordinates.check_profiles("", coordinates(CORE))
        invalid = LISTING + "Active Profiles for Project 'g:..:jar:1':\n"
        with self.assertRaises(ContractBroken):
            fuzz_coordinates.check_profiles(invalid, coordinates(CORE, TOOL))

    def test_check_paths_rejects_wrong_or_escaping_paths(self) -> None:
        good = [
            "org/example/core/maven-metadata.xml",
            "org/example/core/1.0.0-SNAPSHOT/maven-metadata.xml",
        ]
        fuzz_coordinates.check_paths(CORE, good)
        for wrong in (good[:1], good[::-1], [*good, good[0]]):
            with self.subTest(wrong=wrong), self.assertRaises(ContractBroken):
                fuzz_coordinates.check_paths(CORE, wrong)
        with self.assertRaises(ContractBroken):
            fuzz_coordinates.check_paths(
                ("org", "..", "1", "jar"), ["org/../maven-metadata.xml"]
            )

    def test_check_round_trip_rejects_a_changed_module(self) -> None:
        record = dict(zip(fuzz_coordinates.RECORD_KEYS, CORE, strict=True))
        back = Coordinate(*CORE)
        fuzz_coordinates.check_round_trip(CORE, record, back)
        with self.assertRaises(ContractBroken):
            fuzz_coordinates.check_round_trip(CORE, {**record, "version": "1"}, back)
        with self.assertRaises(ContractBroken):
            fuzz_coordinates.check_round_trip(CORE, record, Coordinate(*TOOL))

    def test_check_entry_rejects_a_wrong_reading(self) -> None:
        entry = dict(zip(fuzz_coordinates.RECORD_KEYS, CORE, strict=True))
        fuzz_coordinates.check_entry(entry, Coordinate(*CORE))
        fuzz_coordinates.check_entry([entry], REFUSED)
        for given, wrong in (
            (entry, REFUSED),
            (entry, Coordinate(*TOOL)),
            ({**entry, "artifactId": ".."}, Coordinate(*CORE)),
            ({**entry, "extra": "x"}, Coordinate(*CORE)),
        ):
            with self.subTest(given=given), self.assertRaises(ContractBroken):
                fuzz_coordinates.check_entry(given, wrong)
        with self.assertRaises(ContractBroken):
            # the type checkers would refuse the tuple, as a caller would
            not_a_coordinate = cast(Coordinate, cast(object, CORE))
            _ = fuzz_coordinates.fields_of(not_a_coordinate)

    def test_check_record_rejects_a_wrong_reading(self) -> None:
        entries = [
            dict(zip(fuzz_coordinates.RECORD_KEYS, f, strict=True))
            for f in (CORE, TOOL, CORE)
        ]
        valid = json.dumps(entries).encode()
        fuzz_coordinates.check_record(valid, coordinates(CORE, TOOL, CORE))
        fuzz_coordinates.check_record(b"[]", [])
        fuzz_coordinates.check_record(b"[1]", REFUSED)
        for wrong in (
            REFUSED,
            coordinates(CORE, TOOL),
            coordinates(TOOL, CORE, CORE),
            coordinates(CORE, TOOL, CORE, CORE),
        ):
            with self.subTest(wrong=wrong), self.assertRaises(ContractBroken):
                fuzz_coordinates.check_record(valid, wrong)
        for invalid in (b"[1]", b"{}", b"[", b"[" * 20000 + b"]" * 20000):
            with self.subTest(invalid=invalid[:8]), self.assertRaises(ContractBroken):
                fuzz_coordinates.check_record(invalid, [])


class TestMavenArgsOracles(unittest.TestCase):
    def test_check_split_rejects_a_wrong_split(self) -> None:
        text = "-q -B -s -q --color -X"
        fuzz_maven_args.check_split(text, ["-B", "-s", "-q", "--color", "-X"])
        for wrong in (
            ["-q", "-B", "-s", "-q", "--color", "-X"],
            ["-B", "-s", "--color", "-X"],
            ["-B", "-s", "-q", "-X", "--color"],
            REFUSED,
        ):
            with self.subTest(wrong=wrong), self.assertRaises(ContractBroken):
                fuzz_maven_args.check_split(text, wrong)
        refusals: tuple[str, ...] = (
            "-qB",
            "-pl core",
            "-non-recursive",
            "deploy",
            "-D",
        )
        for refused in refusals:
            with self.subTest(refused=refused), self.assertRaises(ContractBroken):
                fuzz_maven_args.check_split(refused, [str(t) for t in refused.split()])
            fuzz_maven_args.check_split(refused, REFUSED)

    def test_check_split_catches_a_long_name_the_code_omits(self) -> None:
        # Reload the harness while the code omits the name, so a harness
        # that took its names from the code would omit it as well
        names = maven_args.long_option_names() - {"--batch-mode"}
        self.addCleanup(importlib.reload, fuzz_maven_args)
        with mock.patch.object(maven_args, "long_option_names", return_value=names):
            _ = importlib.reload(fuzz_maven_args)
            outcome = attempt(lambda: maven_args.split_maven_args("-batch-mode"))
        self.assertEqual(outcome, ["-batch-mode"])
        with self.assertRaises(ContractBroken):
            fuzz_maven_args.check_split("-batch-mode", outcome)

    def test_check_idempotent_rejects_a_changed_resplit(self) -> None:
        fuzz_maven_args.check_idempotent(["-B"], ["-B"])
        for wrong in ([], ["-B", "-B"], REFUSED):
            with self.subTest(wrong=wrong), self.assertRaises(ContractBroken):
                fuzz_maven_args.check_idempotent(["-B"], wrong)


class TestNexusOracles(unittest.TestCase):
    def test_check_base_url_rejects_an_unsafe_url(self) -> None:
        server = "https://n.example.org/ctx"
        good = "https://n.example.org/ctx/repository/r/"
        fuzz_nexus.check_base_url(server, "r", "3", good)
        fuzz_nexus.check_base_url(server, "..", "3", REFUSED)
        # Each from the server it names, so the check that fails is the
        # one on what makes the URL unsafe, not the one on its server
        for wrong in (
            "http://n.example.org/ctx/repository/r/",
            "https://u:p@n.example.org/ctx/repository/r/",
            "https://n.example.org/ctx?x/repository/r/",
            "https://n.example.org/c#x/repository/r/",
            "https://n.example.org?x/ctx/repository/r/",
            "https://n.example.org#x/ctx/repository/r/",
            "https://n.example.org/c tx/repository/r/",
            "https://n.example.org/na\u00efve/repository/r/",
            "https://n.example.org:\u0663/ctx/repository/r/",
            "https://n.example.org:65536/ctx/repository/r/",
            "https://n.example.org:99999/ctx/repository/r/",
            "https://n.example.org:1000000/ctx/repository/r/",
            "https://n.example.org:" + "9" * 5000 + "/ctx/repository/r/",
            "https://n.\udc80.org/ctx/repository/r/",
            "https://" + "a" * 64 + ".example.org/ctx/repository/r/",
            "https://nexus..example.org/ctx/repository/r/",
            "https://[::1/ctx/repository/r/",
            "https://[not-an-ip]/ctx/repository/r/",
            "https://[127.0.0.1]/ctx/repository/r/",
            "https://[v1.]/ctx/repository/r/",
            "https://[::1%eth 0]/ctx/repository/r/",
            "https://[v1." + "a" * 64 + "]/ctx/repository/r/",
            "https://[v1.a..b]/ctx/repository/r/",
            "https://[fe80::1%25" + "e" * 64 + "]/ctx/repository/r/",
            "https://n ex.example.org/ctx/repository/r/",
            "https://n\x01ex.example.org/ctx/repository/r/",
            "https://n\x7fex.example.org/ctx/repository/r/",
            "https://n\uff0fex.example.org/ctx/repository/r/",
            "https://n\uff1fex.example.org/ctx/repository/r/",
            "https://n\uff03ex.example.org/ctx/repository/r/",
            "https://n\uff20ex.example.org/ctx/repository/r/",
            "https://n.example.org\uff1a443/ctx/repository/r/",
            "https://\u2100.example.org/ctx/repository/r/",
            "https://[v1.a\uff0fb]/ctx/repository/r/",
            "n.example.org/ctx/repository/r/",
        ):
            named = wrong.removesuffix("/repository/r/")
            with self.subTest(wrong=wrong), self.assertRaises(ContractBroken):
                fuzz_nexus.check_base_url(named, "r", "3", wrong)
        for repository, version in (("..", "3"), ("r/x", "3"), ("r", "4")):
            with self.assertRaises(ContractBroken):
                fuzz_nexus.check_base_url(server, repository, version, good)
        for named, version, url in (
            ("http://[::1]:8081", "2", "http://[::1]:8081/content/repositories/r/"),
            (" HTTPS://n.example.org/ctx//\n", "3", good),
            ("\x01https://n.example.org/c\ttx?#", "3", good),
            (
                "https://n.example.org/c tx",
                "3",
                "https://n.example.org/c%20tx/repository/r/",
            ),
            (
                "https://n.example.org/na\u00efve",
                "3",
                "https://n.example.org/na%C3%AFve/repository/r/",
            ),
            (
                "https://n.example.org://ctx",
                "3",
                "https://n.example.org://ctx/repository/r/",
            ),
            ("https://N.Example.org", "3", "https://N.Example.org/repository/r/"),
        ):
            with self.subTest(server=named):
                self.assertEqual(nexus.repository_base_url(named, "r", version), url)
                fuzz_nexus.check_base_url(named, "r", version, url)
        for host in ("[fe80::1%25eth0]:8443", "[::ffff:1.2.3.4]", "[v1.x]", "[V1.x]"):
            with self.subTest(host=host):
                fuzz_nexus.check_base_url(
                    f"https://{host}/ctx", "r", "3", f"https://{host}/ctx/repository/r/"
                )
        for port in ("0", "65535", "000443", "0" * 5000 + "65535"):
            with self.subTest(port=port[-8:]):
                fuzz_nexus.check_base_url(
                    f"https://n.example.org:{port}/ctx",
                    "r",
                    "3",
                    f"https://n.example.org:{port}/ctx/repository/r/",
                )

    def test_check_base_url_rejects_a_refused_valid_server(self) -> None:
        for server, version in (
            ("https://nexus.example.org", "3"),
            ("https://nexus.example.org/", "2"),
            ("https://N-1.example.org:65535/a/b.c~d_e", "3"),
            ("https://n.example.org:0", "3"),
            ("http://localhost:8081/nexus", "3"),
            ("http://127.0.0.1", "2"),
            ("http://[::1]:8081", "2"),
        ):
            with self.subTest(server=server):
                self.assertTrue(fuzz_nexus.plainly_valid(server, "snapshots", version))
                _ = nexus.repository_base_url(server, "snapshots", version)
                with self.assertRaises(ContractBroken):
                    fuzz_nexus.check_base_url(server, "snapshots", version, REFUSED)
        # Each may be refused: unsafe, malformed, or past the plain grammar
        for server, repository, version in (
            ("https://n.example.org", "..", "3"),
            ("https://n.example.org", "r", "4"),
            ("https://n.example.org:65536", "r", "3"),
            ("https://" + "a" * 64 + ".example.org", "r", "3"),
            ("https://n..example.org", "r", "3"),
            ("http://n.example.org", "r", "3"),
            ("http://LOCALHOST", "r", "3"),
            ("https://n.example.org/a b", "r", "3"),
            ("https://u@n.example.org", "r", "3"),
            (" https://n.example.org", "r", "3"),
        ):
            with self.subTest(server=server, repository=repository):
                self.assertFalse(fuzz_nexus.plainly_valid(server, repository, version))
                fuzz_nexus.check_base_url(server, repository, version, REFUSED)

    def test_seeds_catch_a_refusal_of_every_server(self) -> None:
        def refusing(*_: str) -> str:
            raise REFUSED

        plain: list[bytes] = []
        for seed in fuzz_nexus.SEEDS:
            fields = decode(seed[1:]).split("\x00", 2)
            if seed[:1] == b"\x00" and len(fields) == 3:
                if fuzz_nexus.plainly_valid(fields[0], fields[1], fields[2]):
                    plain.append(seed)
        self.assertGreaterEqual(len(plain), 3)
        with mock.patch.object(fuzz_nexus, "repository_base_url", refusing):
            for seed in plain:
                with self.subTest(seed=seed), self.assertRaises(ContractBroken):
                    fuzz_nexus.fuzz_one(seed)

    def test_seeds_catch_an_authority_that_normalises_to_a_delimiter(self) -> None:
        # Production with urlsplit's NFKC check on the netloc disabled.
        # A seed that is not UTF-8 tests the error text, not the check:
        # its host or port is refused with the check disabled too.
        def utf8(seed: bytes) -> bool:
            try:
                _ = seed.decode("utf-8")
            except UnicodeDecodeError:
                return False
            return True

        normalising = [
            s
            for s in fuzz_nexus.SEEDS
            if s[:1] == b"\x00"
            and (b"\xef\xbc" in s or b"\xe2\x84\x80" in s)
            and utf8(s)
        ]
        self.assertEqual(len(normalising), 3)

        def unchecked(_: str) -> None:
            return None

        # No cached result may cross into or out of the mutant
        CLEAR_URL_CACHE()
        self.addCleanup(CLEAR_URL_CACHE)
        for seed in normalising:
            fuzz_nexus.fuzz_one(seed)
        with mock.patch.object(parse, "_checknetloc", unchecked):
            for seed in normalising:
                with self.subTest(seed=seed), self.assertRaises(ContractBroken):
                    fuzz_nexus.fuzz_one(seed)

    def test_check_base_url_rejects_another_server(self) -> None:
        # Each passed the oracle when it checked the URL's suffix alone
        server = "https://n.example.org:8443/ctx"
        for wrong in (
            "https://m.example.org:8443/ctx/repository/r/",
            "https://n.example.org:8443/repository/r/",
            "https://n.example.org/ctx/repository/r/",
            "https://n.example.org:8443/ctx/x/repository/r/",
            "https://n.example.org:8443/CTX/repository/r/",
            "http://localhost:8443/ctx/repository/r/",
            "https://n.example.org:8443/ctx/content/repositories/r/",
        ):
            with self.subTest(wrong=wrong), self.assertRaises(ContractBroken):
                fuzz_nexus.check_base_url(server, "r", "3", wrong)

    def test_fuzz_base_url_catches_a_dropped_context_path(self) -> None:
        def dropping(server: str, repository: str, nexus_version: str) -> str:
            url = nexus.repository_base_url(server, repository, nexus_version)
            return url.replace("/ctx/", "/", 1)

        data = b"https://n.example.org/ctx\x00r\x003"
        fuzz_nexus.fuzz_base_url(data)
        with (
            mock.patch.object(fuzz_nexus, "repository_base_url", dropping),
            self.assertRaises(ContractBroken),
        ):
            fuzz_nexus.fuzz_base_url(data)

    def test_check_verdict_rejects_a_wrong_or_lookalike_result(self) -> None:
        fuzz_nexus.check_verdict("body", True, True)
        for wrong in (False, 1, None):
            with self.subTest(wrong=wrong), self.assertRaises(ContractBroken):
                fuzz_nexus.check_verdict("body", wrong, True)

    def test_expected_checksum_reads_the_first_ascii_word(self) -> None:
        digest = b"900150983cd24fb0d6963f7d28e17f72"  # md5 of "abc"
        for sidecar, verdict in (
            (digest, True),
            (digest.upper() + b"  abc.txt\n", True),
            (b"\x1c" + digest + b"\x1f", True),
            (b"x " + digest, False),
            (digest[:-1], False),
            (b"\xff" + digest, False),
            (b"", False),
        ):
            with self.subTest(sidecar=sidecar):
                self.assertIs(
                    fuzz_nexus.expected_checksum(sidecar, b"abc", ".md5"), verdict
                )

    def test_planted_bodies_carry_the_verdicts_they_must_get(self) -> None:
        verdicts = [v for _, v in fuzz_nexus.planted_metadata("x")]
        self.assertEqual(
            verdicts, [True, True, True, False, False, False, False, False]
        )
        sidecars = fuzz_nexus.planted_checksums(b"abc", ".md5", 3)
        self.assertEqual(
            sidecars[0],
            (b"900150983CD24FB0D6963F7D28E17F72  maven-metadata.xml\n", True),
        )
        self.assertEqual([v for _, v in sidecars], [True, False, False, False])

    def test_fuzz_metadata_catches_an_accepted_unparsable_body(self) -> None:
        # Production's check with its XML-error handler returning True
        def accepting(body: bytes) -> bool:
            try:
                root = ET.fromstring(body)
            except (ET.ParseError, LookupError, ValueError):
                return True
            return root.tag.rsplit("}", 1)[-1] == "metadata"

        with mock.patch.object(fuzz_nexus, "looks_like_metadata", accepting):
            for body in (b"<", b"", fuzz_nexus.METADATA_BODY):
                with self.subTest(body=body), self.assertRaises(ContractBroken):
                    fuzz_nexus.fuzz_metadata(body)

    def test_seeds_catch_an_accepted_unsendable_host(self) -> None:
        # Production's base URL check without its unsendable-host guard
        seeds = [s for s in fuzz_nexus.SEEDS if s.startswith(b"\x00https://n")]
        unsendable = [s for s in seeds if b" " in s or b"\x01" in s]
        self.assertEqual(len(unsendable), 2)
        with mock.patch.object(nexus, "UNSENDABLE_HOST_RE", re.compile("(?!)")):
            for seed in unsendable:
                with self.subTest(seed=seed), self.assertRaises(ContractBroken):
                    fuzz_nexus.fuzz_one(seed)

    def test_seeds_catch_an_accepted_overlong_bracketed_label(self) -> None:
        # Production's base URL check without its IDNA guard
        def unguarded(server: str, repository: str, nexus_version: str) -> str:
            try:
                return nexus.repository_base_url(server, repository, nexus_version)
            except ActionError as exc:
                if "invalid hostname" not in str(exc):
                    raise
            return f"{server}/{nexus.LAYOUTS[nexus_version]}/{repository}/"

        overlong = [
            s
            for s in fuzz_nexus.SEEDS
            if s.startswith(b"\x00https://[") and len(s) > 64
        ]
        self.assertEqual(len(overlong), 2)
        with mock.patch.object(fuzz_nexus, "repository_base_url", unguarded):
            for seed in overlong:
                with self.subTest(seed=seed), self.assertRaises(ContractBroken):
                    fuzz_nexus.fuzz_one(seed)


if __name__ == "__main__":
    _ = unittest.main()

# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation
"""Fuzz harness: the nexus_server input and what the server returns.

Run from the repository root with ``python tests/fuzz_nexus.py``
(Atheris installed); ``-runs=0`` or input files replay without fuzzing.

The first input byte picks the target; the rest is its input.

0: ``repository_base_url`` gets server, repository and version, split
on NUL, which no environment variable can hold. It returns or raises
ActionError. Its refusals say an accepted URL is http(s), "must use
https unless it is loopback", "must not embed credentials" and "must
not carry a query or fragment"; "http.client sends the path as ASCII",
so the path is encoded; and the URL is the server's scheme, authority
and context path, unchanged but for the scheme's case and the path's
encoding, followed by the version's layout and the repository; the
oracle derives that URL itself, without urllib. The URL is logged, so
it must also encode as UTF-8.
Internationalised hostnames are accepted on purpose: http.client
IDNA-encodes the host, so an accepted host must IDNA-encode, and must
hold no space or control character, which http.client refuses. A
bracketed host must be an IPv6 address, scoped or not, or an IPvFuture
literal, as urlsplit requires when http_get parses the URL, and must
IDNA-encode as well. No authority may gain a URL delimiter under NFKC,
the normalisation IDNA applies, as "n\uff0fexample.org" gains "/".
A refusal must come from the input: a plain https URL, or http to
localhost, 127.0.0.1 or [::1], with ASCII labels, a port in range and
an unreserved context path, on Nexus 2 or 3 with a valid repository
name, is accepted.

1: ``looks_like_metadata`` never raises, and "Only a <metadata> root
qualifies": a body built with one is accepted, namespaced or not, and
one built with another root, malformed, or declaring an encoding
expat cannot use, is refused.

2: ``checksum_matches`` gets the extension, a sidecar and a body. It
never raises, and is true exactly when the sidecar is ASCII and its
first word is the body's hex digest in either case: "Some tools append
a filename after the digest, so only the first word counts."
"""

# basedpyright bundles Atheris's stubs but not the package, which is
# loaded inside main() alone and never installed for the type checkers.
# pyright: reportMissingModuleSource=false

import hashlib
import ipaddress
import re
import string
import sys
import unicodedata
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for entry in (str(ROOT / "src"), str(ROOT)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from snapshot_metadata import ActionError  # noqa: E402
from snapshot_metadata.nexus import (  # noqa: E402
    LAYOUTS,
    LOOPBACK_HOSTS,
    repository_base_url,
)
from snapshot_metadata.repository import (  # noqa: E402
    SEEDED_CHECKSUMS,
    checksum_matches,
    looks_like_metadata,
)
from tests.fuzz_support import (  # noqa: E402
    ContractBroken,
    attempt,
    decode,
    emit_strictly,
    fuzz_argv,
)

REPOSITORY_CHARS = frozenset(string.ascii_letters + string.digits + "_.-")
# What urllib.parse.quote leaves unescaped with safe="/%", and escapes
PATH_CHARS = frozenset(string.ascii_letters + string.digits + "_.-~/%")
# What http.client refuses in a host: C0 controls, space and DEL
UNSENDABLE_HOST_CHARS = frozenset(map(chr, [*range(0x21), 0x7F]))
# What URL parsing drops from the start of a URL: C0 controls and space
LEADING_DROPPED = "".join(map(chr, range(0x21)))
# RFC 3986 IPvFuture, its "v" in either case, with any characters
# after the dot, as urlsplit allows; an unsendable one is refused
# separately
IPV_FUTURE = re.compile(r"[vV][0-9A-Fa-f]+\..+", re.ASCII | re.DOTALL)
# The characters str.split() breaks ASCII text on
ASCII_WHITESPACE = frozenset(b" \t\n\r\x0b\x0c\x1c\x1d\x1e\x1f")
URL_DELIMITERS = "/?#@:"
# A server no reading of the contract may refuse: https to any host of
# ASCII labels, or http to a loopback host, then an optional port and
# a context path of unreserved characters; the port is range-checked
# apart
PLAINLY_VALID_SERVER = re.compile(
    r"(?:https://[A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63})*"
    + r"|http://(?:localhost|127\.0\.0\.1|\[::1\]))"
    + r"(?::([0-9]{1,5}))?(?:/[A-Za-z0-9._~-]+)*/?",
    re.ASCII,
)
EXTENSIONS = sorted(SEEDED_CHECKSUMS)
HASHES = {".md5": hashlib.md5, ".sha1": hashlib.sha1}


def _valid_repository(repository: str) -> bool:
    return (
        bool(repository)
        and all(c in REPOSITORY_CHARS for c in repository)
        and repository not in {".", ".."}
    )


def plainly_valid(server: str, repository: str, nexus_version: str) -> bool:
    """Whether the inputs are ones repository_base_url must accept."""
    match = PLAINLY_VALID_SERVER.fullmatch(server)
    return (
        match is not None
        and int(match.group(1) or "0") <= 65535
        and _valid_repository(repository)
        and nexus_version in ("2", "3")
    )


def _bracketed_host(host: str) -> bool:
    """Whether ``host`` may sit in brackets: IPv6, scoped or not, or IPvFuture."""
    if IPV_FUTURE.fullmatch(host):
        return True
    try:
        _ = ipaddress.IPv6Address(host)
    except ValueError:
        return False
    return True


def _encode_path(path: str) -> str:
    """``path`` percent-encoded as UTF-8, sparing ``PATH_CHARS``."""
    try:
        return "".join(
            c if c in PATH_CHARS else "".join(f"%{b:02X}" for b in c.encode("utf-8"))
            for c in path
        )
    except UnicodeEncodeError as exc:
        raise ContractBroken(f"accepted the path {path!r}, which is not text") from exc


def expected_base_url(server: str, repository: str, nexus_version: str) -> str:
    """The URL an accepted ``server`` must give: its scheme, authority and
    context path, then the version's layout and the repository."""
    # The input is stripped, then trailing slashes; URL parsing drops
    # leading controls and spaces, and tabs and newlines anywhere
    text = server.strip().rstrip("/").lstrip(LEADING_DROPPED)
    for c in "\t\r\n":
        text = text.replace(c, "")
    scheme, separator, rest = text.partition("://")
    rest, _, fragment = rest.partition("#")
    rest, _, query = rest.partition("?")
    if not separator or query or fragment:
        raise ContractBroken(f"accepted {server!r}, which has no authority, or a query")
    authority, slash, path = rest.partition("/")
    return (
        f"{scheme.lower()}://{authority}{_encode_path(slash + path)}"
        + f"/{LAYOUTS[nexus_version]}/{repository}/"
    )


def check_base_url(
    server: str, repository: str, nexus_version: str, outcome: str | ActionError
) -> None:
    """repository_base_url refused unusable input, or built a URL that is
    safe to use."""
    if isinstance(outcome, ActionError):
        if plainly_valid(server, repository, nexus_version):
            raise ContractBroken(f"refused {server!r}, {repository!r}: {outcome}")
        return
    if nexus_version not in LAYOUTS or not _valid_repository(repository):
        raise ContractBroken(
            f"accepted {repository!r} on Nexus {nexus_version!r}: {outcome!r}"
        )
    scheme, separator, rest = outcome.partition("://")
    netloc, slash, path = rest.partition("/")
    if not separator or not slash or scheme not in {"http", "https"}:
        raise ContractBroken(f"{outcome!r} from {server!r} is not an http(s) URL")
    # Before the first slash, a query or fragment hides in netloc
    if "?" in outcome or "#" in outcome:
        raise ContractBroken(f"{outcome!r} carries a query or fragment")
    if netloc.startswith("["):
        host, bracket, port = netloc[1:].partition("]")
        if not bracket:
            raise ContractBroken(f"{outcome!r} has an unclosed IPv6 host")
        # http_get's urlsplit refuses any other bracketed host
        if host and not _bracketed_host(host):
            raise ContractBroken(f"{outcome!r} brackets a host that is not IPv6")
    else:
        host, colon, digits = netloc.partition(":")
        port = colon + digits
    if not host or "@" in netloc:
        raise ContractBroken(f"{outcome!r} has no host, or carries credentials")
    # IDNA normalises the host by NFKC, so "\uff0f" would become a "/"
    # there; ":" is dropped first, as a port or IPv6 address holds one
    normalised = unicodedata.normalize("NFKC", netloc.replace(":", ""))
    if any(c in normalised for c in URL_DELIMITERS):
        raise ContractBroken(f"{outcome!r} has an authority that normalises badly")
    # IDNA passes these through in an ASCII label; http.client does not
    if any(c in UNSENDABLE_HOST_CHARS for c in host):
        raise ContractBroken(f"{outcome!r} has a host http.client refuses")
    # http_get connects to urlsplit's lowercased hostname, IDNA-encoded,
    # brackets stripped: an IPvFuture label or an IPv6 zone counts too
    try:
        _ = host.lower().encode("idna")
    except UnicodeError as exc:
        raise ContractBroken(f"{outcome!r} has a host http.client cannot send") from exc
    # RFC 3986 allows an empty port, which means the default, and
    # http.client reads "host:" that way; zero padding is allowed too
    number = port[1:]
    significant = number.lstrip("0") or "0"
    if port not in ("", ":") and not (
        port[0] == ":"
        and number.isascii()
        and number.isdigit()
        and len(significant) <= 5
        and int(significant) <= 65535
    ):
        raise ContractBroken(f"{outcome!r} has the port {port!r}")
    if scheme == "http" and host.lower() not in LOOPBACK_HOSTS:
        raise ContractBroken(f"{outcome!r} is plain http to a remote host")
    if not all(c in PATH_CHARS for c in path):
        raise ContractBroken(f"{outcome!r} has a path http.client cannot send")
    try:
        _ = outcome.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ContractBroken(f"{outcome!r} cannot be logged") from exc
    # Last, so a URL unsafe in itself fails on the check that names why
    expected = expected_base_url(server, repository, nexus_version)
    if outcome != expected:
        raise ContractBroken(f"{outcome!r} from {server!r} is not {expected!r}")


def _xml_text(text: str) -> str:
    """``text`` as XML character data: legal characters only, escaped."""
    legal = "".join(
        c
        for c in text
        if c in "\t\n\r"
        or "\x20" <= c <= "\ud7ff"
        or "\ue000" <= c <= "\ufffd"
        or c >= "\U00010000"
    )
    return legal.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def planted_metadata(text: str) -> list[tuple[bytes, bool]]:
    """Bodies wrapping ``text``, each with the verdict it must get."""
    inner = _xml_text(text)
    bodies = [
        (f"<metadata>{inner}</metadata>", True),
        (f'<?xml version="1.0"?>\n<metadata><v>{inner}</v></metadata>', True),
        (f'<m:metadata xmlns:m="urn:x">{inner}</m:metadata>', True),
        (f"<html><metadata>{inner}</metadata></html>", False),
        (f"<metadatas>{inner}</metadatas>", False),
        (f"<metadata>{inner}", False),
        (f"<metadata>{inner}</metadata><", False),
        (
            f'<?xml version="1.0" encoding="x-unknown"?><metadata>{inner}</metadata>',
            False,
        ),
    ]
    return [(body.encode("utf-8"), verdict) for body, verdict in bodies]


def check_verdict(what: str, actual: object, expected: bool) -> None:
    """A predicate returned the bool it must, not merely an equal value."""
    if type(actual) is not bool or actual is not expected:
        raise ContractBroken(f"{what}: {actual!r}, not {expected}")


def expected_checksum(sidecar: bytes, body: bytes, extension: str) -> bool:
    """Whether the sidecar's first ASCII word is the body's digest."""
    if any(b >= 0x80 for b in sidecar):
        return False
    start = 0
    while start < len(sidecar) and sidecar[start] in ASCII_WHITESPACE:
        start += 1
    end = start
    while end < len(sidecar) and sidecar[end] not in ASCII_WHITESPACE:
        end += 1
    digest = HASHES[extension](body, usedforsecurity=False).hexdigest()
    return end > start and sidecar[start:end].lower() == digest.encode()


def planted_checksums(
    body: bytes, extension: str, style: int
) -> list[tuple[bytes, bool]]:
    """Sidecars for ``body``, each with the verdict it must get."""
    digest = HASHES[extension](body, usedforsecurity=False).hexdigest()
    spelled = digest.upper() if style & 1 else digest
    suffix = "  maven-metadata.xml\n" if style & 2 else "\n" if style & 4 else ""
    wrong = spelled[:-1] + ("1" if spelled[-1] == "0" else "0")
    return [
        ((spelled + suffix).encode(), True),
        ((wrong + suffix).encode(), False),
        ((spelled[:-1] + suffix).encode(), False),
        (suffix.encode(), False),
    ]


def fuzz_base_url(data: bytes) -> None:
    """Check repository_base_url on three NUL-separated fields."""
    fields = data.split(b"\x00", 2)
    server, repository, nexus_version = (decode(f) for f in [*fields, b"", b""][:3])
    outcome = attempt(lambda: repository_base_url(server, repository, nexus_version))
    if isinstance(outcome, ActionError):
        _ = emit_strictly(str(outcome))
    check_base_url(server, repository, nexus_version, outcome)


def fuzz_metadata(body: bytes) -> None:
    """Check looks_like_metadata on the body, and on bodies built from it."""
    actual = looks_like_metadata(body)
    if type(actual) is not bool:
        raise ContractBroken(f"looks_like_metadata returned {actual!r}")
    for planted, expected in planted_metadata(decode(body)):
        check_verdict(f"{planted!r}", looks_like_metadata(planted), expected)


def fuzz_checksum(data: bytes) -> None:
    """Check checksum_matches on a sidecar and body from the input.

    Byte 0 picks the extension and the planted sidecars' spelling;
    bytes 1-2 give the sidecar's length, the rest is the body.
    """
    if len(data) < 3:
        return
    extension = EXTENSIONS[data[0] % len(EXTENSIONS)]
    length = int.from_bytes(data[1:3], "big")
    sidecar, body = data[3 : 3 + length], data[3 + length :]
    check_verdict(
        f"{sidecar!r} for {extension}",
        checksum_matches(sidecar, body, extension),
        expected_checksum(sidecar, body, extension),
    )
    for planted, expected in planted_checksums(body, extension, data[0] >> 1):
        check_verdict(
            f"{planted!r} for {extension}",
            checksum_matches(planted, body, extension),
            expected,
        )


def fuzz_one(data: bytes) -> None:
    """One input: the first byte picks the target, the rest feeds it."""
    if not data:
        return
    target = data[0] % 3
    if target == 0:
        fuzz_base_url(data[1:])
    elif target == 1:
        fuzz_metadata(data[1:])
    else:
        fuzz_checksum(data[1:])


def _checksum_input(selector: int, sidecar: bytes, body: bytes) -> bytes:
    return (
        b"\x02" + bytes([selector]) + len(sidecar).to_bytes(2, "big") + sidecar + body
    )


METADATA_BODY = (
    b'<?xml version="1.0" encoding="UTF-8"?>\n<metadata modelVersion="1.1.0">'
    + b"<groupId>org.example</groupId><artifactId>core</artifactId>"
    + b"<versioning><snapshot><buildNumber>41</buildNumber></snapshot>"
    + b"</versioning></metadata>\n"
)
MD5 = hashlib.md5(METADATA_BODY, usedforsecurity=False).hexdigest().encode()
SHA1 = hashlib.sha1(METADATA_BODY, usedforsecurity=False).hexdigest().encode()

SEEDS: tuple[bytes, ...] = (
    b"\x00https://nexus.example.org/\x00snapshots\x002",
    b"\x00https://nexus.example.org\x00snapshots\x003",
    b"\x00http://localhost:8081/nexus\x00maven-snapshots\x003",
    b"\x00http://[::1]:8081\x00r\x002",
    b"\x00HTTPS://Nexus.Example.org:443/a%20b/na\xc3\xafve\x00r\x003",
    b"\x00https://nexus.ex\xc3\xa4mple.org\x00r\x003",
    b"\x00http://nexus.example.org\x00r\x002",
    b"\x00https://user:pw@nexus.example.org\x00r\x002",
    b"\x00https://@nexus.example.org\x00r\x002",
    b"\x00https://nexus.example.org/?x=1#f\x00r\x002",
    b"\x00ftp://nexus.example.org\x00r\x002",
    b"\x00https://n.example.org:99999\x00r\x002",
    b"\x00https://[::1\x00r\x002",
    b"\x00https://[127.0.0.1]\x00r\x002",
    b"\x00https://[fe80::1%25eth0]:8443\x00r\x003",
    b"\x00https://[v1.x]\x00r\x003",
    b"\x00https://[V1.x]\x00r\x003",
    b"\x00https://[v1." + b"a" * 64 + b"]\x00r\x003",
    b"\x00https://[fe80::1%25" + b"e" * 64 + b"]\x00r\x003",
    b"\x00https://n ex.example.org/ctx\x00r\x003",
    b"\x00https://n\x01ex.example.org\x00r\x003",
    b"\x00https://n\xef\xbc\x8fexample.org\x00r\x003",
    b"\x00https://n\xef\xbc\xa0example.org:8443\x00r\x003",
    b"\x00https://n\xef\xbc\xa0example.o\x84g:84\x033\x00r\x003",
    b"\x00https://\xe2\x84\x80.example.org\x00r\x002",
    b"\x00https://" + b"a" * 64 + b".example.org\x00r\x002",
    b"\x00https://n.example.org\x00..\x003",
    b"\x00https://n.example.org\x00r\x004",
    b"\x00https://n.example.org/\xed\xb2\x80\x00r\x003",
    b"\x00https://n.example.org/\xff\x00r\x003",
    b"\x00https://n.example.org:\xd9\xa3\x00r\x003",
    b"\x00https://n.example.org://other.example.org:443/p\x00r\x003",
    b"\x00 https://n.example.org/a\tb\nc \x00r\x003",
    b"\x01" + METADATA_BODY,
    b'\x01<?xml version="1.0"?><html><body>Login</body></html>',
    b'\x01<?xml version="1.0" encoding="utf-16"?><metadata/>',
    b'\x01<?xml version="1.0" encoding="x-unknown"?><metadata/>',
    b'\x01<!DOCTYPE m [<!ENTITY a "aaaa"><!ENTITY b "&a;&a;&a;">]><metadata>&b;</metadata>',
    b"\x01" + b"<a>" * 5000 + b"</a>" * 5000,
    b"\x01\xff\xfe<\x00m\x00/\x00>\x00",
    _checksum_input(0, MD5, METADATA_BODY),
    _checksum_input(3, MD5.upper() + b"  maven-metadata.xml\n", METADATA_BODY),
    _checksum_input(5, SHA1 + b"\n", METADATA_BODY),
    _checksum_input(1, b"\x1c" + SHA1 + b"\x1fx", METADATA_BODY),
    _checksum_input(0, b"\xff" + MD5, METADATA_BODY),
    _checksum_input(0, b"", b""),
    _checksum_input(2, b"0" * 300, b"x" * 300),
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

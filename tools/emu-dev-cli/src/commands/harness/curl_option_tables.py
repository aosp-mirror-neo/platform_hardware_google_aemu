# Copyright 2026 The Android Open Source Project
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Pure zero-I/O declarative option tables for `curl(1)` / `gob-curl`.

Matches `curl` `tool_getparam.c` short/long option definitions without I/O.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final

__PURE_ZERO_IO__: Final[bool] = True


@dataclass(frozen=True, slots=True)
class CurlOptionSpec:
    """Declarative specification for one `curl` short or long option."""

    name: str
    role: str
    takes_value: bool = False
    always_denied: bool = False
    globally_opaque: bool = False


SHORT_BOOL_SPECS: Final[Mapping[str, CurlOptionSpec]] = MappingProxyType({
    "#": CurlOptionSpec("-#", "noop_bool"),
    "0": CurlOptionSpec("-0", "noop_bool"),
    "4": CurlOptionSpec("-4", "noop_bool"),
    "6": CurlOptionSpec("-6", "noop_bool"),
    "G": CurlOptionSpec("-G", "get"),
    "I": CurlOptionSpec("-I", "head"),
    "J": CurlOptionSpec("-J", "noop_bool"),
    "L": CurlOptionSpec("-L", "location"),
    "M": CurlOptionSpec("-M", "help"),
    "N": CurlOptionSpec("-N", "noop_bool"),
    "O": CurlOptionSpec("-O", "noop_bool"),
    "R": CurlOptionSpec("-R", "noop_bool"),
    "S": CurlOptionSpec("-S", "noop_bool"),
    "V": CurlOptionSpec("-V", "help"),
    "f": CurlOptionSpec("-f", "noop_bool"),
    "g": CurlOptionSpec("-g", "globoff"),
    "h": CurlOptionSpec("-h", "help"),
    "i": CurlOptionSpec("-i", "noop_bool"),
    "k": CurlOptionSpec("-k", "noop_bool"),
    "n": CurlOptionSpec("-n", "noop_bool"),
    "p": CurlOptionSpec("-p", "proxy", always_denied=True),
    "q": CurlOptionSpec("-q", "noop_bool"),
    "s": CurlOptionSpec("-s", "noop_bool"),
    "v": CurlOptionSpec("-v", "noop_bool"),
})

SHORT_VALUE_SPECS: Final[Mapping[str, CurlOptionSpec]] = MappingProxyType({
    "A":
        CurlOptionSpec("-A", "meta", takes_value=True),
    "D":
        CurlOptionSpec("-D", "meta", takes_value=True),
    "E":
        CurlOptionSpec("-E", "meta", takes_value=True),
    "F":
        CurlOptionSpec("-F", "form", takes_value=True),
    "H":
        CurlOptionSpec("-H", "header", takes_value=True),
    "K":
        CurlOptionSpec(
            "-K",
            "config",
            takes_value=True,
            always_denied=True,
            globally_opaque=True,
        ),
    "T":
        CurlOptionSpec("-T", "upload_file", takes_value=True),
    "U":
        CurlOptionSpec("-U", "proxy", takes_value=True, always_denied=True),
    "X":
        CurlOptionSpec("-X", "request", takes_value=True),
    "Y":
        CurlOptionSpec("-Y", "meta", takes_value=True),
    "b":
        CurlOptionSpec("-b", "cookie", takes_value=True),
    "c":
        CurlOptionSpec("-c", "meta", takes_value=True),
    "d":
        CurlOptionSpec("-d", "data_plain", takes_value=True),
    "e":
        CurlOptionSpec("-e", "meta", takes_value=True),
    "m":
        CurlOptionSpec("-m", "meta", takes_value=True),
    "o":
        CurlOptionSpec("-o", "meta", takes_value=True),
    "r":
        CurlOptionSpec("-r", "meta", takes_value=True),
    "u":
        CurlOptionSpec("-u", "user", takes_value=True),
    "w":
        CurlOptionSpec("-w", "write_out", takes_value=True),
    "x":
        CurlOptionSpec("-x", "proxy", takes_value=True, always_denied=True),
    "y":
        CurlOptionSpec("-y", "meta", takes_value=True),
    "z":
        CurlOptionSpec("-z", "meta", takes_value=True),
})

LONG_BOOL_ROLES: Final[Mapping[str, str]] = MappingProxyType({
    "--anyauth": "noop_bool",
    "--basic": "noop_bool",
    "--compressed": "noop_bool",
    "--create-dirs": "noop_bool",
    "--digest": "noop_bool",
    "--disable": "noop_bool",
    "--disallow-username-in-url": "noop_bool",
    "--fail": "noop_bool",
    "--fail-early": "noop_bool",
    "--fail-with-body": "noop_bool",
    "--get": "get",
    "--globoff": "globoff",
    "--head": "head",
    "--help": "help",
    "--http1.0": "noop_bool",
    "--http1.1": "noop_bool",
    "--http2": "noop_bool",
    "--http2-prior-knowledge": "noop_bool",
    "--http3": "noop_bool",
    "--include": "noop_bool",
    "--insecure": "noop_bool",
    "--ipv4": "noop_bool",
    "--ipv6": "noop_bool",
    "--location": "location",
    "--manual": "help",
    "--negotiate": "noop_bool",
    "--netrc": "noop_bool",
    "--netrc-optional": "noop_bool",
    "--no-buffer": "noop_bool",
    "--no-clobber": "noop_bool",
    "--no-keepalive": "noop_bool",
    "--no-progress-meter": "noop_bool",
    "--no-sessionid": "noop_bool",
    "--no-styled-output": "noop_bool",
    "--ntlm": "noop_bool",
    "--parallel": "noop_bool",
    "--progress-bar": "noop_bool",
    "--raw": "noop_bool",
    "--remote-header-name": "noop_bool",
    "--remote-name": "noop_bool",
    "--remote-time": "noop_bool",
    "--remove-on-error": "noop_bool",
    "--retry-all-errors": "noop_bool",
    "--retry-connrefused": "noop_bool",
    "--show-error": "noop_bool",
    "--silent": "noop_bool",
    "--ssl": "noop_bool",
    "--ssl-reqd": "noop_bool",
    "--styled-output": "noop_bool",
    "--tr-encoding": "noop_bool",
    "--verbose": "noop_bool",
    "--version": "help",
})

LONG_VALUE_ROLES: Final[Mapping[str, str]] = MappingProxyType({
    "--cacert": "meta",
    "--capath": "meta",
    "--cert": "meta",
    "--connect-timeout": "meta",
    "--cookie": "cookie",
    "--cookie-jar": "meta",
    "--data": "data_plain",
    "--data-ascii": "data_plain",
    "--data-binary": "data_binary",
    "--data-raw": "data_raw",
    "--data-urlencode": "data_urlencode",
    "--dump-header": "meta",
    "--expect100-timeout": "meta",
    "--form": "form",
    "--form-string": "form",
    "--header": "header",
    "--json": "json",
    "--keepalive-time": "meta",
    "--key": "meta",
    "--limit-rate": "meta",
    "--max-filesize": "meta",
    "--max-redirs": "meta",
    "--max-time": "meta",
    "--oauth2-bearer": "meta",
    "--output": "meta",
    "--range": "meta",
    "--referer": "meta",
    "--request": "request",
    "--retry": "meta",
    "--retry-delay": "meta",
    "--retry-max-time": "meta",
    "--speed-limit": "meta",
    "--speed-time": "meta",
    "--stderr": "meta",
    "--time-cond": "meta",
    "--trace": "meta",
    "--trace-ascii": "meta",
    "--upload-file": "upload_file",
    "--url": "url",
    "--url-query": "url_query",
    "--user": "user",
    "--user-agent": "meta",
    "--write-out": "write_out",
})

DENIED_LONG_BOOLS: Final[frozenset[str]] = frozenset({
    "--location-trusted",
    "--path-as-is",
    "--post301",
    "--post302",
    "--post303",
    "--proxytunnel",
})

DENIED_LONG_VALUES: Final[Mapping[str, tuple[str, bool]]] = MappingProxyType({
    "--abstract-unix-socket": ("unix-socket", False),
    "--config": ("config", True),
    "--connect-to": ("connect-to", False),
    "--doh-url": ("dns", False),
    "--preproxy": ("proxy", False),
    "--proto": ("proto", False),
    "--proto-default": ("proto", False),
    "--proto-redir": ("proto-redir", False),
    "--proxy": ("proxy", False),
    "--request-target": ("request-target", False),
    "--resolve": ("resolve", False),
    "--unix-socket": ("unix-socket", False),
    "--variable": ("variable", True),
})

DENIED_LONG_PREFIXES: Final[tuple[tuple[str, str, bool], ...]] = (
    ("--expand-", "expand", True),
    ("--proxy", "proxy", False),
    ("--socks", "proxy", False),
    ("--dns-", "dns", False),
    ("--haproxy-", "proxy", False),
)

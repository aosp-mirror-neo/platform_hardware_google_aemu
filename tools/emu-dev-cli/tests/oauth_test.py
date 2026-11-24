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
"""Hermetic unit tests for Layer-1 `:emu_core` `clients.oauth` stack.

Uses real temporary files via `CredentialProbeRoots.for_testing` and injected
`ProcessRunner` / `uid_provider` / `urlopen` doubles (zero blanket
`os.path.exists`, `os.path.isfile`, `Path.read_text`, or `builtins.open` mocks).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import importlib
import json
import os
from pathlib import Path
import ssl
import sys
import tempfile
import types
import unittest
from unittest.mock import patch
import urllib.parse

from clients import oauth as oauth_mod
from clients.oauth import (
    DEFAULT_QUOTA_PROJECT,
    OAuthTokenManager,
    get_quota_project,
    get_ssl_context,
    resolve_default_adc_path,
)
from clients.oauth_helpers import (
    clean_oauth_token,
    default_is_tty_probe,
    expand_oauth_scopes,
    extract_token_from_command_output,
    is_file_safe,
    normalize_rejected_tokens,
    normalize_scopes,
    path_exists_safe,
    paths_refer_to_same_file,
    probe_is_tty,
    resolve_home_dir,
)
from clients.oauth_providers import (
    OAuthProbeContext,
    build_remote_oauth2l_commands,
    build_ssh_host_list,
    iter_sso_provider_tokens,
    normalize_ssh_host,
    read_windows_sso_tokens,
    refresh_adc_file_token,
    resolve_windows_cookie_username,
    run_gcloud_adc_token,
    run_token_command,
)
from core.actor_policy import (
    CredentialProbeRoots,
    HostUidClassification,
    PrincipalResolution,
)
from core.architecture_policies import (
    LEGACY_UNRATCHETED_LIB_MODULES,
    RETIRED_PATHS,
)
from core.process import FakeProcessRunner, ProcessResult


def _human_uid() -> tuple[int | None, str | None]:
    return (2000, "alice")


def _agent_uid() -> tuple[int | None, str | None]:
    return (2001, "groupagent-android-emulator")


def _corp_agent_uid() -> tuple[int | None, str | None]:
    return (2002, "corpagent-eng-emu")


def _no_uid() -> tuple[int | None, str | None]:
    return (None, None)


def _root_uid() -> tuple[int | None, str | None]:
    return (0, "root")


def _system_uid() -> tuple[int | None, str | None]:
    return (100, "daemon")


def _raiser(exc: BaseException) -> Callable[..., None]:
    """Returns a callable that raises `exc` regardless of arguments."""

    def _raise(*_args: object, **_kwargs: object) -> None:
        raise exc

    return _raise


class _FakeHttpResponse:
    """Minimal context-manager HTTP response stub for direct ADC refreshes."""

    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    def read(self) -> bytes:
        return self._payload

    def __enter__(self) -> _FakeHttpResponse:
        return self

    def __exit__(self, *_exc: object) -> bool:
        return False


def _make_runner(
    handler: Callable[[tuple[str, ...]], ProcessResult] | None = None,
) -> FakeProcessRunner:
    """Creates a hermetic `FakeProcessRunner` defaulting to exit code 1."""
    runner = FakeProcessRunner(
        default_result=ProcessResult(args=(), returncode=1))
    if handler is not None:
        runner.register_prefix((), lambda call: handler(call.args))
    return runner


def _make_unicode_roots(
    tmp_dir: str | Path,
    *,
    with_google_data: bool = False,
    with_sso_bin: bool = False,
    is_tty: bool | None = None,
) -> tuple[Path, CredentialProbeRoots]:
    base = Path(tmp_dir) / "测试_🚀_é"
    base.mkdir(parents=True, exist_ok=True)
    probe = None if is_tty is None else (lambda: is_tty)
    roots = CredentialProbeRoots.for_testing(base, is_tty_probe=probe)
    if with_google_data:
        assert roots.google_data_dir is not None
        roots.google_data_dir.mkdir(parents=True, exist_ok=True)
    if with_sso_bin:
        assert roots.oneplatform_sso_bin is not None
        roots.oneplatform_sso_bin.parent.mkdir(parents=True, exist_ok=True)
        roots.oneplatform_sso_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    return base, roots


class RetiredShimAndExportsTest(unittest.TestCase):
    """Verifies `src/lib/oauth.py` retirement and `clients.oauth` exports."""

    def test_lib_oauth_shim_is_retired_and_isolated(self) -> None:
        self.assertIn("src/lib/oauth.py", RETIRED_PATHS)
        self.assertNotIn("src/lib/oauth.py", LEGACY_UNRATCHETED_LIB_MODULES)
        # Inside Bazel's `:emu_core` sandbox this also verifies `lib.*` isolation;
        # full on-disk deletion is enforced by `core_architecture_ratchet_test`.
        with self.assertRaises(ModuleNotFoundError):
            importlib.import_module("lib.oauth")

    def test_public_exports_and_symbols(self) -> None:
        for name in (
                "DEFAULT_QUOTA_PROJECT",
                "OAuthTokenManager",
                "SsoFallbackProvider",
                "SsoProviderSpec",
                "get_quota_project",
                "get_ssl_context",
                "resolve_default_adc_path",
        ):
            self.assertIn(name, oauth_mod.__all__)
            self.assertTrue(hasattr(oauth_mod, name))


class TokenSanitizationTest(unittest.TestCase):
    """Tests strict single-line `clean_oauth_token` and command output parsing."""

    def test_clean_token_valid_values(self) -> None:
        self.assertEqual(clean_oauth_token("Bearer my_token_123\n"),
                         "my_token_123")
        self.assertEqual(
            OAuthTokenManager.clean_token("Authorization: Bearer tok_abc\r\n"),
            "tok_abc",
        )
        self.assertEqual(clean_oauth_token("Authorization: raw_tok_42\n"),
                         "raw_tok_42")
        self.assertEqual(clean_oauth_token("  my_token_123  "), "my_token_123")
        self.assertEqual(clean_oauth_token("tok_测试_🚀_é"), "tok_测试_🚀_é")
        self.assertEqual(clean_oauth_token("Basic dXNlcjpwYXNz\n"),
                         "Basic dXNlcjpwYXNz")
        self.assertEqual(
            clean_oauth_token("Authorization: Basic dXNlcjpwYXNz\n"),
            "Basic dXNlcjpwYXNz",
        )

    def test_clean_token_rejects_errors_crlf_and_embedded_bearer(self) -> None:
        for bad in (
                None,
                "",
                "   \t\n ",
                "Bearer ",
                "Bearer Bearer",
                "Authorization: Bearer ",
                "Authorization: Basic ",
                "Authorization:",
                "Authorization: Error: bad",
                "Basic ",
                "Basic a b",
                "Basic a\nb",
                "Basic dXNlcjpwYXNz\x7f",
                "Authorization: Basic dXNlcjpwYXNz Bearer foo",
                "Error: Failed to fetch token",
                "Error: missing Bearer token",
                "error: invalid grant Bearer foo",
                "ErrorNoSpace",
                "Bearer Error: expired",
                "foo Bearer bar",
                "invalid token with spaces",
                "tok\r\nX-Injected: evil",
                "Bearer tok1\r\nX-Injected: evil\r\nAuthorization: Bearer tok2",
                "Fetching Bearer token...\ntok_real_alpha\n",
                "tok\x00bad",
                "tok\x7fbad",
                "tok\twith_tab",
        ):
            self.assertIsNone(clean_oauth_token(bad), f"Expected None: {bad!r}")
        self.assertIsNone(clean_oauth_token(123))  # type: ignore[arg-type]

    def test_extract_token_from_command_output(self) -> None:
        self.assertEqual(
            extract_token_from_command_output("Authorization: Bearer tok_1\n"),
            "tok_1",
        )
        self.assertEqual(
            extract_token_from_command_output(
                "Fetching Bearer token...\ntok_real_alpha\n"),
            "tok_real_alpha",
        )
        self.assertEqual(
            extract_token_from_command_output(
                "Refreshing...\nWARNING: note here\ntok_good_alpha\n"),
            "tok_good_alpha",
        )
        self.assertEqual(
            extract_token_from_command_output(
                "banner line\nAuthorization: Bearer tok_tail\n"),
            "tok_tail",
        )
        for bad in (
                "",
                "   \n\n",
                "Error: missing Bearer token\n",
                "ERROR: (gcloud.auth) reauth failed\n",
                "Fetching...\nError: failed\ntok_bogus\n",
                "Bearer tok1\r\nX-Injected: evil\r\nAuthorization: Bearer tok2",
                "Authorization: Bearer t1\nAuthorization: Bearer t2\n",
                "Bearer\ntok_bogus\n",
                "X-Injected: evil\nAuthorization: Bearer tok2\n",
                "Fetching...\nAuthorization: Basic dXNlcjpwYXNz Bearer foo\n",
        ):
            self.assertIsNone(
                extract_token_from_command_output(bad),
                f"Expected None for stdout: {bad!r}",
            )
        self.assertIsNone(
            extract_token_from_command_output(None)  # type: ignore[arg-type]
        )

    def test_normalize_rejected_and_scopes(self) -> None:
        self.assertEqual(normalize_rejected_tokens(None), frozenset())
        self.assertEqual(
            normalize_rejected_tokens(["Bearer t1\n", "t2", "Error: x", ""]),
            frozenset({"t1", "t2"}),
        )
        self.assertEqual(
            normalize_scopes(["  devstorage.read_only  ", "", "   ", "a"]),
            ["devstorage.read_only", "a"],
        )
        self.assertEqual(
            expand_oauth_scopes([
                "devstorage.read_only",
                "https://www.googleapis.com/auth/buganizer",
                "",
                "  ",
            ]),
            [
                "https://www.googleapis.com/auth/devstorage.read_only",
                "https://www.googleapis.com/auth/buganizer",
            ],
        )


class HelpersFilesystemAndEnvTest(unittest.TestCase):
    """Covers path checks, SSL CA fallback, TTY probe, ADC paths, and quota."""

    def test_safe_path_predicates_and_same_file(self) -> None:
        self.assertFalse(is_file_safe(None))
        self.assertFalse(path_exists_safe(None))

        class _BoomPath:

            def is_file(self) -> bool:
                raise OSError("boom")

            def exists(self) -> bool:
                raise OSError("boom")

            def resolve(self) -> Path:
                raise OSError("boom")

        boom = _BoomPath()
        self.assertFalse(is_file_safe(boom))  # type: ignore[arg-type]
        self.assertFalse(path_exists_safe(boom))  # type: ignore[arg-type]
        self.assertFalse(
            paths_refer_to_same_file(boom,
                                     Path("/tmp/x"))  # type: ignore[arg-type]
        )
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "测试_🚀_é" / "sso"
            p.parent.mkdir()
            p.write_text("ok", encoding="utf-8")
            self.assertTrue(is_file_safe(p))
            self.assertFalse(is_file_safe(p.parent))
            self.assertTrue(path_exists_safe(p.parent))
            self.assertTrue(paths_refer_to_same_file(p, p.parent / "." / "sso"))
            self.assertFalse(paths_refer_to_same_file(p, p.parent / "other"))

    def test_tty_probe_helpers(self) -> None:
        self.assertTrue(probe_is_tty(lambda: True))
        self.assertFalse(probe_is_tty(lambda: False))
        self.assertFalse(probe_is_tty(_raiser(OSError("detached"))))

        class _FakeStream:

            def __init__(self, result: bool | Exception) -> None:
                self._result = result

            def isatty(self) -> bool:
                if isinstance(self._result, Exception):
                    raise self._result
                return self._result

        with patch.object(sys, "stdin", _FakeStream(True)):
            self.assertTrue(default_is_tty_probe())
            self.assertTrue(probe_is_tty(None))
        with patch.object(sys, "stdin", _FakeStream(False)):
            self.assertFalse(default_is_tty_probe())
        with patch.object(sys, "stdin", _FakeStream(ValueError("closed"))):
            self.assertFalse(default_is_tty_probe())
        with patch.object(sys, "stdin", None):
            self.assertFalse(default_is_tty_probe())
        with patch.object(sys, "stdin", object()):
            self.assertFalse(default_is_tty_probe())

    def test_get_ssl_context_fallback_paths(self) -> None:
        self.assertIsInstance(get_ssl_context(), ssl.SSLContext)

        class _FakeSslContext:

            def __init__(self) -> None:
                self.loaded: list[str] = []

            def get_ca_certs(self) -> list[object]:
                return []

            def load_verify_locations(self, cafile: str | None = None) -> None:
                assert cafile is not None
                if "bad.pem" in cafile:
                    raise ssl.SSLError("bad pem")
                self.loaded.append(cafile)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "测试_🚀_é"
            root.mkdir()
            bad = root / "bad.pem"
            bad.write_text("NOT A CERT", encoding="utf-8")
            good = root / "good.pem"
            good.write_text("FAKE CERT", encoding="utf-8")
            second = root / "second.pem"
            second.write_text("UNUSED", encoding="utf-8")
            fake_ctx = _FakeSslContext()
            with patch("clients.oauth_helpers.ssl.create_default_context",
                       return_value=fake_ctx):
                returned = get_ssl_context(ca_candidates=(root / "missing.pem",
                                                          bad, good, second))
            self.assertIs(returned, fake_ctx)
            self.assertEqual(fake_ctx.loaded, [str(good)])

    def test_resolve_home_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            u_home = Path(tmp) / "测试_🚀_é_home"
            u_home.mkdir()
            self.assertEqual(resolve_home_dir({}, home_dir=u_home), u_home)
            self.assertEqual(resolve_home_dir({"HOME": str(u_home)}), u_home)
            self.assertEqual(resolve_home_dir({"USERPROFILE": str(u_home)}),
                             u_home)
            with patch.object(Path, "home",
                              side_effect=RuntimeError("no home")):
                self.assertEqual(resolve_home_dir({}), Path("."))
            self.assertIsInstance(resolve_home_dir({}), Path)

    def test_resolve_default_adc_path_posix_and_env_controls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            u_home = Path(tmp) / "测试_🚀_é_home"
            u_home.mkdir()
            env_adc = str(u_home / "creds_é.json")
            self.assertEqual(
                resolve_default_adc_path(
                    env={"GOOGLE_APPLICATION_CREDENTIALS": f"  {env_adc}  "}),
                env_adc,
            )
            roots_no_env = CredentialProbeRoots.for_testing(
                u_home, allow_env_credential_paths=False)
            self.assertEqual(
                resolve_default_adc_path(
                    roots_no_env,
                    env={"GOOGLE_APPLICATION_CREDENTIALS": env_adc},
                ),
                str(roots_no_env.adc_credentials_path),
            )
            roots_with_env = CredentialProbeRoots.for_testing(u_home)
            self.assertEqual(
                resolve_default_adc_path(
                    roots_with_env,
                    env={"GOOGLE_APPLICATION_CREDENTIALS": "   "},
                ),
                str(roots_with_env.adc_credentials_path),
            )
            self.assertEqual(
                resolve_default_adc_path(env={"HOME": str(u_home)},
                                         os_name="posix"),
                str(u_home / ".config" / "gcloud" /
                    "application_default_credentials.json"),
            )

    def test_resolve_default_adc_path_windows_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            u_home = Path(tmp) / "测试_🚀_é_win"
            u_home.mkdir()
            appdata = u_home / "appdata"
            win_adc = appdata / "gcloud" / "application_default_credentials.json"
            posix_adc = (u_home / ".config" / "gcloud" /
                         "application_default_credentials.json")
            env = {"HOME": str(u_home), "APPDATA": str(appdata)}
            # Neither exists -> prefers Windows AppData path.
            self.assertEqual(resolve_default_adc_path(env=env, os_name="nt"),
                             str(win_adc))
            # Only POSIX path exists -> falls back to POSIX layout (Git Bash/MSYS2).
            posix_adc.parent.mkdir(parents=True)
            posix_adc.write_text("{}", encoding="utf-8")
            self.assertEqual(resolve_default_adc_path(env=env, os_name="nt"),
                             str(posix_adc))
            # Both exist -> prefers Windows AppData path.
            win_adc.parent.mkdir(parents=True)
            win_adc.write_text("{}", encoding="utf-8")
            self.assertEqual(resolve_default_adc_path(env=env, os_name="nt"),
                             str(win_adc))
            # Without APPDATA, uses `~/AppData/Roaming`.
            self.assertTrue(
                resolve_default_adc_path(
                    env={
                        "HOME": str(u_home / "empty")
                    },
                    os_name="nt",
                ).endswith(
                    os.path.join("AppData", "Roaming", "gcloud",
                                 "application_default_credentials.json")))

    def test_get_quota_project_env_adc_and_errors(self) -> None:
        self.assertEqual(
            get_quota_project(env={"GOOGLE_CLOUD_QUOTA_PROJECT": " p1 "}),
            "p1",
        )
        self.assertEqual(
            get_quota_project(
                env={
                    "GOOGLE_CLOUD_QUOTA_PROJECT": "   ",
                    "CLOUDSDK_CORE_PROJECT": "p2",
                    "GOOGLE_CLOUD_PROJECT": "p3",
                }),
            "p2",
        )
        self.assertEqual(
            get_quota_project(env={"GOOGLE_CLOUD_PROJECT": "proj-测试"}),
            "proj-测试",
        )
        with tempfile.TemporaryDirectory() as tmp:
            _, roots = _make_unicode_roots(tmp)
            adc = roots.adc_credentials_path
            assert adc is not None
            self.assertEqual(get_quota_project(roots, env={}),
                             DEFAULT_QUOTA_PROJECT)
            adc.parent.mkdir(parents=True, exist_ok=True)
            adc.write_text(json.dumps({"quota_project_id": " my-proj-🚀 "}),
                           encoding="utf-8")
            self.assertEqual(get_quota_project(roots, env={}), "my-proj-🚀")
            for payload in ("{}", '["not-a-dict"]', '{"quota_project_id": 123}',
                            '{"quota_project_id": "  "}', "{bad-json"):
                adc.write_text(payload, encoding="utf-8")
                self.assertEqual(get_quota_project(roots, env={}),
                                 DEFAULT_QUOTA_PROJECT)
            adc.write_bytes(b"\xff\xfe\xfd")
            self.assertEqual(get_quota_project(roots, env={}),
                             DEFAULT_QUOTA_PROJECT)


class ProviderHelpersUnitTest(unittest.TestCase):
    """Covers SSH host validation, Windows SSO reader, ADC refresh, and gcloud."""

    def test_ssh_host_validation_and_commands(self) -> None:
        for bad in (
                None,
                "  ",
                "-oProxyCommand=evil",
                "alice@-oProxyCommand=evil",
                "-alice@box.c.googlers.com",
                "@box.c.googlers.com",
                "alice@",
                "a@b@c",
                "ssh://box.c.googlers.com",
                "box$(id).c.googlers.com",
                "box;id",
                "box`id`",
                "box|sh",
                "bad host",
                "bad\nhost",
                "box\x7f.c.googlers.com",
        ):
            self.assertIsNone(normalize_ssh_host(bad), f"Rejected: {bad!r}")
        self.assertEqual(normalize_ssh_host("  box.c.googlers.com  "),
                         "box.c.googlers.com")
        self.assertEqual(normalize_ssh_host("alice@box.c.googlers.com"),
                         "alice@box.c.googlers.com")

        self.assertEqual(
            build_ssh_host_list(
                "alice",
                {"GLINUX_HOST": "alice.c.googlers.com"},
                is_verified_human=False,
                is_tty=True,
            ),
            [],
        )
        self.assertEqual(
            build_ssh_host_list(
                "alice",
                {"GLINUX_HOST": "box.c.googlers.com"},
                is_verified_human=True,
                is_tty=False,
            ),
            [],
        )
        self.assertEqual(
            build_ssh_host_list(
                None,
                {"GLINUX_HOST": "box.c.googlers.com"},
                is_verified_human=True,
                is_tty=True,
            ),
            [],
        )
        self.assertEqual(
            build_ssh_host_list(
                "-bad",
                {},
                is_verified_human=True,
                is_tty=True,
            ),
            [],
        )
        self.assertEqual(
            build_ssh_host_list(
                "alice",
                {
                    "GLINUX_HOST": "first.c.googlers.com",
                    "REMOTE_GLINUX_HOST": "first.c.googlers.com",
                },
                is_verified_human=True,
                is_tty=True,
            ),
            ["first.c.googlers.com", "alice.c.googlers.com"],
        )
        self.assertEqual(
            build_ssh_host_list(
                "alice",
                {
                    "GLINUX_HOST": "alice@-oBad=1",
                    "REMOTE_GLINUX_HOST": "second.c.googlers.com",
                },
                is_verified_human=True,
                is_tty=True,
            ),
            ["second.c.googlers.com", "alice.c.googlers.com"],
        )

        cmds = build_remote_oauth2l_commands(
            "alice@google.com",
            [
                "scope with;meta", "", "   ",
                "https://www.googleapis.com/auth/buganizer"
            ],
        )
        self.assertEqual(len(cmds), 2)
        self.assertIn("oauth2l header --sso alice@google.com", cmds[0])
        self.assertIn("'scope with;meta'", cmds[0])
        self.assertNotIn("'   '", cmds[0])
        self.assertIn("oauth2l fetch --sso alice@google.com", cmds[1])

    def test_windows_cookie_username_and_reader(self) -> None:
        self.assertEqual(
            resolve_windows_cookie_username("alice", {}, os_name="posix"),
            "alice",
        )
        self.assertIsNone(
            resolve_windows_cookie_username(None, {"USERNAME": "bob"},
                                            os_name="posix"))
        self.assertEqual(
            resolve_windows_cookie_username(None, {"USERNAME": " bob "},
                                            os_name="nt"),
            "bob",
        )
        self.assertEqual(
            resolve_windows_cookie_username(None, {},
                                            os_name="nt",
                                            getuser_fn=lambda: "from_getpass"),
            "from_getpass",
        )
        self.assertIsNone(
            resolve_windows_cookie_username(
                None,
                {},
                os_name="nt",
                getuser_fn=_raiser(
                    OSError("no user")),  # type: ignore[arg-type]
            ))
        # Untyped `None` return from `getuser_fn` must NOT stringify to `"None"`.
        self.assertIsNone(
            resolve_windows_cookie_username(
                None,
                {},
                os_name="nt",
                getuser_fn=lambda: None,  # type: ignore[return-value]
            ))
        for unsafe in ("a/b", "a\\b", "..", ".", "a\x00b", "   "):
            self.assertIsNone(
                resolve_windows_cookie_username(
                    unsafe,
                    {},
                    os_name="posix",
                ))
            self.assertIsNone(
                resolve_windows_cookie_username(
                    None,
                    {"USERNAME": unsafe},
                    os_name="nt",
                    getuser_fn=lambda: "",
                ))
        self.assertEqual(
            resolve_windows_cookie_username("  alice  ", {}, os_name="posix"),
            "alice",
        )
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "git-authentication.config"
            self.assertEqual(read_windows_sso_tokens(cfg), [])
            cfg.write_text(
                "# Authorization: Bearer commented_hash_stale\n"
                "  ; Authorization: Bearer commented_semi_stale\n"
                "Authorization: Bearer tok_1\n"
                "unrelated line\n"
                "Authorization: Basic dXNlcjpwYXNz\n"
                "Authorization: Error: bad\n",
                encoding="utf-8",
            )
            self.assertEqual(read_windows_sso_tokens(cfg),
                             ["tok_1", "Basic dXNlcjpwYXNz"])

            orig_read_text = Path.read_text

            def _fail_cfg_only(self_path: Path, *args: object,
                               **kwargs: object) -> str:
                if self_path == cfg:
                    raise OSError("locked")
                return orig_read_text(self_path, *args,
                                      **kwargs)  # type: ignore[arg-type]

            with patch.object(Path,
                              "read_text",
                              autospec=True,
                              side_effect=_fail_cfg_only):
                self.assertEqual(read_windows_sso_tokens(cfg), [])

    def test_refresh_adc_file_token_and_assertion_propagation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            adc = Path(tmp) / "测试_🚀_é" / "adc.json"
            self.assertIsNone(refresh_adc_file_token(adc))
            adc.parent.mkdir(parents=True)
            adc.write_text("[]", encoding="utf-8")
            self.assertIsNone(refresh_adc_file_token(adc))
            adc.write_text(json.dumps({"type": "service_account"}),
                           encoding="utf-8")
            self.assertIsNone(refresh_adc_file_token(adc))
            adc.write_text(
                json.dumps({
                    "type": "authorized_user",
                    "client_id": "cid"
                }),
                encoding="utf-8",
            )
            self.assertIsNone(refresh_adc_file_token(adc))
            adc.write_text(
                json.dumps({
                    "type": "authorized_user",
                    "client_id": "cid_测试",
                    "client_secret": None,
                    "refresh_token": "rtok_é",
                }),
                encoding="utf-8",
            )
            captured: list[tuple[str, bytes]] = []

            def _fake_urlopen(req, *, context=None, timeout=None):
                del context, timeout
                captured.append((req.full_url, req.data))
                return _FakeHttpResponse(
                    json.dumps({
                        "access_token": "Bearer adc_tok_🚀"
                    }).encode("utf-8"))

            self.assertEqual(
                refresh_adc_file_token(adc, urlopen=_fake_urlopen),
                "adc_tok_🚀",
            )
            self.assertEqual(captured[0][0],
                             "https://oauth2.googleapis.com/token")
            parsed = urllib.parse.parse_qs(captured[0][1].decode("utf-8"),
                                           keep_blank_values=True)
            self.assertEqual(parsed["client_id"], ["cid_测试"])
            self.assertEqual(parsed["client_secret"], [""])
            self.assertEqual(parsed["refresh_token"], ["rtok_é"])
            self.assertEqual(parsed["grant_type"], ["refresh_token"])

            # Non-dict JSON HTTP response & OSError return None cleanly.
            self.assertIsNone(
                refresh_adc_file_token(
                    adc,
                    urlopen=lambda *_a, **_k: _FakeHttpResponse(b"[]"),
                ))
            self.assertIsNone(
                refresh_adc_file_token(adc,
                                       urlopen=_raiser(OSError("net down"))))
            # AssertionError MUST propagate (never masked by broad except).
            with self.assertRaises(AssertionError):
                refresh_adc_file_token(adc,
                                       urlopen=_raiser(
                                           AssertionError("unexpected call")))

    def test_timed_out_subprocess_results_are_rejected(self) -> None:
        runner = _make_runner(
            lambda argv: ProcessResult(args=argv,
                                       returncode=0,
                                       stdout="should_be_ignored\n",
                                       timed_out=True))
        self.assertIsNone(run_token_command(runner, ["oauth2l", "fetch"]))
        self.assertIsNone(run_gcloud_adc_token(runner))


class OAuthInitAndCacheIsolationTest(unittest.TestCase):
    """Tests `env_vars`/`scopes` handling, scoped caching, and force_refresh."""

    def test_empty_env_vars_and_empty_scopes_not_overwritten_by_defaults(
        self,) -> None:
        raw_scopes: list[str] = []
        raw_env_vars: list[str] = []
        mgr = OAuthTokenManager(scopes=raw_scopes, env_vars=raw_env_vars)
        self.assertEqual(mgr.scopes, [])
        self.assertEqual(mgr.env_vars, [])
        raw_scopes.append("mutated")
        raw_env_vars.append("MUTATED_ENV")
        self.assertEqual(mgr.scopes, [])
        self.assertEqual(mgr.env_vars, [])

        default_mgr = OAuthTokenManager()
        self.assertEqual(default_mgr.scopes,
                         list(OAuthTokenManager.DEFAULT_SCOPES))
        self.assertEqual(
            default_mgr.env_vars,
            ["BUGANIZER_TOKEN", "ANDROID_BUILD_TOKEN", "OAUTH2_TOKEN"],
        )
        self.assertEqual(default_mgr.rejected_tokens, frozenset())
        self.assertIsNotNone(default_mgr.runner)
        self.assertIsNotNone(default_mgr.probe_roots)

    def test_save_cached_token_scopes_env_writes_strictly(self) -> None:
        shared_env: dict[str, str] = {"BUGANIZER_TOKEN": "keep_bug"}
        default_mgr = OAuthTokenManager(env=shared_env)
        default_mgr.save_cached_token("Bearer cached_tok_123")
        self.assertEqual(default_mgr._cached_token, "cached_tok_123")
        self.assertEqual(shared_env["OAUTH2_TOKEN"], "cached_tok_123")
        self.assertEqual(shared_env["BUGANIZER_TOKEN"], "keep_bug")

        # Scoped manager never touches `OAUTH2_TOKEN`.
        gcs_env: dict[str, str] = {"OAUTH2_TOKEN": "untouched_shared_tok"}
        gcs_mgr = OAuthTokenManager(
            scopes=["https://www.googleapis.com/auth/devstorage.read_only"],
            env_vars=["AEMU_GCS_OAUTH_TOKEN"],
            env=gcs_env,
        )
        gcs_mgr.save_cached_token("Bearer gcs_tok_🚀")
        self.assertEqual(gcs_mgr._cached_token, "gcs_tok_🚀")
        self.assertEqual(gcs_env["AEMU_GCS_OAUTH_TOKEN"], "gcs_tok_🚀")
        self.assertEqual(gcs_env["OAUTH2_TOKEN"], "untouched_shared_tok")

        custom_env: dict[str, str] = {}
        custom_mgr = OAuthTokenManager(env_vars=["FIRST_VAR", "SECOND_VAR"],
                                       env=custom_env)
        custom_mgr.save_cached_token("tok_first")
        self.assertEqual(custom_env, {"FIRST_VAR": "tok_first"})

        empty_env: dict[str, str] = {"OAUTH2_TOKEN": "must_stay"}
        empty_mgr = OAuthTokenManager(env_vars=[], env=empty_env)
        empty_mgr.save_cached_token("mem_only_tok")
        self.assertEqual(empty_mgr._cached_token, "mem_only_tok")
        self.assertEqual(empty_env, {"OAUTH2_TOKEN": "must_stay"})

        empty_mgr.save_cached_token("Error: bad")
        self.assertEqual(empty_mgr._cached_token, "mem_only_tok")

        self.assertTrue(empty_mgr.evict_rejected_token("mem_only_tok"))
        self.assertIsNone(empty_mgr._cached_token)
        empty_mgr.save_cached_token("mem_only_tok")
        self.assertIsNone(empty_mgr._cached_token)

    def test_force_refresh_resets_oauth2l_only_when_oauth2_token_configured(
        self,) -> None:
        scoped_env = {
            "AEMU_GCS_OAUTH_TOKEN": "stale_gcs",
            "OAUTH2_TOKEN": "host_oauth_keep",
            "BUGANIZER_TOKEN": "host_bug_keep",
        }
        runner = _make_runner()
        with tempfile.TemporaryDirectory() as tmp:
            _, roots = _make_unicode_roots(tmp, is_tty=False)
            mgr = OAuthTokenManager(
                scopes=["https://www.googleapis.com/auth/devstorage.read_only"],
                env_vars=["AEMU_GCS_OAUTH_TOKEN"],
                runner=runner,
                probe_roots=roots,
                env=scoped_env,
                uid_provider=_no_uid,
                google_auth_loader=lambda _s: None,
            )
            mgr._cached_token = "stale_mem"
            self.assertIsNone(mgr.get_token(force_refresh=True))
            self.assertNotIn("AEMU_GCS_OAUTH_TOKEN", scoped_env)
            self.assertEqual(scoped_env["OAUTH2_TOKEN"], "host_oauth_keep")
            self.assertEqual(scoped_env["BUGANIZER_TOKEN"], "host_bug_keep")
            self.assertFalse(
                any(c.args[:2] == ("oauth2l", "reset") for c in runner.calls))

        empty_env = {"OAUTH2_TOKEN": "stay_untouched"}
        runner2 = _make_runner()
        with tempfile.TemporaryDirectory() as tmp:
            _, roots = _make_unicode_roots(tmp, is_tty=False)
            mgr_empty = OAuthTokenManager(
                env_vars=[],
                runner=runner2,
                probe_roots=roots,
                env=empty_env,
                uid_provider=_no_uid,
                google_auth_loader=lambda _s: None,
            )
            mgr_empty._cached_token = "stale_mem"
            mgr_empty.get_token(force_refresh=True)
            self.assertEqual(empty_env, {"OAUTH2_TOKEN": "stay_untouched"})
            self.assertFalse(
                any(c.args[:2] == ("oauth2l", "reset") for c in runner2.calls))

        default_env = {
            "ANDROID_BUILD_TOKEN": "stale_ab",
            "BUGANIZER_TOKEN": "stale_bug",
            "OAUTH2_TOKEN": "stale_oauth",
            "UNRELATED": "keep_me",
        }

        def _reset_handler(argv: tuple[str, ...]) -> ProcessResult:
            if argv[:2] == ("oauth2l", "reset"):
                raise OSError("no oauth2l")
            return ProcessResult(args=argv, returncode=0, stdout="fresh_tok\n")

        reset_runner = _make_runner(_reset_handler)
        with tempfile.TemporaryDirectory() as tmp:
            _, roots = _make_unicode_roots(tmp,
                                           with_google_data=True,
                                           is_tty=False)
            mgr_def = OAuthTokenManager(
                env_vars=[
                    "ANDROID_BUILD_TOKEN", "BUGANIZER_TOKEN", "OAUTH2_TOKEN"
                ],
                runner=reset_runner,
                probe_roots=roots,
                env=default_env,
                platform_name="linux",
                uid_provider=_human_uid,
                google_auth_loader=lambda _s: None,
            )
            mgr_def._cached_token = "stale_cached"
            self.assertEqual(mgr_def.get_token(force_refresh=True), "fresh_tok")
            self.assertIn(("oauth2l", "reset"),
                          [c.args for c in reset_runner.calls])
            self.assertNotIn("ANDROID_BUILD_TOKEN", default_env)
            self.assertNotIn("BUGANIZER_TOKEN", default_env)
            self.assertEqual(default_env["OAUTH2_TOKEN"], "fresh_tok")
            self.assertEqual(default_env["UNRELATED"], "keep_me")

    def test_os_environ_dynamic_lookup_without_injected_env(self) -> None:
        with patch.dict(os.environ, {"BUGANIZER_TOKEN": "Bearer env_token_999"},
                        clear=False):
            manager = OAuthTokenManager()
            self.assertEqual(manager.get_token_from_env(), "env_token_999")
            manager.save_cached_token("Bearer cached_env_tok")
            self.assertEqual(os.environ.get("OAUTH2_TOKEN"), "cached_env_tok")

    def test_platform_name_derives_consistent_os_name(self) -> None:
        win_mgr = OAuthTokenManager(platform_name="win32")
        self.assertEqual(win_mgr._effective_os_name(), "nt")
        mac_mgr = OAuthTokenManager(platform_name="darwin")
        self.assertEqual(mac_mgr._effective_os_name(), "posix")
        explicit_mgr = OAuthTokenManager(platform_name="win32", os_name="posix")
        self.assertEqual(explicit_mgr._effective_os_name(), "posix")


class OAuthPrincipalAndSuppressionTest(unittest.TestCase):
    """Tests `core.actor_policy` delegation, TTY gating, and Windows SSO."""

    def test_ambiguous_principal_never_formats_none_email_or_runs_3lo(
        self,) -> None:
        for label, uid_fn, extra_env in (
            ("none_uid", _no_uid, {
                "USER": "corakwue",
                "LOGNAME": "corakwue"
            }),
            ("root_uid", _root_uid, {
                "USER": "root"
            }),
            ("system_uid", _system_uid, {
                "USER": "daemon"
            }),
            ("sudo_uid", _human_uid, {
                "SUDO_UID": "2000",
                "USER": "alice"
            }),
        ):
            with self.subTest(
                    label=label), tempfile.TemporaryDirectory() as tmp:
                _, roots = _make_unicode_roots(tmp,
                                               with_google_data=True,
                                               with_sso_bin=True,
                                               is_tty=True)
                runner = _make_runner()
                cb_calls: list[tuple[str, list[str]]] = []
                mgr = OAuthTokenManager(
                    runner=runner,
                    probe_roots=roots,
                    sso_fallback_provider=lambda email, scopes:
                    (cb_calls.append((email, scopes)) or "should_not_run"),
                    env=dict(extra_env),
                    platform_name="linux",
                    uid_provider=uid_fn,
                    uid_lookup=lambda _u: "alice",
                    google_auth_loader=lambda _s: None,
                )
                self.assertIsNone(mgr.fetch_oauth2l_token())
                self.assertEqual(cb_calls, [])
                self.assertEqual(runner.calls, [])

    def test_role_agent_runs_sso_but_suppresses_bare_3lo_and_ssh(self) -> None:
        for uid_fn, expected_email in (
            (_agent_uid, "groupagent-android-emulator@google.com"),
            (_corp_agent_uid, "corpagent-eng-emu@google.com"),
        ):
            with (
                    self.subTest(email=expected_email),
                    tempfile.TemporaryDirectory() as tmp,
            ):
                _, roots = _make_unicode_roots(tmp,
                                               with_google_data=True,
                                               with_sso_bin=True,
                                               is_tty=True)
                runner = _make_runner()
                mgr = OAuthTokenManager(
                    scopes=["devstorage.read_only", "", "   "],
                    runner=runner,
                    probe_roots=roots,
                    env={"GLINUX_HOST": "alice.c.googlers.com"},
                    platform_name="linux",
                    uid_provider=uid_fn,
                    google_auth_loader=lambda _s: None,
                )
                self.assertIsNone(mgr.fetch_oauth2l_token())
                cmds = [c.args for c in runner.calls]
                self.assertEqual(len(cmds), 3)
                self.assertEqual(cmds[0][1], expected_email)
                self.assertEqual(
                    cmds[1],
                    ("oauth2l", "header", "--sso", expected_email,
                     "devstorage.read_only"),
                )
                self.assertEqual(
                    cmds[2],
                    ("oauth2l", "fetch", "--sso", expected_email,
                     "devstorage.read_only"),
                )
                # Verify SSH suppressed when google_data_dir is absent on darwin.
                runner_mac = _make_runner()
                _, roots_no_gd = _make_unicode_roots(Path(tmp) /
                                                     "no_google_data",
                                                     is_tty=True)
                mgr_mac = OAuthTokenManager(
                    runner=runner_mac,
                    probe_roots=roots_no_gd,
                    env={"GLINUX_HOST": "alice.c.googlers.com"},
                    platform_name="darwin",
                    uid_provider=uid_fn,
                )
                self.assertIsNone(mgr_mac.fetch_oauth2l_token())
                self.assertEqual(runner_mac.calls, [])

    def test_headless_human_suppresses_bare_3lo_and_ssh(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, roots_headless = _make_unicode_roots(tmp, is_tty=False)
            runner = _make_runner()
            mgr = OAuthTokenManager(
                runner=runner,
                probe_roots=roots_headless,
                env={"GLINUX_HOST": "alice-box.c.googlers.com"},
                platform_name="linux",
                uid_provider=_human_uid,
            )
            self.assertIsNone(mgr.fetch_oauth2l_token())
            self.assertEqual(runner.calls, [])

            _, roots_tty = _make_unicode_roots(Path(tmp) / "tty", is_tty=True)
            mgr_tty = OAuthTokenManager(
                runner=runner,
                probe_roots=roots_tty,
                env={},
                platform_name="darwin",
                uid_provider=_human_uid,
            )
            self.assertIsNone(mgr_tty.fetch_oauth2l_token())
            cmds = [c.args for c in runner.calls]
            self.assertEqual(cmds[0][:2], ("oauth2l", "header"))
            self.assertEqual(cmds[1][:2], ("oauth2l", "fetch"))
            self.assertEqual(
                cmds[2][:7],
                ("ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=4", "--",
                 "alice.c.googlers.com"),
            )
            self.assertEqual(cmds[3][0], "ssh")

    def test_interactive_human_ssh_fallback_does_not_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, roots = _make_unicode_roots(tmp, is_tty=True)

            def _handler(argv: tuple[str, ...]) -> ProcessResult:
                if argv[0] == "ssh":
                    return ProcessResult(
                        args=argv,
                        returncode=0,
                        stdout="Bearer ssh_fetched_token\n",
                    )
                return ProcessResult(args=argv, returncode=1)

            env: dict[str, str] = {}
            mgr = OAuthTokenManager(
                runner=_make_runner(_handler),
                probe_roots=roots,
                env=env,
                platform_name="linux",
                uid_provider=_human_uid,
            )
            self.assertEqual(mgr.fetch_oauth2l_token(), "ssh_fetched_token")
            self.assertIsNone(mgr._cached_token)
            self.assertEqual(env, {})

    def test_windows_sso_cookie_username_localappdata_and_home_fallback(
        self,) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base, roots = _make_unicode_roots(tmp, is_tty=False)
            assert roots.sso_cookie_dir is not None
            cfg_dir = roots.sso_cookie_dir / "cookie-winuser.sso"
            cfg_dir.mkdir(parents=True)
            (cfg_dir / "git-authentication.config").write_text(
                "Authorization: Bearer expired_win_tok\n"
                "Authorization: Bearer fresh_win_tok\n",
                encoding="utf-8",
            )
            runner = _make_runner()
            # Only `platform_name="win32"` passed -> derives `os_name="nt"`.
            mgr = OAuthTokenManager(
                runner=runner,
                probe_roots=roots,
                env={"USERNAME": "winuser"},
                platform_name="win32",
                uid_provider=_no_uid,
            )
            mgr.evict_rejected_token("expired_win_tok")
            self.assertEqual(mgr.fetch_oauth2l_token(), "fresh_win_tok")
            self.assertIsNone(mgr._cached_token)

            # Fallback to LOCALAPPDATA when `probe_roots.sso_cookie_dir` is None.
            local_app = base / "local_appdata_测试_🚀_é"
            (local_app / "cookie-gpuser.sso").mkdir(parents=True)
            (local_app / "cookie-gpuser.sso" /
             "git-authentication.config").write_text(
                 "Authorization: Basic Z3A6cGFzcw==\n",
                 encoding="utf-8",
             )
            roots_no_cookie_dir = CredentialProbeRoots(
                oneplatform_sso_bin=base / "missing_sso",
                google_data_dir=base / "missing_gd",
                adc_credentials_path=base / "missing_adc.json",
                sso_cookie_dir=None,
                is_tty_probe=lambda: False,
            )
            mgr2 = OAuthTokenManager(
                runner=runner,
                probe_roots=roots_no_cookie_dir,
                env={"LOCALAPPDATA": str(local_app)},
                platform_name="win32",
                uid_provider=_no_uid,
                getuser_fn=lambda: "gpuser",
            )
            self.assertEqual(mgr2.fetch_oauth2l_token(), "Basic Z3A6cGFzcw==")

            # Fallback to `HOME/AppData/Local` when LOCALAPPDATA is absent.
            home_dir = base / "home_win_测试"
            fallback_dir = (home_dir / "AppData" / "Local" /
                            "cookie-homeuser.sso")
            fallback_dir.mkdir(parents=True)
            (fallback_dir / "git-authentication.config").write_text(
                "Authorization: Bearer home_local_tok\n",
                encoding="utf-8",
            )
            mgr3 = OAuthTokenManager(
                runner=runner,
                probe_roots=roots_no_cookie_dir,
                env={
                    "HOME": str(home_dir),
                    "USERNAME": "homeuser"
                },
                platform_name="win32",
                uid_provider=_no_uid,
            )
            self.assertEqual(mgr3.fetch_oauth2l_token(), "home_local_tok")

            # Returns None cleanly on non-Windows os_name override with no uid.
            mgr_no_user = OAuthTokenManager(
                runner=runner,
                probe_roots=roots_no_cookie_dir,
                env={"USERNAME": "ignored"},
                platform_name="win32",
                os_name="posix",
                uid_provider=_no_uid,
            )
            self.assertIsNone(mgr_no_user.fetch_oauth2l_token())

    def test_windows_interactive_tty_and_role_suppression(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base, roots_tty = _make_unicode_roots(tmp, is_tty=True)
            cb_calls: list[tuple[str, list[str]]] = []
            runner = _make_runner()
            mgr_tty = OAuthTokenManager(
                scopes=["buganizer"],
                runner=runner,
                probe_roots=roots_tty,
                sso_fallback_provider=lambda email, scopes: (cb_calls.append(
                    (email, scopes)) or None),
                env={"USERNAME": "Alice"},
                platform_name="win32",
                uid_provider=_no_uid,
            )
            self.assertIsNone(mgr_tty.fetch_oauth2l_token())
            self.assertEqual(
                cb_calls,
                [("alice@google.com",
                  ["https://www.googleapis.com/auth/buganizer"])],
            )
            cmds = [c.args for c in runner.calls]
            self.assertEqual(cmds[0], ("oauth2l", "header", "buganizer"))
            self.assertEqual(cmds[1], ("oauth2l", "fetch", "buganizer"))
            self.assertEqual(cmds[2][0], "ssh")
            self.assertEqual(cmds[2][6], "alice.c.googlers.com")

            # Role-agent USERNAME on interactive Windows remains suppressed.
            cb_role: list[str] = []
            runner_role = _make_runner()
            mgr_role = OAuthTokenManager(
                scopes=["buganizer"],
                runner=runner_role,
                probe_roots=roots_tty,
                sso_fallback_provider=lambda email, _s: cb_role.append(email),
                env={"USERNAME": "groupagent-bot"},
                platform_name="win32",
                uid_provider=_no_uid,
            )
            self.assertIsNone(mgr_role.fetch_oauth2l_token())
            self.assertEqual(cb_role, [])
            self.assertEqual(runner_role.calls, [])

            # Windows display username with spaces allows bare oauth2l only.
            cb_space: list[str] = []
            runner_space = _make_runner()
            mgr_space = OAuthTokenManager(
                scopes=["buganizer"],
                runner=runner_space,
                probe_roots=roots_tty,
                sso_fallback_provider=lambda email, _s: cb_space.append(email),
                env={"USERNAME": "John Doe"},
                platform_name="win32",
                uid_provider=_no_uid,
            )
            self.assertIsNone(mgr_space.fetch_oauth2l_token())
            self.assertEqual(cb_space, [])
            self.assertEqual(
                [c.args for c in runner_space.calls],
                [
                    ("oauth2l", "header", "buganizer"),
                    ("oauth2l", "fetch", "buganizer"),
                ],
            )

            # Headless Windows (is_tty=False) suppresses SSO/oauth2l/SSH.
            _, roots_headless = _make_unicode_roots(Path(tmp) / "headless",
                                                    is_tty=False)
            cb_headless: list[str] = []
            runner_headless = _make_runner()
            mgr_headless = OAuthTokenManager(
                scopes=["buganizer"],
                runner=runner_headless,
                probe_roots=roots_headless,
                sso_fallback_provider=lambda email, _s: cb_headless.append(email
                                                                          ),
                env={"USERNAME": "alice"},
                platform_name="win32",
                uid_provider=_no_uid,
            )
            self.assertIsNone(mgr_headless.fetch_oauth2l_token())
            self.assertEqual(cb_headless, [])
            self.assertEqual(runner_headless.calls, [])


class OAuthPriorityAndProviderTest(unittest.TestCase):
    """Tests SSO-vs-ADC prioritization and all provider sub-sources."""

    def test_devstorage_prioritizes_sso_before_adc_independently_of_google_data(
        self,) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base, _ = _make_unicode_roots(tmp, is_tty=False)
            sso_path = base / "custom_oneplatform_测试_🚀_é" / "sso"
            sso_path.parent.mkdir(parents=True)
            sso_path.write_text("#!/bin/sh\n", encoding="utf-8")
            alt_sso = base / "alt_sso_bin"
            alt_sso.write_text("#!/bin/sh\n", encoding="utf-8")
            roots = CredentialProbeRoots(
                oneplatform_sso_bin=sso_path,
                google_data_dir=base / "absent_google_data",
                adc_credentials_path=base / "absent_adc.json",
                allow_env_credential_paths=False,
                is_tty_probe=lambda: False,
            )
            events: list[str] = []

            def _handler(argv: tuple[str, ...]) -> ProcessResult:
                events.append(argv[0])
                if argv[0] == str(sso_path):
                    return ProcessResult(args=argv,
                                         returncode=0,
                                         stdout="sso_bin_tok\n")
                if argv[0] == str(alt_sso):
                    return ProcessResult(args=argv,
                                         returncode=0,
                                         stdout="alt_sso_tok\n")
                if argv[0] == "gcloud":
                    return ProcessResult(args=argv,
                                         returncode=0,
                                         stdout="gcloud_tok\n")
                return ProcessResult(args=argv, returncode=1)

            def _adc_loader(_scopes: list[str]) -> str | None:
                events.append("google.auth")
                return "gauth_tok"

            runner = _make_runner(_handler)
            env: dict[str, str] = {"OAUTH2_TOKEN": "keep_other"}
            mgr = OAuthTokenManager(
                scopes=["https://www.googleapis.com/auth/devstorage.read_only"],
                env_vars=["AEMU_GCS_OAUTH_TOKEN"],
                runner=runner,
                probe_roots=roots,
                sso_fallback_provider=alt_sso,
                env=env,
                platform_name="linux",
                uid_provider=_agent_uid,
                google_auth_loader=_adc_loader,
            )
            self.assertEqual(
                list(mgr.iter_candidate_tokens()),
                ["sso_bin_tok", "alt_sso_tok", "gauth_tok", "gcloud_tok"],
            )
            self.assertEqual(
                events,
                [str(sso_path),
                 str(alt_sso), "google.auth", "gcloud"],
            )
            self.assertIsNone(mgr._cached_token)
            self.assertEqual(env, {"OAUTH2_TOKEN": "keep_other"})

            # Duplicate path equal to `oneplatform_sso_bin` executes only once.
            events.clear()
            mgr_dup = OAuthTokenManager(
                scopes=["devstorage.read_only"],
                runner=runner,
                probe_roots=roots,
                sso_fallback_provider=sso_path,
                env={},
                platform_name="linux",
                uid_provider=_agent_uid,
                google_auth_loader=lambda _s: None,
            )
            self.assertEqual(list(mgr_dup.iter_candidate_tokens()),
                             ["sso_bin_tok", "gcloud_tok"])
            self.assertEqual(events.count(str(sso_path)), 1)

    def test_internal_scope_prioritizes_sso_providers_without_google_data(
        self,) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base, roots = _make_unicode_roots(tmp,
                                              with_sso_bin=True,
                                              is_tty=False)
            # 1. Callable `sso_fallback_provider` for internal scope runs first.
            cb_order: list[str] = []

            def _cb(email: str, scopes: list[str]) -> str | None:
                cb_order.append(f"cb:{email}")
                self.assertEqual(
                    scopes,
                    ["https://www.googleapis.com/auth/androidbuild.internal"],
                )
                return "Bearer cb_sso_tok"

            roots_no_bin = CredentialProbeRoots(
                oneplatform_sso_bin=base / "missing_sso",
                google_data_dir=base / "missing_gd",
                adc_credentials_path=base / "missing_adc.json",
                allow_env_credential_paths=False,
                is_tty_probe=lambda: False,
            )
            mgr_cb = OAuthTokenManager(
                scopes=["androidbuild.internal"],
                runner=_make_runner(),
                probe_roots=roots_no_bin,
                sso_fallback_provider=_cb,
                env={},
                platform_name="linux",
                uid_provider=_human_uid,
                google_auth_loader=lambda _s: cb_order.append("gauth") or "g",
            )
            self.assertEqual(mgr_cb.acquire_token(), "cb_sso_tok")
            self.assertEqual(cb_order, ["cb:alice@google.com"])

            # 2. `oneplatform_sso_bin` runs ahead of ADC on internal scope.
            bin_order: list[str] = []
            roots_bin_only = CredentialProbeRoots(
                oneplatform_sso_bin=roots.oneplatform_sso_bin,
                google_data_dir=base / "missing_gd",
                adc_credentials_path=base / "missing_adc.json",
                allow_env_credential_paths=False,
                is_tty_probe=lambda: False,
            )
            mgr_bin = OAuthTokenManager(
                scopes=["buganizer"],
                runner=_make_runner(lambda argv: (
                    bin_order.append("sso_bin"),
                    ProcessResult(args=argv, returncode=0, stdout="sso_ok\n"),
                )[1]),
                probe_roots=roots_bin_only,
                env={},
                platform_name="linux",
                uid_provider=_human_uid,
                google_auth_loader=lambda _s: bin_order.append("gauth") or "g",
            )
            self.assertEqual(mgr_bin.acquire_token(), "sso_ok")
            self.assertEqual(bin_order, ["sso_bin"])

            # 3. Path-like `sso_fallback_provider` ahead of ADC on internal scope.
            alt_sso = base / "alt_sso"
            alt_sso.write_text("#!/bin/sh\n", encoding="utf-8")
            alt_order: list[str] = []
            mgr_alt = OAuthTokenManager(
                scopes=["buganizer"],
                runner=_make_runner(lambda argv: (
                    alt_order.append("alt_sso"),
                    ProcessResult(args=argv, returncode=0, stdout="alt_ok\n"),
                )[1]),
                probe_roots=roots_no_bin,
                sso_fallback_provider=alt_sso,
                env={},
                platform_name="linux",
                uid_provider=_human_uid,
                google_auth_loader=lambda _s: alt_order.append("gauth") or "g",
            )
            self.assertEqual(mgr_alt.acquire_token(), "alt_ok")
            self.assertEqual(alt_order, ["alt_sso"])

    def test_public_and_gerrit_scopes_stay_adc_first_even_with_oneplatform_sso(
        self,) -> None:
        for scope_list in (
            ["https://www.googleapis.com/auth/cloud-platform"],
            ["https://www.googleapis.com/auth/gerritcodereview"],
            [],
        ):
            with (
                    self.subTest(scopes=scope_list),
                    tempfile.TemporaryDirectory() as tmp,
            ):
                _, roots = _make_unicode_roots(tmp,
                                               with_google_data=True,
                                               with_sso_bin=True,
                                               is_tty=True)
                order: list[str] = []

                def _gauth(_scopes: list[str]) -> str | None:
                    order.append("gauth")
                    return "adc_tok"

                def _handler(argv: tuple[str, ...]) -> ProcessResult:
                    order.append(argv[0])
                    return ProcessResult(args=argv,
                                         returncode=0,
                                         stdout="sso_tok\n")

                mgr = OAuthTokenManager(
                    scopes=scope_list,
                    runner=_make_runner(_handler),
                    probe_roots=roots,
                    env={},
                    platform_name="linux",
                    uid_provider=_human_uid,
                    google_auth_loader=_gauth,
                )
                self.assertEqual(mgr.acquire_token(), "adc_tok")
                self.assertEqual(order, ["gauth"])

    def test_internal_scope_with_google_data_no_double_fetch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, roots = _make_unicode_roots(tmp,
                                           with_google_data=True,
                                           is_tty=False)
            runner = _make_runner()
            mgr = OAuthTokenManager(
                runner=runner,
                probe_roots=roots,
                env={},
                platform_name="linux",
                uid_provider=_human_uid,
                google_auth_loader=lambda _s: None,
            )
            self.assertIsNone(mgr.acquire_token())
            self.assertEqual(
                [c.args for c in runner.calls],
                [
                    ("oauth2l", "header", "--sso", "alice@google.com",
                     *OAuthTokenManager.DEFAULT_SCOPES),
                    ("oauth2l", "fetch", "--sso", "alice@google.com",
                     *OAuthTokenManager.DEFAULT_SCOPES),
                    ("gcloud", "auth", "application-default",
                     "print-access-token"),
                ],
            )

    def test_default_google_auth_lazy_import_and_hermetic_isolation(
        self,) -> None:
        seen_default_scopes: list[list[str]] = []
        seen_file_calls: list[tuple[str, list[str]]] = []

        class _FakeCreds:

            def __init__(self, tok: str | None) -> None:
                self.token = tok

            def refresh(self, _req: object) -> None:
                return None

        active_tok: list[str | None] = ["real_gauth_module_tok"]

        def _fake_default(scopes=None):
            seen_default_scopes.append(list(scopes or []))
            return (_FakeCreds(active_tok[0]), "proj")

        def _fake_load_from_file(filename, scopes=None):
            seen_file_calls.append((filename, list(scopes or [])))
            return (_FakeCreds("from_adc_file_tok"), "proj")

        google_pkg = types.ModuleType("google")
        auth_mod = types.ModuleType("google.auth")
        auth_mod.default = _fake_default  # type: ignore[attr-defined]
        auth_mod.load_credentials_from_file = _fake_load_from_file  # type: ignore[attr-defined]
        transport_pkg = types.ModuleType("google.auth.transport")
        requests_mod = types.ModuleType("google.auth.transport.requests")
        requests_mod.Request = lambda: object()  # type: ignore[attr-defined]
        google_pkg.auth = auth_mod  # type: ignore[attr-defined]
        auth_mod.transport = transport_pkg  # type: ignore[attr-defined]
        transport_pkg.requests = requests_mod  # type: ignore[attr-defined]
        with patch.dict(
                sys.modules,
            {
                "google": google_pkg,
                "google.auth": auth_mod,
                "google.auth.transport": transport_pkg,
                "google.auth.transport.requests": requests_mod,
            },
        ), tempfile.TemporaryDirectory() as tmp:
            runner = _make_runner()
            empty_home = Path(tmp) / "empty_home"
            empty_home.mkdir()
            iso_env = {
                "HOME": str(empty_home),
                "USERPROFILE": str(empty_home),
            }
            target_scopes = [
                "  https://www.googleapis.com/auth/buganizer  ", ""
            ]
            # Default `probe_roots` + `env=None` calls `google.auth.default`
            # with normalized scopes.
            default_roots = CredentialProbeRoots(is_tty_probe=lambda: False)
            with patch.dict(os.environ, iso_env, clear=True):
                mgr_default = OAuthTokenManager(
                    scopes=target_scopes,
                    env_vars=[],
                    runner=runner,
                    probe_roots=default_roots,
                    uid_provider=_no_uid,
                )
                self.assertEqual(mgr_default.fetch_adc_token(),
                                 "real_gauth_module_tok")
                self.assertEqual(
                    seen_default_scopes,
                    [["https://www.googleapis.com/auth/buganizer"]],
                )
                self.assertEqual(seen_file_calls, [])
                self.assertIsNone(mgr_default._cached_token)

                active_tok[0] = None
                self.assertIsNone(mgr_default.fetch_adc_token())

            # Isolated `adc_credentials_path` (missing),
            # `allow_env_credential_paths=False`, or explicit `env` NEVER
            # calls `google.auth.default()` and stays hermetic wrt host HOME.
            seen_default_scopes.clear()
            _, roots = _make_unicode_roots(tmp, is_tty=False)
            env_gac = Path(tmp) / "env_gac.json"
            env_gac.write_text("{}", encoding="utf-8")
            for label, pr, injected_env, host_env in (
                ("adc_path_missing", roots, None, iso_env),
                ("allow_env_false",
                 CredentialProbeRoots(allow_env_credential_paths=False,
                                      is_tty_probe=lambda: False), None,
                 {
                     **iso_env,
                     "GOOGLE_APPLICATION_CREDENTIALS": str(env_gac),
                 }),
                ("explicit_env", default_roots, iso_env, {
                    **iso_env,
                    "GOOGLE_APPLICATION_CREDENTIALS": str(env_gac),
                }),
            ):
                with (
                        self.subTest(case=label),
                        patch.dict(os.environ, host_env, clear=True),
                ):
                    mgr_iso = OAuthTokenManager(
                        scopes=target_scopes,
                        env_vars=[],
                        runner=runner,
                        probe_roots=pr,
                        env=injected_env,
                        uid_provider=_no_uid,
                    )
                    self.assertIsNone(mgr_iso.fetch_adc_token())
                    self.assertEqual(seen_default_scopes, [])
                    self.assertEqual(seen_file_calls, [])

            # Existing `adc_credentials_path` uses `load_credentials_from_file`.
            assert roots.adc_credentials_path is not None
            roots.adc_credentials_path.parent.mkdir(parents=True)
            roots.adc_credentials_path.write_text("{}", encoding="utf-8")
            mgr_file = OAuthTokenManager(
                scopes=target_scopes,
                env_vars=[],
                runner=runner,
                probe_roots=roots,
                env={},
                uid_provider=_no_uid,
            )
            self.assertEqual(mgr_file.fetch_adc_token(), "from_adc_file_tok")
            self.assertEqual(seen_default_scopes, [])
            self.assertEqual(
                seen_file_calls,
                [(str(roots.adc_credentials_path),
                  ["https://www.googleapis.com/auth/buganizer"])],
            )

    def test_exceptions_in_subsources_do_not_crash_iteration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base, roots = _make_unicode_roots(tmp,
                                              with_google_data=True,
                                              with_sso_bin=True,
                                              is_tty=True)
            alt_sso = base / "alt_sso"
            alt_sso.write_text("#!/bin/sh\n", encoding="utf-8")

            def _boom_runner(argv: tuple[str, ...]) -> ProcessResult:
                if argv[0] == "gcloud":
                    return ProcessResult(args=argv,
                                         returncode=0,
                                         stdout="recovered_gcloud_tok\n")
                raise RuntimeError(f"boom:{argv[0]}")

            mgr_path = OAuthTokenManager(
                scopes=["devstorage.read_only"],
                runner=_make_runner(_boom_runner),
                probe_roots=roots,
                sso_fallback_provider=alt_sso,
                env={},
                platform_name="linux",
                uid_provider=_human_uid,
                google_auth_loader=_raiser(RuntimeError("no gauth")),
            )
            self.assertEqual(list(mgr_path.iter_candidate_tokens()),
                             ["recovered_gcloud_tok"])

            urlopen_calls: list[object] = []

            def _no_http(req: object, **_kw: object) -> object:
                urlopen_calls.append(req)
                raise AssertionError("unexpected urlopen")

            mgr_cb = OAuthTokenManager(
                scopes=["devstorage.read_only"],
                runner=_make_runner(_raiser(
                    OSError("exec"))),  # type: ignore[arg-type]
                probe_roots=CredentialProbeRoots(
                    oneplatform_sso_bin=base / "missing",
                    google_data_dir=base / "missing_gd",
                    adc_credentials_path=base / "missing_adc.json",
                    allow_env_credential_paths=False,
                    is_tty_probe=lambda: True,
                ),
                sso_fallback_provider=_raiser(RuntimeError("cb boom")),
                env={},
                platform_name="darwin",
                uid_provider=_human_uid,
                google_auth_loader=lambda _s: None,
                urlopen=_no_http,
            )
            self.assertEqual(list(mgr_cb.iter_candidate_tokens()), [])
            self.assertEqual(urlopen_calls, [])

            # AssertionError inside provider callbacks propagates untouched.
            mgr_assert = OAuthTokenManager(
                scopes=["buganizer"],
                runner=_make_runner(),
                probe_roots=CredentialProbeRoots(
                    oneplatform_sso_bin=base / "missing",
                    google_data_dir=base / "missing_gd",
                    adc_credentials_path=base / "missing_adc.json",
                    allow_env_credential_paths=False,
                    is_tty_probe=lambda: False,
                ),
                sso_fallback_provider=_raiser(AssertionError("bad cb")),
                env={},
                uid_provider=_human_uid,
                google_auth_loader=lambda _s: None,
            )
            with self.assertRaises(AssertionError):
                mgr_assert.fetch_oauth2l_token()

            mgr_gauth_assert = OAuthTokenManager(
                runner=_make_runner(),
                probe_roots=roots,
                env={},
                uid_provider=_no_uid,
                google_auth_loader=_raiser(AssertionError("bad gauth")),
            )
            with self.assertRaises(AssertionError):
                mgr_gauth_assert.fetch_adc_token()

            # `gen.throw()` after yielding MUST propagate, never swallowed.
            seen_loader_scopes: list[list[str]] = []

            def _scoped_loader(scopes: list[str]) -> str | None:
                seen_loader_scopes.append(scopes)
                return "Bearer yielded_adc_tok"

            mgr_throw = OAuthTokenManager(
                scopes=["  buganizer ", ""],
                runner=_make_runner(),
                probe_roots=roots,
                env={},
                uid_provider=_no_uid,
                google_auth_loader=_scoped_loader,
            )
            adc_gen = mgr_throw._iter_adc_tokens()
            self.assertEqual(next(adc_gen), "yielded_adc_tok")
            self.assertEqual(seen_loader_scopes, [["buganizer"]])
            with self.assertRaisesRegex(RuntimeError, "caller abort"):
                adc_gen.throw(RuntimeError("caller abort"))

            sso_ctx = OAuthProbeContext(
                runner=_make_runner(),
                scopes=("buganizer",),
                probe_roots=CredentialProbeRoots(
                    oneplatform_sso_bin=base / "missing",
                    google_data_dir=base / "missing_gd",
                    adc_credentials_path=base / "missing_adc.json",
                    allow_env_credential_paths=False,
                    is_tty_probe=lambda: False,
                ),
                resolution=PrincipalResolution(
                    uid=2000,
                    kernel_username="alice",
                    classification=HostUidClassification.
                    VERIFIED_UNPRIVILEGED_HUMAN,
                ),
                env={},
                platform_name="linux",
                os_name="posix",
                google_data_exists=False,
                is_tty=False,
                sso_fallback_provider=lambda _e, _s: "Bearer yielded_sso_tok",
                getuser_fn=lambda: "alice",
            )
            sso_gen = iter_sso_provider_tokens(sso_ctx)
            self.assertEqual(next(sso_gen), "yielded_sso_tok")
            with self.assertRaisesRegex(RuntimeError, "sso caller abort"):
                sso_gen.throw(RuntimeError("sso caller abort"))

    def test_missing_path_sso_fallback_provider_is_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            mgr = OAuthTokenManager(
                scopes=["buganizer"],
                runner=_make_runner(),
                probe_roots=CredentialProbeRoots(
                    oneplatform_sso_bin=base / "missing",
                    google_data_dir=base / "missing_gd",
                    adc_credentials_path=base / "missing_adc.json",
                    allow_env_credential_paths=False,
                    is_tty_probe=lambda: False,
                ),
                sso_fallback_provider=str(base / "does_not_exist"),
                env={},
                platform_name="linux",
                uid_provider=_human_uid,
                google_auth_loader=lambda _s: None,
            )
            self.assertIsNone(mgr.fetch_oauth2l_token())
            self.assertIsNone(mgr.acquire_token())

    def test_fetch_adc_advances_across_all_three_subsources(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, roots = _make_unicode_roots(tmp, is_tty=False)
            assert roots.adc_credentials_path is not None
            roots.adc_credentials_path.parent.mkdir(parents=True)
            roots.adc_credentials_path.write_text(
                json.dumps({
                    "type": "authorized_user",
                    "client_id": "cid",
                    "client_secret": "sec",
                    "refresh_token": "rt",
                }),
                encoding="utf-8",
            )
            runner = _make_runner(lambda argv: ProcessResult(
                args=argv,
                returncode=0,
                stdout="warning line\ngcloud_tok_3\n",
            ))
            mgr = OAuthTokenManager(
                runner=runner,
                probe_roots=roots,
                env={},
                uid_provider=_no_uid,
                google_auth_loader=lambda _s: "gauth_tok_1",
                urlopen=lambda *_a, **_k: _FakeHttpResponse(
                    json.dumps({
                        "access_token": "adc_file_tok_2"
                    }).encode("utf-8")),
            )
            self.assertEqual(mgr.fetch_adc_token(), "gauth_tok_1")
            self.assertEqual(
                mgr.fetch_adc_token(rejected={"Bearer gauth_tok_1"}),
                "adc_file_tok_2",
            )
            self.assertEqual(
                mgr.fetch_adc_token(rejected={"gauth_tok_1", "adc_file_tok_2"}),
                "gcloud_tok_3",
            )
            self.assertIsNone(
                mgr.fetch_adc_token(
                    rejected={"gauth_tok_1", "adc_file_tok_2", "gcloud_tok_3"}))
            self.assertIsNone(mgr._cached_token)


class OAuthRejectionAndCandidateIterationTest(unittest.TestCase):
    """Tests `_rejected_tokens`, `evict_rejected_token`, and candidate iterator."""

    def test_evict_rejected_token_and_end_to_end_http_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, roots = _make_unicode_roots(tmp,
                                           with_google_data=True,
                                           with_sso_bin=True,
                                           is_tty=False)
            assert roots.oneplatform_sso_bin is not None
            shared_env = {
                "AEMU_GCS_OAUTH_TOKEN": "Bearer env_expired_1",
                "OAUTH2_TOKEN": "host_shared_untouched",
            }

            def _handler(argv: tuple[str, ...]) -> ProcessResult:
                if argv[0] == str(roots.oneplatform_sso_bin):
                    return ProcessResult(args=argv,
                                         returncode=0,
                                         stdout="env_expired_1\n")
                if argv[:2] == ("oauth2l", "header"):
                    return ProcessResult(
                        args=argv,
                        returncode=0,
                        stdout="Authorization: Bearer o2_403\n",
                    )
                if argv[:2] == ("oauth2l", "fetch"):
                    return ProcessResult(args=argv,
                                         returncode=0,
                                         stdout="o2_valid_winner\n")
                return ProcessResult(args=argv, returncode=1)

            mgr = OAuthTokenManager(
                scopes=["https://www.googleapis.com/auth/devstorage.read_only"],
                env_vars=["AEMU_GCS_OAUTH_TOKEN"],
                runner=_make_runner(_handler),
                probe_roots=roots,
                sso_fallback_provider=lambda _e, _s: "cb_expired_2",
                env=shared_env,
                platform_name="linux",
                uid_provider=_agent_uid,
                google_auth_loader=lambda _s: None,
            )
            attempted: list[str] = []
            accepted: str | None = None
            for cand in mgr.iter_candidate_tokens():
                attempted.append(cand)
                if cand != "o2_valid_winner":
                    self.assertTrue(mgr.evict_rejected_token(cand))
                    self.assertEqual(shared_env["AEMU_GCS_OAUTH_TOKEN"],
                                     "Bearer env_expired_1")
                    self.assertEqual(shared_env["OAUTH2_TOKEN"],
                                     "host_shared_untouched")
                else:
                    mgr.save_cached_token(cand)
                    accepted = cand
                    break

            self.assertEqual(
                attempted,
                ["env_expired_1", "cb_expired_2", "o2_403", "o2_valid_winner"],
            )
            self.assertEqual(accepted, "o2_valid_winner")
            self.assertEqual(shared_env["AEMU_GCS_OAUTH_TOKEN"],
                             "o2_valid_winner")
            self.assertEqual(shared_env["OAUTH2_TOKEN"],
                             "host_shared_untouched")
            self.assertEqual(mgr.acquire_token(), "o2_valid_winner")
            self.assertFalse(mgr.evict_rejected_token(None))
            self.assertFalse(mgr.evict_rejected_token("Error: bad"))

    def test_acquire_and_env_skip_evicted_tokens(self) -> None:
        env = {
            "FIRST_TOK": "expired_a",
            "SECOND_TOK": "valid_b",
            "OAUTH2_TOKEN": "untouched_c",
        }
        with tempfile.TemporaryDirectory() as tmp:
            _, roots = _make_unicode_roots(tmp, is_tty=False)
            mgr = OAuthTokenManager(
                env_vars=["FIRST_TOK", "SECOND_TOK"],
                runner=_make_runner(),
                probe_roots=roots,
                env=env,
                uid_provider=_no_uid,
                google_auth_loader=lambda _s: None,
            )
            self.assertEqual(mgr.acquire_token("Bearer explicit_u"),
                             "explicit_u")
            self.assertIsNone(mgr._cached_token)
            mgr.evict_rejected_token("explicit_u")
            self.assertEqual(mgr.acquire_token("explicit_u"), "expired_a")
            mgr.evict_rejected_token("expired_a")
            self.assertEqual(env["FIRST_TOK"], "expired_a")
            self.assertEqual(mgr.get_token_from_env(), "valid_b")
            self.assertEqual(mgr.acquire_token(), "valid_b")
            mgr._cached_token = "expired_a"
            self.assertEqual(mgr.acquire_token(), "valid_b")
            mgr._cached_token = "good_mem"
            self.assertEqual(mgr.acquire_token(), "good_mem")
            cands = list(
                mgr.iter_candidate_tokens(
                    rejected={"Bearer good_mem"},
                    user_token="good_mem",
                ))
            self.assertEqual(cands, ["valid_b"])
            self.assertNotIn("good_mem", mgr.rejected_tokens)
            mgr._cached_token = "valid_b"
            self.assertEqual(
                list(mgr.iter_candidate_tokens(user_token="valid_b")),
                ["valid_b"],
            )
            self.assertEqual(env["OAUTH2_TOKEN"], "untouched_c")

    def test_private_iter_unvalidated_tokens_deduplicates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, roots = _make_unicode_roots(tmp,
                                           with_google_data=True,
                                           with_sso_bin=True,
                                           is_tty=False)
            runner = _make_runner(lambda argv: ProcessResult(
                args=argv, returncode=0, stdout="same_tok\n"))
            mgr = OAuthTokenManager(
                scopes=["devstorage.read_only"],
                runner=runner,
                probe_roots=roots,
                sso_fallback_provider=lambda _e, _s: "same_tok",
                env={},
                platform_name="linux",
                uid_provider=_human_uid,
                google_auth_loader=lambda _s: "same_tok",
            )
            self.assertEqual(list(mgr._iter_unvalidated_tokens()), ["same_tok"])
            self.assertEqual(
                list(mgr._iter_unvalidated_tokens(rejected={"same_tok"})),
                [],
            )


if __name__ == "__main__":
    unittest.main()

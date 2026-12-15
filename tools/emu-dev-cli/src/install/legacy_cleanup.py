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
"""SHA-256-verified cleanup of legacy workspace root agent files."""

from __future__ import annotations

import hashlib
import logging
import os
from pathlib import Path
import platform
import stat

logger = logging.getLogger(__name__)

_KNOWN_LEGACY_SHA256_HASHES: frozenset[str] = frozenset({
    "039593b114eb6962b9b2d2dcea8c2797479a86a83f9356dd93e2e92f6bc198fe",
    "0b6547a9bbeb8cef9e1ec35ba992a7d96cc52e4894686249b736e30f5ff94af8",
    "0dbf13a0a4e699dd2c3038d5a95b7c02dcc83cf6d8ce5d59b13cfec867a0e126",
    "0fbf5df48812d3ca053373ed2e5a6de331dbe13f2127e3df62d6435352ca6b2e",
    "12e1624b7918053de4b153e778ee9c853aadbeacc9f463e219dfc3a845f76f76",
    "15a41f4a7fdce422329296a7873013e27024da78f6299eeb4ca38b1da10a5bc6",
    "15cf3e1e44fcaa44209c2a90afa51ed580514a1cbc935a96be5c2fa1fa2676a1",
    "1c51afab08a1ac17ec57dea683b015fdb746be80d43aa9626cbe14e632acd6ee",
    "1cd0f2e6d12b56b5e127370a14af6b5bb3c1a45b3d616c72c242137b823279f7",
    "1dbf30ea81c68b9a12208e31122c9c4aa7095d4d71fcc45f4eb72fefe0f6b716",
    "1dd4de98152f7a0aab832b5d5b625c45e91fc9b5f87756a8ea44df3582af5b1d",
    "202ff5c44e3e6fb19195cfb8ca465e2e946500eb5c1c0b259be023baa212e0e6",
    "20d8c62ad7f5bda40327fecf83e592085e4e41f183b171461b6b9b1e6ecee0fe",
    "21bff47c5126e22c2b522e917112db009c89c1ac00a2d2eceda0feb86b5e6401",
    "248339b6c15e3cbd2d1c3380680a4dd68cd0c5fd3d2056717dfea2b544164fce",
    "24fb586ca1f588f6029c0b11bd518e4321b9ec26d634a5edbe7119f8bb8a112f",
    "2ba6741a68bb0c0a3e29223053643820a9c14e697c9dfa201a4974d197fd0107",
    "2c05b575cb74a29ec59ec9339022ed19864ea4f1ea3f184f3799785813231f96",
    "2cde50002a6440b0317397c11675f0918762474791c88e055609894c3e523083",
    "2d136db98473b4803be8193ee6b82c2956cdda6ff391271267a62483b468e025",
    "2f595493a8031e27268a605ba54dd0532f7a0afd04e5e7395235c20470f112e2",
    "318c5a97b1053b5cebd8f6da1b346ecb200ca901fa219d27e16b6f740168dc2d",
    "3277a0f27bc5def8d77fee64f13cf33a4b1bdcfe1729e345547cd99249b732df",
    "32c7bbc8697bc99ebd5adb3758dd2bec8fd2ca84d488b3294cb6c97b558c9f26",
    "32f2b5d4d7e55b34bc92deb7aeb20a53ed1a806b5b54b6c2d23846e9876c7db8",
    "37f6ed4686431f8bb1d00f8acd1210f0e29965244d95442d314c0535d260a854",
    "3c73618f53b51532d9affc9a6979ea3934168236bc5fda83f49661cc097c18ab",
    "3f4b3a3942eaaafdd713f9b5f0bc5fc61fa6ba4cedd5bf1e7afa166e6748a30e",
    "3ff75febf9a9b7954a60b6b28603c6226256261b102a58edb827b595aa6b0df3",
    "43f961e2cec9b63b8f915c704dc878b5384ba533980efaf0ac99d648fc3f8c59",
    "4b2f010935d4106920b554d635368fbb5efa1ce918cf43f1b6e53a0ed00d9215",
    "50788dfba17bcff36bba1c37463e301e39086ec007cbc1a68960c436cd7e041d",
    "52c77970fb55bbb0cbabe2a80bed24d2e624cdce6f35d95626150c424600097b",
    "539fc2d8971bbeac1fc6303159c3b7c3f0b99920b15224f68530a4d923ff31bd",
    "53bd531fc023d012bab2896cec0f5a7cc196ded310c56fdbcd2a7268957dc9e5",
    "5618f45145a44fa57d322648be4d2b92ec405e936388b325e717ca156520e1c9",
    "56e8ac6b17c76b564c4fbfccd55fbd10b3118b79a2eda9d3c60a9ee97d90c381",
    "5792725e99ad6c6e0652615203f4359dbf181277a42c82ecdb47351bd13fa058",
    "591e7d66c6eef15b51453799f6cd58433d1508a09f50482c4d2697a19419732a",
    "5d9113acdc30548907d25c7d61e0bf20f9370b6b5720c6d70c05fd0f2597e411",
    "6236d508072c073a51bf0b718b95dfa08d4442af0f33721be673331391cffefd",
    "62638355d74a7b915c8dc2f06e5173beb0d977691949aadb1a4c0fcdec278eb1",
    "64ad7818dd26b4bb6ff7d5e2d0a87d28a1faf43c9d9e99d21da0926a2139d924",
    "65a92a8af497a3403ae85cf8235e953408b6b8386ed85193d8fb0cd29a4c7147",
    "67477f224f70106b28aadb6492961f3fb82ebb066f44852f2e871d31edfe819c",
    "681cd44763e4e1ca0f72422d1371f78088f0f5caad24f19da9dcd96d7abfda6a",
    "6d1576fddce043bf07dcdc3b8155f1b532a048e519883136eba53d71df09964d",
    "70ccf7cfa34cf53d02add54cd50290310222e30a8aefc7c58b30abeb7acb858f",
    "757f98c4698b2b9416e82cda5777e7f49202d24e86bcc1d4a5ee9e116453bd8c",
    "76db67f2080b57e2f3a3d9412a4f55dff8952c3e0507e7bf2c104a9830c63da9",
    "7785817c66eed44d0b8e655cdf190ba9d289c449f543cd2c33391337e9e99d2a",
    "780dbb42cd5ee9f46937639e35f6c524ecebbdaffe31f48f0b5a0d9f0587d519",
    "7849de938355ee41a8be91fbc175d2d2756a1a3dedb4ba21363bdddd3ad43f91",
    "7b3be37bf646d5303a8ba9469cced548205a6d4ec4b6158e856998c0ae60fe1f",
    "7f55a8569b26f5580c2631526506b94cc84daabca17f7531bb38df69d7a657b2",
    "7fdd8cbf9cd6b92fceda253376b22287c2ecb320729bc87cb309c53b8df0485e",
    "839626d138cc6809464dff4d34a2c781b685c6c11d442515507e4ab50afd2e21",
    "8469566f00962c476a664406e34b61e3c412b271a13d6b97564e27527e20037c",
    "881242b7315aa98df03351c414c4e57a72c8b7423a1e43aa3b309daaf896c6f4",
    "8aab0d21a8943a9c60da1a6eff3b24ddeaa7a20e1b1b9a29ec82169737e00bcb",
    "8fdbc9d65663d0b1181207dcef4d1a65f7599324f354892dd98dd9c3de530875",
    "93b812adffee7208434232067e5f356f11e81dd51b8e9ca7b766ca6fccb9c0b7",
    "9af3a0aa3411f0b6b9a9f68297c8fc561fef83de452ff20ae212c8047ceda19c",
    "9ce85443081414ae19a79fa45492d399f0e9eb2a9aad8e008bdd7ee0026565c3",
    "a13680de14cfc773d3d28b32ade72403bf872168438aa0e320d5d62b3be08829",
    "a4c07951003923a492060d324ed76fb2bf756748b8cb90c2b3f0cb3ae5fbf3d9",
    "a59ebe1ddcd106ed2b35dc013baa00dc6dd12ecc96e768aedd00e70956ba6403",
    "a9fe1dde15c5528652c1158c632fac015461ed95a99a8e2c7d3aa2469132e9cc",
    "b1648ec8bf312ab051eae2af03b69cf41c27512d9b8b3054533761becc204639",
    "b3dd10c1c05892e7a9e1c146c42773d812336dd802a997316630749ddff10dba",
    "b7068ae99aa9d3b0c34cf2f064d2d24a67f375d566c57d73442a6602868e2aa9",
    "c3cd082ba8f88217eba963ec46397f57173bfb67383a38db9651276ab5323202",
    "c86f31763c1605ea403d426b0bb9b2f7c118c4c5ac41a284d5e2307cf0bc404a",
    "ce5e238cc1fbb2e2462f14f1e7befc38857f814e995509e9ff88fb6bbc42a058",
    "d20e3384ea7ebd5a107db9996d33b5c4152ac214b783b6c5bb0b09966b2feba5",
    "d2af1f1ceaea8a6e4efe65151ab8282e8cb48a44637adcb6331f83eb2071ec93",
    "d561df41cbcb4ff1ef8cf4b97926094408dc6bc38e51716fbf4458b4c1be2ea8",
    "de2f440a13c899678facd35ef30c20bcbed710bbf382d7b0e69b1811c57aeb79",
    "de42047230582e60318c821d19e307bd14e25b0153ad5c686535296c0f48ca62",
    "ded59d630c441549e6ee394a66ed86e27cb9661c34fd1f375a552ae575ccea2f",
    "df275934106035199c56c3af4a7e742f89cbd76fafef58206d16245ccfee980d",
    "e1b2ff70b648e8f654b95c396abe63c13c3f28dcf99189b64ae47246f9991049",
    "e2911262ddb4fa061ef60a9079ead16063828b88949460a5e44ea2c69ec24654",
    "e50b96cd780cf7d37d8bad93206e9a2c81b1afb83bfc2364486a50174cbe6745",
    "e8929c7102629ae3407a20f32a61cd63799b46c8cf745eb1bdfea0ebb8454801",
    "eac05c74155c5637c22178f680e4da9ea6e2ba38154bd35f92edea1153bb9988",
    "edf0ee5528d397c7ef2547adefedbce29c740998915c99f3ee9de5fa65d44af3",
    "ee629a7a33c834f24cb9c6c2faa806a42c25966f80b95de31268b448e22b45d2",
    "f00c73cd43a1745d4908fcbbb5e49c6abf863a3a3d18019c7de555b7a94c8898",
    "f07871f32de96e177263f0e5d4de2b3ff1e2866e6b506d8ead5f59f7bc8bdb26",
    "f19a0d8751fb575bf8884f29acb95ccc0f63de0e77568e1ad530dc708cbc1aa6",
    "f87e4106bda194ebed97df24acfb3f8174079e0ed2d46b003fd1506896caecae",
    "fbe178b31756f6da4006ac7a4e459b52cf608d432d581e9000267863357ae566",
    "fbe1c0c79f3e129d0053334f84ad862588e2cdf29c68f4e1dd1b6f71f0ade9a7",
    "fd58d91aded6938235d108cd2ee5e6c1f6f5209296750ba5b252b7221f7946cb",
})

_POLICY_TOOL_COMBOS = (
    ("bazel",),
    ("cmake", "make", "python3", "python"),
    ("bazel", "cmake", "make", "python3", "python"),
)


def _compute_file_sha256(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError as exc:
        logger.debug("Ignored error in _compute_file_sha256(%s): %s", path, exc)
        return None


def _add_template_hashes(
    hashes: set[str], template_path: Path, *, skip_toml_dir: Path | None = None
) -> None:
    if not template_path.exists():
        return
    if template_path.is_file():
        digest = _compute_file_sha256(template_path)
        if digest:
            hashes.add(digest)
        return
    if not template_path.is_dir():
        return
    skip_resolved = skip_toml_dir.resolve() if skip_toml_dir is not None else None
    for cand in template_path.rglob("*"):
        if not cand.is_file():
            continue
        if (
            skip_resolved is not None
            and cand.suffix == ".toml"
            and cand.parent.resolve() == skip_resolved
        ):
            continue
        digest = _compute_file_sha256(cand)
        if digest:
            hashes.add(digest)


def _policy_variant_text(base_text: str, tools: tuple[str, ...]) -> str:
    modified_text = base_text
    for tool in tools:
        if f'commandPrefix = ["{tool} "]' not in modified_text:
            modified_text += (
                '\n[[rule]]\ntoolName = "run_shell_command"\n'
                f'commandPrefix = ["{tool} "]\ndecision = "allow"\n'
                "priority = 100\n"
            )
    return modified_text


def _add_single_policy_toml_hashes(hashes: set[str], toml_file: Path) -> None:
    try:
        raw_bytes = toml_file.read_bytes()
        base_text = raw_bytes.decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        logger.debug(
            "Ignored error in _add_single_policy_toml_hashes(%s): %s", toml_file, exc
        )
        return
    hashes.add(hashlib.sha256(raw_bytes).hexdigest())
    normalized_text = base_text.replace("\r\n", "\n").replace("\r", "\n")
    hashes.add(hashlib.sha256(normalized_text.encode("utf-8")).hexdigest())
    for combo in _POLICY_TOOL_COMBOS:
        variant = _policy_variant_text(normalized_text, combo)
        hashes.add(hashlib.sha256(variant.encode("utf-8")).hexdigest())


def _add_policy_toml_hashes(hashes: set[str], policies_dir: Path) -> None:
    if not policies_dir.is_dir():
        return
    for toml_file in policies_dir.glob("*.toml"):
        _add_single_policy_toml_hashes(hashes, toml_file)


def _collect_legacy_sha256_hashes(source_root: Path) -> set[str]:
    """Collects SHA-256 hashes of known legacy setup_agents.py files."""
    hashes = set(_KNOWN_LEGACY_SHA256_HASHES)
    policies_dir = (
        source_root / "hardware" / "google" / "aemu" / "agents" / ".gemini" / "policies"
    )
    template_paths = (
        source_root / "hardware" / "google" / "aemu" / "agents",
        source_root / "hardware" / "google" / "aemu" / "tools" / "emu-dev-cli" / "AGENTS.md",
        source_root / "hardware" / "generic" / "goldfish" / "agents" / ".gemini",
        source_root / "hardware" / "generic" / "goldfish" / "agents" / "skills",
        source_root / "external" / "qemu" / "android" / "agents",
    )
    for template_path in template_paths:
        _add_template_hashes(hashes, template_path, skip_toml_dir=policies_dir)

    _add_policy_toml_hashes(hashes, policies_dir)
    return hashes


def _collect_cleanup_candidates(source_root: Path) -> list[Path]:
    candidates: list[Path] = []
    agents_md = source_root / "AGENTS.md"
    if agents_md.exists() or agents_md.is_symlink():
        candidates.append(agents_md)
    gemini_dir = source_root / ".gemini"
    if gemini_dir.exists() and gemini_dir.is_dir() and not gemini_dir.is_symlink():
        for root_dir, dirnames, files in os.walk(gemini_dir, followlinks=False):
            root_path = Path(root_dir)
            candidates.extend(
                filter(Path.is_symlink, map(root_path.joinpath, sorted(dirnames)))
            )
            candidates.extend(map(root_path.joinpath, sorted(files)))
    return candidates


def _is_windows_dir_symlink(file_path: Path) -> bool:
    """Returns True for live or broken Windows directory symlinks.

    Win32 `DeleteFileW` (`unlink`) fails with `WinError 5` on directory reparse
    points, so Windows requires `RemoveDirectoryW` (`rmdir`) instead. Inspecting
    `lstat().st_file_attributes` detects broken directory symlinks where
    `Path.is_dir()` returns False, and avoids misclassifying Windows file symlinks
    targeting directories. Kept local to preserve `layer_install_dynamic_siblings`
    isolation during cross-version self-update.
    """
    if platform.system().lower() != "windows" or not file_path.is_symlink():
        return False
    try:
        attrs = getattr(file_path.lstat(), "st_file_attributes", None)
    except OSError:
        return file_path.is_dir()
    if attrs is not None:
        return bool(attrs & getattr(stat, "FILE_ATTRIBUTE_DIRECTORY", 0x10))
    return file_path.is_dir()


def _try_unlink_legacy_file(
    file_path: Path, rel_str: str, label: str, *, quiet: bool
) -> bool:
    try:
        if _is_windows_dir_symlink(file_path):
            file_path.rmdir()
        else:
            file_path.unlink()
    except OSError as exc:
        logger.debug("Ignored error in _try_unlink_legacy_file(%s): %s", file_path, exc)
        return False
    if not quiet:
        print(f"  - Removed {label}: {rel_str}")
    return True


def _prune_empty_dir(path: Path) -> bool:
    try:
        if path.is_dir() and not path.is_symlink() and not any(path.iterdir()):
            path.rmdir()
            return True
    except OSError as exc:
        logger.debug("Ignored error in _prune_empty_dir(%s): %s", path, exc)
    return False


def _prune_empty_gemini_dirs(
    gemini_dir: Path, *, had_removals: bool, quiet: bool
) -> None:
    if not (gemini_dir.exists() and gemini_dir.is_dir() and not gemini_dir.is_symlink()):
        return
    removed_root = False
    for root_dir, _, _ in os.walk(gemini_dir, topdown=False, followlinks=False):
        target = Path(root_dir)
        pruned = _prune_empty_dir(target)
        if target == gemini_dir and pruned:
            removed_root = True
    if removed_root and not quiet and had_removals:
        print("  - Removed empty legacy .gemini directory")


def cleanup_legacy_workspace_files(
    source_dir: str | Path, quiet: bool = False
) -> dict[str, list[str]]:
    """Removes legacy `AGENTS.md`/`.gemini/` files and symlinks from `source_dir`.

    Unconditionally unlinks symlinks at `AGENTS.md` or under `.gemini/`, deletes regular
    files whose SHA-256 matches legacy templates, prunes empty `.gemini/` directories,
    and returns `{"removed_files": [...], "kept_files": [...]}` with POSIX relative paths.
    """
    source_root = Path(source_dir).resolve()
    removed_files: list[str] = []
    kept_files: list[str] = []
    candidates = _collect_cleanup_candidates(source_root)
    if not candidates:
        _prune_empty_gemini_dirs(
            source_root / ".gemini", had_removals=False, quiet=quiet
        )
        return {"removed_files": removed_files, "kept_files": kept_files}

    known_hashes: set[str] | None = None
    for file_path in candidates:
        rel_str = file_path.relative_to(source_root).as_posix()
        if file_path.is_symlink():
            unlinked = _try_unlink_legacy_file(
                file_path, rel_str, "legacy symlink", quiet=quiet
            )
            (removed_files if unlinked else kept_files).append(rel_str)
            continue

        if known_hashes is None:
            known_hashes = _collect_legacy_sha256_hashes(source_root)
        digest = _compute_file_sha256(file_path)
        if digest and digest in known_hashes:
            unlinked = _try_unlink_legacy_file(
                file_path, rel_str, "legacy workspace file", quiet=quiet
            )
            (removed_files if unlinked else kept_files).append(rel_str)
            continue
        kept_files.append(rel_str)
        if not quiet:
            print(
                f"  ! Keeping customized file: {rel_str} "
                "(SHA-256 does not match legacy template)"
            )

    _prune_empty_gemini_dirs(
        source_root / ".gemini", had_removals=bool(removed_files), quiet=quiet
    )
    return {"removed_files": removed_files, "kept_files": kept_files}


__all__ = ["cleanup_legacy_workspace_files"]

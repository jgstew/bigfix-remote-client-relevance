"""Tests for resolving qna version specs against the BigFix release site.

Every test runs against captured HTML through an injected fetcher, so the
scraper is exercised offline and the recorded URLs can be asserted on.
"""

from __future__ import annotations

import re

import pytest

from bigfix_remote_client_relevance.bootstrap.release_site import (
    RELEASE_INDEX_URL,
    ResolveError,
    artifact_for,
    previous_version,
    resolve_version_spec,
)


class RecordingFetcher:
    """Serves captured pages by URL and records what was asked for."""

    def __init__(self, pages: dict[str, str]) -> None:
        self._pages = pages
        self.requested: list[str] = []

    def __call__(self, url: str) -> str:
        self.requested.append(url)
        try:
            return self._pages[url]
        except KeyError:
            raise ResolveError(f"no captured page for {url}") from None


@pytest.fixture
def pages(release_site_fixture):
    """URL -> captured page, mirroring the real site's layout."""
    return {
        RELEASE_INDEX_URL: release_site_fixture("release_index.html"),
        "https://support.bigfix.com/bes/release/11.0/patch6/": release_site_fixture(
            "patch_page_11.0.6.html"
        ),
        "https://support.bigfix.com/bes/release/11.0/patch6/SHA256SUMS": release_site_fixture(
            "SHA256SUMS.txt"
        ),
        # 11.0 patch7 is the first release with official native arm64 debs.
        "https://support.bigfix.com/bes/release/11.0/patch7/": release_site_fixture(
            "patch_page_11.0.7.html"
        ),
        "https://support.bigfix.com/bes/release/11.0/patch7/SHA256SUMS": release_site_fixture(
            "SHA256SUMS_11.0.7.txt"
        ),
        # 10.0 patch16 is the one captured page that publishes two macOS pkgs.
        "https://support.bigfix.com/bes/release/10.0/patch16/": release_site_fixture(
            "patch_page_10.0.16.html"
        ),
        "https://support.bigfix.com/bes/release/10.0/patch16/SHA256SUMS": release_site_fixture(
            "SHA256SUMS_10.0.16.txt"
        ),
    }


@pytest.fixture
def fetch(pages):
    return RecordingFetcher(pages)


# --- version spec resolution ----------------------------------------------


def test_unset_spec_resolves_to_newest_agent_of_newest_stream(fetch):
    assert resolve_version_spec(None, fetch=fetch) == "11.0.6.137"


def test_stream_spec_resolves_to_newest_patch_in_that_stream(fetch):
    assert resolve_version_spec("11.0", fetch=fetch) == "11.0.6.137"


def test_older_stream_spec_resolves_within_its_own_stream(fetch):
    resolved = resolve_version_spec("10.0", fetch=fetch)

    assert resolved.startswith("10.0.")


def test_exact_spec_is_returned_without_any_fetch(fetch):
    """An exact version needs no index, so it works offline."""
    assert resolve_version_spec("11.0.6.137", fetch=fetch) == "11.0.6.137"
    assert fetch.requested == []


def test_agent_column_wins_over_release_column(fetch):
    """Patch 5 ships agent 11.0.5.204 while server/console/relay are .203."""
    resolved = resolve_version_spec("11.0", fetch=fetch, patch="patch5")

    assert resolved == "11.0.5.204"


def test_utilities_headings_are_not_treated_as_streams(fetch):
    """The index interleaves '11, 10 and 9.5 Utilities' tables with real streams."""
    with pytest.raises(ResolveError):
        resolve_version_spec("11, 10 and 9.5 Utilities", fetch=fetch)


def test_unknown_stream_raises_resolve_error_naming_the_url(fetch):
    with pytest.raises(ResolveError) as excinfo:
        resolve_version_spec("7.1", fetch=fetch)

    assert RELEASE_INDEX_URL in str(excinfo.value)


def test_reshaped_page_fails_loudly(fetch):
    broken = RecordingFetcher({RELEASE_INDEX_URL: "<html><body>redesigned</body></html>"})

    with pytest.raises(ResolveError) as excinfo:
        resolve_version_spec("11.0", fetch=broken)

    assert RELEASE_INDEX_URL in str(excinfo.value)


def test_malformed_spec_rejected(fetch):
    with pytest.raises(ResolveError):
        resolve_version_spec("not-a-version", fetch=fetch)


# --- artifact selection ----------------------------------------------------


def test_windows_uses_standalone_qna_zip_not_the_installer(fetch):
    """The BESAgent .exe is InstallShield and not practically extractable."""
    artifact = artifact_for("11.0.6.137", platform="windows", arch="x86_64", fetch=fetch)

    assert artifact.filename == "QNA11.0.6.137.zip"
    assert artifact.url.endswith("/util/QNA11.0.6.137.zip")
    assert ".exe" not in artifact.url


def test_macos_uses_the_pkg(fetch):
    artifact = artifact_for("11.0.6.137", platform="macos", arch="arm64", fetch=fetch)

    assert artifact.filename == "BESAgent-11.0.6.137-BigFix_MacOS11.0.pkg"


@pytest.mark.parametrize("arch", ["arm64", "x86_64"])
def test_macos_10x_prefers_the_universal_pkg_over_the_intel_only_one(fetch, arch):
    """The 10.x pages list the Intel-only BigFix_MacOSX10.14.pkg first.

    MacOS11.0 is the universal build and runs on both architectures, so it has
    to win on page order alone -- see the pattern preference in artifact_for.
    """
    artifact = artifact_for("10.0.16.61", platform="macos", arch=arch, fetch=fetch)

    assert artifact.filename == "BESAgent-10.0.16.61-BigFix_MacOS11.0.pkg"
    assert artifact.sha256 == "ae111bdfc77eab972d5cbbe0e99ba26505bf9e94163777ffcbb8916b25b6ad8c"


def test_ubuntu_uses_the_amd64_deb(fetch):
    artifact = artifact_for("11.0.6.137", platform="ubuntu", arch="x86_64", fetch=fetch)

    assert artifact.filename.endswith(".deb")
    assert "amd64" in artifact.filename


def test_rhel_uses_the_x86_64_rpm(fetch):
    artifact = artifact_for("11.0.6.137", platform="rhel", arch="x86_64", fetch=fetch)

    assert artifact.filename.endswith(".rpm")
    assert "x86_64" in artifact.filename


@pytest.mark.parametrize(("platform", "arch"), [("ubuntu", "amd.4"), ("rhel", "x86.64")])
def test_unknown_arch_is_matched_literally_never_defaulted(fetch, platform, arch):
    """Characterization (#135): an arch missing from _ARCH_DEB/_ARCH_RPM goes
    into the filename pattern as itself, regex-escaped, and never falls back
    to a known arch. Each arch here would match that platform's real package
    (``amd64`` deb, ``x86_64`` rpm) by its ``.`` if it were not escaped."""
    with pytest.raises(ResolveError, match=rf"no .*/{re.escape(arch)} qna artifact"):
        artifact_for("11.0.6.137", platform=platform, arch=arch, fetch=fetch)


def test_rhel_arm64_uses_the_amazon_linux_named_rpm(fetch):
    """BigFix ships the rhel-family arm64 client under an Amazon Linux
    filename (`al2.aarch64.rpm`) -- officially supported only there, but a
    plain rpm that runs on any rhel-family arm64 host, so it belongs under
    the `rhel` platform rather than a separate one."""
    artifact = artifact_for("11.0.6.137", platform="rhel", arch="arm64", fetch=fetch)

    assert artifact.filename == "BESAgent-11.0.6.137-al2.aarch64.rpm"


# --- raspbian: one build, any requested arch maps onto it -----------------


@pytest.mark.parametrize("arch", ["armhf", "arm64", "aarch64", "x86_64"])
def test_raspbian_resolves_its_one_build_regardless_of_requested_arch(fetch, arch):
    """raspbian ships exactly one architecture -- unlike every other platform,
    an arbitrary requested arch must still map onto that build rather than
    fail to match a suffix the filename never carries."""
    artifact = artifact_for("11.0.6.137", platform="raspbian", arch=arch, fetch=fetch)

    assert artifact.filename == "BESAgent-11.0.6.137-raspbian10.armhf.deb"


# --- the raspbian armhf deb as an arm64 stand-in for debian/ubuntu ---------
#
# Before 11.0.7 neither published a native arm64 build. The raspbian armhf (32-bit ARM) deb
# is the only thing that runs on an arm64 host at all, via the kernel's
# 32-bit ARM userspace compat -- a cross-arch substitution, unlike the rhel
# case above where the filename genuinely is a 64-bit arm64 build.


def test_debian_arm64_falls_back_to_the_raspbian_armhf_deb(fetch):
    artifact = artifact_for("11.0.6.137", platform="debian", arch="arm64", fetch=fetch)

    assert artifact.filename == "BESAgent-11.0.6.137-raspbian10.armhf.deb"


def test_ubuntu_arm64_falls_back_to_the_raspbian_armhf_deb(fetch):
    artifact = artifact_for("11.0.6.137", platform="ubuntu", arch="arm64", fetch=fetch)

    assert artifact.filename == "BESAgent-11.0.6.137-raspbian10.armhf.deb"


def test_aarch64_spelling_also_triggers_the_raspbian_fallback(fetch):
    """The fallback is keyed off the normalized arch, not the literal string."""
    artifact = artifact_for("11.0.6.137", platform="ubuntu", arch="aarch64", fetch=fetch)

    assert artifact.filename == "BESAgent-11.0.6.137-raspbian10.armhf.deb"


def test_the_raspbian_fallback_never_leaks_into_an_x86_64_request(fetch):
    """The fallback pattern is a fixed literal with no {arch_deb} placeholder
    -- it must only be added as a candidate for arm64, or it would silently
    win an x86_64 lookup too if page order ever put it first."""
    artifact = artifact_for("11.0.6.137", platform="ubuntu", arch="x86_64", fetch=fetch)

    assert "raspbian" not in artifact.filename


# --- 11.0.7+: official native arm64 builds, never the raspbian fallback ----


@pytest.mark.parametrize(
    ("platform", "arch", "expected"),
    [
        ("debian", "arm64", "BESAgent-11.0.7.61-debian13.arm64.deb"),
        ("debian", "aarch64", "BESAgent-11.0.7.61-debian13.arm64.deb"),
        ("ubuntu", "arm64", "BESAgent-11.0.7.61-ubuntu24.arm64.deb"),
        ("rhel", "arm64", "BESAgent-11.0.7.61-rhe9.aarch64.rpm"),
    ],
)
def test_native_arm64_builds_win_from_11_0_7(fetch, platform, arch, expected):
    artifact = artifact_for("11.0.7.61", platform=platform, arch=arch, fetch=fetch)

    assert artifact.filename == expected
    assert artifact.sha256


def test_no_raspbian_fallback_from_11_0_7_even_if_the_native_deb_is_missing(pages):
    """From 11.0.7 a missing native arm64 deb must fail loudly rather than
    quietly substitute the 32-bit raspbian armhf build."""
    url = "https://support.bigfix.com/bes/release/11.0/patch7/"
    pages[url] = "\n".join(line for line in pages[url].splitlines() if "ubuntu24.arm64" not in line)

    with pytest.raises(ResolveError):
        artifact_for("11.0.7.61", platform="ubuntu", arch="arm64", fetch=RecordingFetcher(pages))


def test_artifact_carries_published_sha256(fetch):
    artifact = artifact_for("11.0.6.137", platform="macos", arch="arm64", fetch=fetch)

    assert artifact.sha256 and len(artifact.sha256) == 64
    assert artifact.sha256 == artifact.sha256.lower()


def test_checksum_parsing_handles_filenames_containing_spaces(fetch):
    """SHA256SUMS is two-space separated; naive split() corrupts these names."""
    from bigfix_remote_client_relevance.bootstrap.release_site import parse_checksums

    sums = parse_checksums(fetch("https://support.bigfix.com/bes/release/11.0/patch6/SHA256SUMS"))

    assert "BES Client Compliance SDK 11.0.6.137.zip" in sums


def test_unsupported_platform_raises_resolve_error(fetch):
    with pytest.raises(ResolveError):
        artifact_for("11.0.6.137", platform="plan9", arch="x86_64", fetch=fetch)


def test_artifact_lookup_reports_the_url_it_tried(fetch):
    with pytest.raises(ResolveError) as excinfo:
        artifact_for("9.9.9.9", platform="macos", arch="arm64", fetch=fetch)

    assert "9.9" in str(excinfo.value)


# --- caching ---------------------------------------------------------------


def test_stream_resolution_is_cached_on_disk(fetch, tmp_path):
    first = resolve_version_spec("11.0", fetch=fetch, cache_dir=tmp_path)
    fetches_after_first = len(fetch.requested)
    second = resolve_version_spec("11.0", fetch=fetch, cache_dir=tmp_path)

    assert first == second
    assert len(fetch.requested) == fetches_after_first, "second resolve should hit the disk cache"


def test_refresh_forces_a_refetch(fetch, tmp_path):
    resolve_version_spec("11.0", fetch=fetch, cache_dir=tmp_path)
    before = len(fetch.requested)

    resolve_version_spec("11.0", fetch=fetch, cache_dir=tmp_path, refresh=True)

    assert len(fetch.requested) > before


# --- stepping back a release ----------------------------------------------------


def test_previous_version_steps_back_one_patch(pages):
    assert previous_version("11.0.6.137", fetch=RecordingFetcher(pages)) == "11.0.5.204"


def test_previous_version_of_an_unlisted_newer_release_is_the_newest_listed(pages):
    """The captured index predates 11.0.7, just as a cached one can."""
    assert previous_version("11.0.7.61", fetch=RecordingFetcher(pages)) == "11.0.6.137"


def test_previous_version_crosses_into_the_previous_stream(pages):
    fetch = RecordingFetcher(pages)
    oldest_11 = previous_version("11.0.0.1", fetch=fetch)

    assert oldest_11 is not None
    assert oldest_11.startswith("10.0.")


def test_previous_version_is_none_past_the_oldest_release(pages):
    assert previous_version("1.0.0.1", fetch=RecordingFetcher(pages)) is None


def test_previous_version_needs_a_full_version(pages):
    with pytest.raises(ResolveError):
        previous_version("11.0", fetch=RecordingFetcher(pages))


# --- known build splits ---------------------------------------------------------
#
# 11.0.7 replaced the raspbian armhf stand-in with native arm64 debs built for
# debian13/ubuntu24 only, so any older debian/ubuntu arm64 runtime that cannot
# start 11.0.7+ should step straight back past the split, not one patch at a time.


def test_fallback_floor_jumps_past_the_arm64_deb_split():
    from bigfix_remote_client_relevance.bootstrap.release_site import fallback_floor

    assert fallback_floor("11.0.9.10", platform="debian", arch="arm64") == "11.0.7.0"
    assert fallback_floor("11.0.7.61", platform="ubuntu", arch="aarch64") == "11.0.7.0"


def test_fallback_floor_is_none_below_the_split():
    from bigfix_remote_client_relevance.bootstrap.release_site import fallback_floor

    assert fallback_floor("11.0.6.137", platform="debian", arch="arm64") is None


def test_fallback_floor_is_none_for_unaffected_platforms_and_arches():
    from bigfix_remote_client_relevance.bootstrap.release_site import fallback_floor

    assert fallback_floor("11.0.9.10", platform="debian", arch="x86_64") is None
    assert fallback_floor("11.0.9.10", platform="rhel", arch="arm64") is None


# --- package family never crosses -----------------------------------------------
#
# A deb-family target must never be handed an rpm, nor the reverse -- not as a
# primary pick, not as a fallback, not via a known build split.

_DEB_PLATFORMS = ("ubuntu", "debian", "raspbian")
_RPM_PLATFORMS = ("rhel", "suse")


@pytest.mark.parametrize("version", ["11.0.6.137", "11.0.7.61"])
@pytest.mark.parametrize("arch", ["x86_64", "arm64"])
@pytest.mark.parametrize("platform", _DEB_PLATFORMS + _RPM_PLATFORMS)
def test_artifacts_never_cross_package_families(pages, platform, arch, version):
    try:
        ref = artifact_for(version, platform=platform, arch=arch, fetch=RecordingFetcher(pages))
    except ResolveError:
        return  # no artifact at all is fine; the wrong family is not

    expected = ".deb" if platform in _DEB_PLATFORMS else ".rpm"
    assert ref.filename.endswith(expected), ref.filename


def test_every_platform_pattern_names_its_own_package_family():
    from bigfix_remote_client_relevance.bootstrap.release_site import _PLATFORM_PATTERNS

    for platform in _DEB_PLATFORMS:
        assert all(p.endswith(r"\.deb$") for p in _PLATFORM_PATTERNS[platform]), platform
    for platform in _RPM_PLATFORMS:
        assert all(p.endswith(r"\.rpm$") for p in _PLATFORM_PATTERNS[platform]), platform

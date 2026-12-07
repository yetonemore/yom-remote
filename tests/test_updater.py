"""BL-051: update control — semver parsing + GitHub release check."""

from __future__ import annotations

from agent_bridge.updater import _parse_semver


def test_parse_semver_plain():
    assert _parse_semver("0.5.2") == (0, 5, 2)
    assert _parse_semver("v1.2.3") == (1, 2, 3)


def test_parse_semver_with_prefix():
    assert _parse_semver("v0.5.2-rc1") == (0, 5, 2)
    assert _parse_semver("release-1.0.0") == (1, 0, 0)


def test_parse_semver_garbage():
    assert _parse_semver("nope") == (0, 0, 0)
    assert _parse_semver("") == (0, 0, 0)


def test_semver_comparison():
    assert _parse_semver("v0.6.0") > _parse_semver("v0.5.2")
    assert _parse_semver("v1.0.0") > _parse_semver("v0.99.99")
    assert not _parse_semver("v0.5.1") > _parse_semver("v0.5.2")
    assert not _parse_semver("v0.5.2") > _parse_semver("v0.5.2")

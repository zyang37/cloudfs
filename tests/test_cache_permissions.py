"""The cache names an account's resources: only its owner can open it."""

import stat

import pytest

from cloudfs.index import Index, cache_root, make_cache_dir


def mode(path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@pytest.mark.parametrize("below", ["", "identities/abc", "type-schemas/us-east-1"])
def test_a_new_cache_is_its_owners_alone(below):
    make_cache_dir(cache_root() / below)
    assert (cache_root() / below).is_dir() and mode(cache_root()) == 0o700


def test_opening_the_index_tightens_a_cache_an_earlier_version_left_readable():
    old = cache_root() / "identities" / "abc"
    old.mkdir(parents=True)
    cache_root().chmod(0o755)
    Index(old / "index.sqlite").close()
    assert mode(cache_root()) == 0o700


def test_a_directory_outside_the_cache_keeps_its_permissions(tmp_path):
    other = tmp_path / "elsewhere"
    other.mkdir()
    other.chmod(0o755)
    Index(other / "index.sqlite").close()
    assert mode(other) == 0o755 and not cache_root().exists()


def test_a_cache_whose_permissions_cannot_change_still_opens(monkeypatch):
    def refuse(self, mode):
        raise PermissionError("not the owner")

    monkeypatch.setattr("pathlib.Path.chmod", refuse)
    Index(cache_root() / "identities" / "abc" / "index.sqlite").close()
    assert (cache_root() / "identities" / "abc" / "index.sqlite").is_file()

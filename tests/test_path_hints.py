"""A path that is not there, and the one the user probably meant (Shell.near_miss)."""

from fakes import make_shell
from test_sqs import sqs_world


def shell(start="/us-east-1/sqs"):
    sh, f, _ = make_shell(sqs_world(), start=start)
    sh.startup()
    return sh, f


def test_a_close_spelling_in_the_same_directory_is_suggested():
    sh, _ = shell()
    sh.run("ls")                                     # the listing is cached: src/, dlq/
    res = sh.run("cd scr")
    assert not res.ok
    assert res.error == "/us-east-1/sqs/scr: No such file or directory (did you mean src?)"
    # the first name its directory does not have is the one corrected; the rest is kept
    assert sh.run("cat scr/metadata.json").error.endswith("(did you mean src/metadata.json?)")
    # outside the working directory the whole path is given, not ../..
    sh.run("cd src")
    assert sh.run("cat /us-east-1/sqs/dql").error.endswith("(did you mean /us-east-1/sqs/dlq?)")


def test_the_same_name_one_or_two_levels_up_is_suggested_as_a_relative_path():
    sh, _ = shell("/us-east-1/sqs/src")
    assert sh.run("cd sns").error.endswith("(did you mean ../../sns?)")      # a service, from the catalog
    sh.run("cd ..")
    assert sh.run("cd sns").error.endswith("(did you mean ../sns?)")


def test_nothing_is_suggested_without_a_near_name_or_for_a_glob():
    sh, _ = shell()
    sh.run("ls")
    assert sh.run("cd zzz").error == "/us-east-1/sqs/zzz: No such file or directory"
    assert "did you mean" not in (sh.run("ls 'sr*x'").error or "")


def test_a_suggestion_sends_no_request(monkeypatch):
    from cloudfs.shell import Shell

    sh, f = shell()
    sh.run("ls")
    seen = []
    near_miss = Shell.near_miss

    def counted(self, path):
        n = len(f.calls)
        out = near_miss(self, path)
        seen.append((out, f.calls[n:]))
        return out

    monkeypatch.setattr(Shell, "near_miss", counted)
    assert sh.run("cd scr").error.endswith("(did you mean src?)")
    assert seen == [("src", [])]                     # found from the cached listing alone

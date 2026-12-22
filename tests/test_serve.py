"""`cfs serve` and `cloudfs.client`: a session kept open for an agent's commands.

Two kinds of server here, both real processes with a real Unix socket:

- `cfs serve` with offline AWS responses, started by the client itself
  (`--serve`), as an agent's wrapper starts it;
- a session over the fakes (FAKE_SERVER) whose queue listing can be made
  slow, for what needs a command that is still running: a client that goes
  away, two clients at once.

A socket's path is short (about 100 characters at most), so the files live
in a directory under /tmp, not pytest's tmp_path.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import nullcontext
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
RESPONSES = ROOT / "tests/fixtures/browsing.json"
INSTANCE = "i-0123456789abcdef0"
RESOURCE = f"/us-east-1/ec2/instances/{INSTANCE}"
ENV = {**os.environ, "NO_COLOR": "1", "TERM": "dumb", "COLUMNS": "160",
       "PYTHONPATH": os.pathsep.join([str(ROOT / "src"), str(ROOT / "tests"), os.environ.get("PYTHONPATH", "")]).rstrip(os.pathsep)}

FAKE_SERVER = r"""
import sys, time
from contextlib import nullcontext
from pathlib import Path
sys.path.insert(0, {tests!r})
from fakes import make_shell
from cloudfs.serve import Server

def setup(f):
    def queues(region, params):
        if Path({slow!r}).exists():
            time.sleep(float(Path({slow!r}).read_text() or 30))
        return {{"QueueUrls": ["https://sqs.us-east-1.amazonaws.com/123456789012/orders"]}}
    f.on("sqs", "ListQueues", queues)

server = Server({sock!r}, session={session!r})
assert server.open()
sh, f, out = make_shell(setup, start="/us-east-1", budget=50, ttl=0.0)
sh.out, sh.err = server.out, server.err
try:
    server.run(lambda: nullcontext(sh))
finally:
    server.close()
"""


class Dir:
    """A short directory for one test's socket, session file and index."""

    def __init__(self):
        self.path = Path(tempfile.mkdtemp(prefix="cfs-serve-", dir="/tmp"))
        self.sock = str(self.path / "s.sock")
        self.session = str(self.path / "session.json")
        self.slow = self.path / "slow"
        self.procs: list[subprocess.Popen] = []
        self.prefetch = False
        self.env = {**ENV, "XDG_CACHE_HOME": str(self.path / "cache"), "XDG_STATE_HOME": str(self.path / "state")}
        # The client spawns a separate CLI process. Replace only its AWS transport.
        (self.path / "sitecustomize.py").write_text(
            "import os, sys\n"
            "if 'cloudfs.cli' in sys.orig_argv:\n"
            "    from cloudfs import aws, serve\n"
            "    from support.fixture_client import FixtureClientFactory\n"
            "    def recorded(guard, **kwargs):\n"
            "        def on_call(*args):\n"
            "            call = guard.check(*args)\n"
            f"            with open({str(self.path / 'phases.log')!r}, 'a') as log:\n"
            "                print(call.phase, file=log)\n"
            f"        return FixtureClientFactory({str(RESPONSES)!r}, on_call=on_call)\n"
            "    aws.Boto3Factory = recorded\n"
            "    serve.SESSION_IDLE_SECONDS = float(os.environ.get('TEST_IDLE_SECONDS', serve.SESSION_IDLE_SECONDS))\n"
        )
        self.env["PYTHONPATH"] = os.pathsep.join([str(self.path), ENV["PYTHONPATH"]])

    @property
    def managed(self):
        return next((self.path / "state/cloudfs/sessions").glob("*.json"), None)

    @property
    def serve(self) -> list[str]:
        opts = ["--region", "us-east-1", "--service-apis", "off"]
        if self.managed:
            opts.extend(["--session", self.managed.stem])
        if self.prefetch:
            return [*opts, "--prefetch-rate", "50"]
        return [*opts, "--prefetch-rate", "0"]

    def client(self, *args: str, serve: bool = True, timeout: float = 30) -> subprocess.CompletedProcess:
        """`python -m cloudfs.client --socket … [--serve …] ARGS`: ARGS start
        with client options, or with `--` and a command."""
        opts, words = list(args), []
        if "--" in opts:
            i = opts.index("--")
            opts, words = opts[:i], opts[i:]
        cmd = [sys.executable, "-m", "cloudfs.client", "--socket", self.sock, *opts,
               *(["--serve", *self.serve] if serve else []), *words]
        return subprocess.run(cmd, cwd=ROOT, env=self.env, capture_output=True, text=True, timeout=timeout)

    def run(self, line: str, **kw) -> subprocess.CompletedProcess:
        return self.client("--", *line.split(), **kw)

    def popen(self, line: str) -> subprocess.Popen:
        p = subprocess.Popen([sys.executable, "-m", "cloudfs.client", "--socket", self.sock, "--", *line.split()],
                             cwd=ROOT, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.procs.append(p)
        return p

    def fake_server(self) -> subprocess.Popen:
        code = FAKE_SERVER.format(tests=str(ROOT / "tests"), slow=str(self.slow), sock=self.sock,
                                  session=self.session)
        p = subprocess.Popen([sys.executable, "-c", code], cwd=ROOT, env=self.env, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True)
        self.procs.append(p)
        deadline = time.monotonic() + 20
        while self.client("--ping", serve=False).returncode != 0:
            assert p.poll() is None, p.stdout.read()
            assert time.monotonic() < deadline, "the fake session did not start"
            time.sleep(0.05)
        return p

    def pid(self) -> int:
        r = self.client("--ping", serve=False)
        assert r.returncode == 0, r.stderr
        return json.loads(r.stdout)["pid"]

    def close(self) -> None:
        self.client("--stop", serve=False)
        for p in self.procs:
            if p.poll() is None:
                p.kill()
            p.wait(timeout=10)
            for s in (p.stdout, p.stderr):
                if s is not None:
                    s.close()
        shutil.rmtree(self.path, ignore_errors=True)


@pytest.fixture
def d():
    box = Dir()
    try:
        yield box
    finally:
        box.close()


def wait_gone(pid: int, seconds: float = 10) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(0.05)
    return False


@pytest.mark.parametrize("entry", ["file", "link", "dangling"])
def test_socket_startup_preserves_existing_paths(d, entry):
    from cloudfs.serve import Server

    path = Path(d.sock)
    target = d.path / "notes.txt"
    if entry != "dangling":
        target.write_text("keep me")
    if entry == "file":
        target.rename(path)
    else:
        path.symlink_to(target)
    lock = Path(d.sock + ".lock")
    lock.write_text("keep this too")

    with pytest.raises(FileExistsError):
        Server(path).open()
    assert lock.read_text() == "keep this too"
    if entry != "file":
        assert path.is_symlink() and path.readlink() == target
    if entry != "dangling":
        assert path.read_text() == "keep me"


def test_socket_startup_refuses_lock_symlink(d):
    from cloudfs.serve import Server

    target = d.path / "notes.txt"
    target.write_text("keep me")
    lock = Path(d.sock + ".lock")
    lock.symlink_to(target)
    with pytest.raises(OSError):
        Server(d.sock).open()
    assert target.read_text() == "keep me" and lock.is_symlink()
    assert not Path(d.sock).exists()


def test_only_a_stale_socket_is_replaced(d):
    from cloudfs.serve import Server

    server = Server(d.sock)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind(d.sock)
        listener.listen()
        before = Path(d.sock).lstat()
        with pytest.raises(OSError):
            server.open()
        assert os.path.samestat(before, Path(d.sock).lstat())

    # Closing the original listener leaves a stale socket at its path.
    assert server.open()
    try:
        path = Path(d.sock)
        path.unlink()
        path.write_text("replacement")
    finally:
        server.close()
    assert path.read_text() == "replacement"


# --- what a client sees ------------------------------------------------------------
def test_a_command_prints_the_prompt_with_the_command_then_its_output(d):
    first = d.run("pwd")
    assert first.returncode == 0, first.stderr
    assert first.stdout == "/us-east-1\n"                      # stdout is the command's output and nothing else
    greeting, prompt = first.stderr.splitlines()
    assert greeting.startswith("cloudfs: account ") and "you are in /us-east-1 (your region). Read-only." in greeting
    assert prompt == "cloudfs:/us-east-1$ pwd"

    second = d.run("ls ec2")
    assert second.stderr == "cloudfs:/us-east-1$ ls ec2\n"       # the greeting: once
    assert d.run(f"cd {RESOURCE}").returncode == 0

    third = d.run("ls")                                         # the working directory carried over
    assert third.stderr == f"cloudfs:{RESOURCE}$ ls\n"
    assert "metadata.json" in third.stdout.split()


def test_cd_answers_with_the_next_prompt_and_a_failed_cd_with_its_error(d):
    assert d.run("pwd").returncode == 0                          # the greeting is out of the way
    there = d.run(f"cd {RESOURCE}")                              # a cd that worked: where you are now
    assert (there.returncode, there.stdout) == (0, "")
    assert there.stderr == f"cloudfs:/us-east-1$ cd {RESOURCE}\ncloudfs:{RESOURCE}$\n"

    missing = d.run("cd nope")                                   # one that failed: the error, as any command's
    assert missing.returncode == 2
    assert missing.stdout == f"cd: {RESOURCE}/nope: No such file or directory\n"
    assert missing.stderr == f"cloudfs:{RESOURCE}$ cd nope\n"    # and no new prompt: the session is where it was
    assert d.run("pwd").stdout == f"{RESOURCE}\n"

    back = d.run("cd -")                                         # the prompt is where it led, not what was typed
    assert back.stderr == f"cloudfs:{RESOURCE}$ cd -\ncloudfs:/us-east-1$\n"
    home = d.run("cd")
    assert home.stderr == "cloudfs:/us-east-1$ cd\ncloudfs:/us-east-1$\n"
    usage = d.run("cd a b")
    assert usage.returncode == 2 and usage.stdout == "cd: usage: cd [PATH]\n" and usage.stderr.count("\n") == 1
    helped = d.run("cd --help")                                  # help is output: no prompt after it
    assert helped.returncode == 0 and "cd [PATH]" in helped.stdout and helped.stderr == "cloudfs:/us-east-1$ cd --help\n"
    quiet = d.client("--no-prompt", "--", "cd", RESOURCE)
    assert (quiet.returncode, quiet.stdout, quiet.stderr) == (0, "", "")


def test_the_prompt_is_on_stderr_so_piped_output_still_parses(d):
    r = d.run(f"cat {RESOURCE}/metadata.json")
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout)["InstanceId"] == INSTANCE
    assert r.stderr.splitlines()[-1] == f"cloudfs:/us-east-1$ cat {RESOURCE}/metadata.json"


def test_no_prompt_leaves_the_prompt_line_out(d):
    d.run("pwd")
    r = d.client("--no-prompt", "--", "pwd")
    assert (r.returncode, r.stdout, r.stderr) == (0, "/us-east-1\n", "")


def test_the_exit_status_is_the_commands(d):
    assert d.run("pwd").returncode == 0
    missing = d.run(f"cat {RESOURCE}/nope.json")
    assert missing.returncode == 2 and "No such file or directory" in missing.stdout
    nothing = d.run(f"grep no-such-text-anywhere {RESOURCE}/metadata.json")
    assert nothing.returncode == 1
    unknown = d.run("frobnicate")
    assert unknown.returncode == 2 and "command not found" in unknown.stdout


def test_words_are_quoted_as_typed_and_debug_goes_to_the_clients_stderr(d):
    r = d.client("--", "find", RESOURCE, "-maxdepth", "1", "-name", "meta*.json")
    assert r.returncode == 0, r.stderr
    assert r.stdout.split() == [f"{RESOURCE}/metadata.json"]
    assert r.stderr.splitlines()[-1] == f"cloudfs:/us-east-1$ find {RESOURCE} -maxdepth 1 -name 'meta*.json'"
    for words in (["ls", "--debug", RESOURCE], ["--debug", "cat", f"{RESOURCE}/metadata.json"]):
        assert d.run("clear").returncode == 0                      # so the command reads the cloud again
        dbg = d.client("--", *words)
        assert dbg.returncode == 0, dbg.stdout + dbg.stderr
        assert any(line.startswith("aws") for line in dbg.stderr.splitlines()), dbg.stderr
        assert "aws" not in dbg.stdout.split()


def test_exit_ends_nothing_and_json_is_asked_per_command(d):
    assert d.run(f"cd {RESOURCE}").returncode == 0
    assert d.run("exit").returncode == 0
    r = d.run("pwd --json")
    assert json.loads(r.stdout)["output"]["path"] == RESOURCE     # the session and its directory are still there


# --- starting, stopping, carrying on ----------------------------------------------
def test_without_serve_options_no_session_is_an_error(d):
    r = d.run("pwd", serve=False)
    assert r.returncode == 2 and "no session at" in r.stderr and r.stdout == ""
    assert d.client("--ping", serve=False).returncode == 1
    assert d.client("--stop", serve=False).returncode == 0           # nothing to stop


def test_start_opens_the_session_and_prints_how_it_opens(d):
    opened = d.client("--start")                                      # as a terminal shows a shell that just started
    assert opened.returncode == 0 and opened.stderr == ""
    greeting, prompt = opened.stdout.splitlines()
    assert greeting.startswith("cloudfs: account ") and "you are in /us-east-1 (your region). Read-only." in greeting
    assert prompt == "cloudfs:/us-east-1$"
    pid = d.pid()
    first = d.run(f"cd {RESOURCE}")                                   # the account line was said: not again
    assert first.stderr == f"cloudfs:/us-east-1$ cd {RESOURCE}\ncloudfs:{RESOURCE}$\n"
    again = d.client("--start")                                       # already there: the same one, where it stands
    assert (again.returncode, again.stdout) == (0, f"cloudfs:{RESOURCE}$\n") and d.pid() == pid


def test_a_second_server_backs_off_and_stop_ends_the_first(d):
    assert d.client("--start").returncode == 0
    pid = d.pid()
    again = subprocess.run([sys.executable, "-m", "cloudfs.cli", "serve", "--socket", d.sock, *d.serve],
                           cwd=ROOT, env=d.env, capture_output=True, text=True, timeout=30)
    assert again.returncode == 0 and "already served" in again.stderr
    assert d.client("--stop", serve=False).returncode == 0
    assert wait_gone(pid) and not Path(d.sock).exists()


def test_serve_and_exec_resume_the_same_id_one_process_at_a_time(d):
    assert d.run(f"cd {RESOURCE}").returncode == 0
    info = json.loads(d.client("--ping", serve=False).stdout)
    cmd = [sys.executable, "-m", "cloudfs.cli", "exec", "--region", "us-east-1",
           "--service-apis", "off", "--session", info["session_id"], "--text", "pwd"]
    busy = subprocess.run(cmd, cwd=ROOT, env=d.env, capture_output=True, text=True, timeout=30, check=False)
    assert busy.returncode == 2 and "Session is already in use" in busy.stderr
    assert d.client("--stop", serve=False).returncode == 0
    assert wait_gone(info["pid"])
    resumed = subprocess.run(cmd, cwd=ROOT, env=d.env, capture_output=True, text=True, timeout=30, check=False)
    assert resumed.returncode == 0 and resumed.stdout.strip() == RESOURCE


def test_a_session_nobody_opened_names_the_account_before_its_first_command(d):
    first = d.run("pwd")                                              # started by the call itself: no --start
    assert first.stderr.splitlines()[0].startswith("cloudfs: account ")
    assert d.client("--start").stdout == "cloudfs:/us-east-1$\n"       # said already: only the prompt


def test_a_session_started_later_carries_on_where_the_last_stood(d):
    assert d.run(f"cd {RESOURCE}").returncode == 0
    pid = d.pid()
    assert json.loads(d.managed.read_text())["cwd"] == RESOURCE
    d.client("--stop", serve=False)
    assert wait_gone(pid)
    r = d.run("pwd")
    assert r.stdout == f"{RESOURCE}\n"
    assert r.stderr == f"cloudfs:{RESOURCE}$ pwd\n"                    # carried on: no greeting
    assert d.pid() != pid


def test_a_prefetching_session_serves_the_same_answers_reads_ahead_and_carries_on(d):
    """Prefetch in a served session: the
    answers are those of a session without it, it reads between commands,
    --debug shows its table, and a session started later goes on reading."""
    plain = Dir()
    d.prefetch = True
    try:
        for line in ("pwd", "ls", "ls -l ec2", f"cd {RESOURCE}", "ls", "cat metadata.json", "ls /nowhere"):
            a, b = d.run(line), plain.run(line)
            assert (a.returncode, a.stdout) == (b.returncode, b.stdout), line
            assert a.stderr == b.stderr, line                      # the prompt, the greeting, an error: the same
    finally:
        plain.close()
    log = d.path / "phases.log"

    def ahead() -> int:
        return sum(phase in ("lookahead", "refresh") for phase in log.read_text().splitlines())

    deadline = time.monotonic() + 10
    while ahead() == 0 and time.monotonic() < deadline:
        time.sleep(0.1)
    assert ahead() > 0                                             # it read between the commands
    table = d.run("pwd --debug").stderr.splitlines()[-1]
    assert table.startswith("prefetch nearby: ") and " paths (+" in table and "% fetched" in table
    assert json.loads(d.managed.read_text())["prefetch"]["heat"]["cwd"] == RESOURCE

    pid = d.pid()
    d.client("--stop", serve=False)
    assert wait_gone(pid)                                          # its thread and pool do not keep the process
    before = ahead()
    opened = d.client("--start")                                   # as a runner opens the session: no command
    assert opened.returncode == 0 and opened.stdout.splitlines()[-1] == f"cloudfs:{RESOURCE}$"
    deadline = time.monotonic() + 10
    while ahead() == before and time.monotonic() < deadline:
        time.sleep(0.1)
    assert ahead() > before                                        # reading again before any command
    assert d.run("pwd").stdout == f"{RESOURCE}\n"
    assert "Traceback" not in Path(d.sock + ".log").read_text()


def test_a_session_that_died_is_replaced(d):
    assert d.run(f"cd {RESOURCE}").returncode == 0
    pid = d.pid()
    os.kill(pid, signal.SIGKILL)
    assert wait_gone(pid) and Path(d.sock).exists()                    # its socket file is still there
    r = d.run("pwd")
    assert (r.returncode, r.stdout) == (0, f"{RESOURCE}\n"), r.stderr
    assert d.pid() != pid


def test_idle_session_unloads_and_the_same_listener_restores_it(d):
    d.prefetch = True
    d.env["TEST_IDLE_SECONDS"] = "1"
    assert d.run(f"cd {RESOURCE}").returncode == 0
    pid = d.pid()
    deadline = time.monotonic() + 15
    while True:
        info = json.loads(d.client("--ping", serve=False).stdout)
        if not info["loaded"]:
            break
        assert time.monotonic() < deadline
        time.sleep(0.1)
    assert info["pid"] == pid and info["cwd"] == RESOURCE and info["session_id"] == d.managed.stem
    log = d.path / "phases.log"
    asleep = log.read_bytes()
    time.sleep(0.3)
    assert log.read_bytes() == asleep
    resumed = d.run("pwd", serve=False)
    assert resumed.returncode == 0 and resumed.stdout.strip() == RESOURCE
    assert d.pid() == pid


def test_sigterm_stops_the_server_and_removes_its_socket(d):
    assert d.run("pwd").returncode == 0
    pid = d.pid()
    os.kill(pid, signal.SIGTERM)
    assert wait_gone(pid) and not Path(d.sock).exists()


# --- a command that is still running ---------------------------------------------------
def test_a_client_that_goes_away_interrupts_its_command_and_the_session_carries_on(d):
    server = d.fake_server()
    assert d.run("cd sqs", serve=False).returncode == 0
    d.slow.write_text("60")                    # the next listing takes a minute
    hung = d.popen("ls")
    time.sleep(1.0)
    assert hung.poll() is None                 # still waiting for its command
    hung.kill()                                # the agent's tool timed out
    hung.wait(timeout=10)
    d.slow.unlink()
    started = time.monotonic()
    r = d.run("pwd", serve=False, timeout=20)  # answered at once: the listing was interrupted, not waited for
    assert (r.returncode, r.stdout) == (0, "/us-east-1/sqs\n"), r.stderr
    assert time.monotonic() - started < 10
    assert server.poll() is None
    assert d.run("ls", serve=False).stdout.split()[0] == "orders/"


def test_commands_run_one_at_a_time_in_the_order_they_came(d):
    d.fake_server()
    d.slow.write_text("1.5")
    started = time.monotonic()
    a = d.popen("ls sqs")
    time.sleep(0.5)
    b = d.popen("pwd")
    out_b, _ = b.communicate(timeout=30)
    waited = time.monotonic() - started
    out_a, _ = a.communicate(timeout=30)
    assert out_b == "/us-east-1\n" and out_a.split()[0] == "orders/"
    assert waited >= 1.4                       # pwd waited for the listing ahead of it


def test_a_client_that_left_while_it_waited_its_turn_is_not_run(d):
    d.fake_server()
    d.slow.write_text("1.5")
    a = d.popen("ls sqs")
    time.sleep(0.5)
    b = d.popen("cd sqs")                      # queued behind the listing
    time.sleep(0.3)
    b.kill()
    b.wait(timeout=10)
    a.communicate(timeout=30)
    d.slow.unlink()
    assert d.run("pwd", serve=False).stdout == "/us-east-1\n"   # the cd never ran


# --- in this process: the pieces ----------------------------------------------------------
def test_the_prompt_says_write_mode(tmp_path):
    from fakes import make_shell, make_write_shell

    sh, _, _ = make_shell(start="/us-east-1")
    assert sh.prompt == "cloudfs:/$ "
    wsh, _, _ = make_write_shell(tmp_path)
    assert wsh.prompt == "cloudfs[write]:/us-east-1$ "


def test_a_served_session_has_no_request_cap_of_its_own():
    from cloudfs.guard import Budget, BudgetExceeded, Guard

    capped = Guard(allowlist=frozenset({("sts", "GetCallerIdentity")}), session_limit=2)
    for _ in range(2):
        capped.check("sts", "us-east-1", "GetCallerIdentity", {})
    with pytest.raises(BudgetExceeded):
        capped.check("sts", "us-east-1", "GetCallerIdentity", {})
    served = Guard(allowlist=frozenset({("sts", "GetCallerIdentity")}), session_limit=None)
    served.set_budget(Budget(5000))
    for _ in range(3000):
        served.check("sts", "us-east-1", "GetCallerIdentity", {})


def test_a_commands_own_budget_is_its_alone():
    """`--budget N` on one client call (the wrapper's push) does not outlast it."""
    import threading

    from fakes import make_shell

    from cloudfs import client
    from cloudfs.serve import Server

    box = Dir()
    try:
        server = Server(box.sock)
        assert server.open()

        def setup(f):
            f.on("sqs", "ListQueues", lambda r, p: {"QueueUrls": []})

        sh, f, _ = make_shell(setup, start="/us-east-1", budget=7, ttl=0.0)
        sh.out, sh.err = server.out, server.err
        seen = []
        run = sh.run
        sh.run = lambda line: (seen.append((line, sh.command_budget, sh.walk_budget)), run(line))[1]
        t = threading.Thread(target=server.run, args=(lambda: nullcontext(sh),), daemon=True)
        t.start()
        assert client.main(["--socket", box.sock, "--no-prompt", "--budget", "600", "--", "pwd"]) == 0
        assert client.main(["--socket", box.sock, "--no-prompt", "--", "pwd"]) == 0
        assert client.main(["--socket", box.sock, "--stop"]) == 0
        t.join(timeout=10)
        assert not t.is_alive()
        assert [(line, b) for line, b, _ in seen] == [("pwd", 600), ("pwd", 7)]
        assert sh.command_budget == 7
        server.close()
    finally:
        box.close()

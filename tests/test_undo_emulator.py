"""undo on a real AWS Emulator, through the command line: `cloudfs exec --aws-emu --write`.

Not part of the offline run: it needs the emulator's binary, named by $AWS_EMULATOR_BIN or found
as `aws-emulator` on PATH, and is skipped without one. Each run starts an emulator of its own on a
free port, publishing under a temporary home, so it shares nothing with one already running.

The emulator's Cloud Control keeps what it is given and assigns every new resource a new id; it
does not hold a resource to what it refers to (a VPC is deleted with its subnet still there). So
this checks what the fakes cannot, the whole path through the CLI and botocore to a server, and
that references follow the new ids; the order itself is what tests/test_write_undo.py holds, on
a cloud that refuses a wrong one.
"""

from __future__ import annotations

import configparser
import json
import os
import shutil
import socket
import subprocess
import time

import boto3
import pytest
from typer.testing import CliRunner

from cloudfs import emulator
from cloudfs.cli import app

BINARY = os.environ.get("AWS_EMULATOR_BIN") or shutil.which("aws-emulator")
pytestmark = pytest.mark.skipif(not BINARY, reason="no AWS Emulator binary ($AWS_EMULATOR_BIN, or aws-emulator on PATH)")
VPC, SUBNET = "AWS::EC2::VPC", "AWS::EC2::Subnet"


@pytest.fixture
def emu(tmp_path, monkeypatch):
    """An emulator of this test's own: (home, port)."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    home = tmp_path / "home"
    home.mkdir()
    proc = subprocess.Popen([BINARY, "--port", str(port), "--telemetry", "off", "--idle-timeout", "600"],
                            env={**os.environ, "HOME": str(home), "EMULATOR_TELEMETRY": "off"},
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv(emulator.PORT_ENV, str(port))
    try:
        for _ in range(100):
            try:
                emulator.check(emulator.find(), timeout=1)
                break
            except emulator.EmulatorError:
                time.sleep(0.2)
        else:
            pytest.fail("the emulator did not come up")
        yield home, port
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def cloud(home, port):
    """Cloud Control on the emulator, asked directly: what is really there."""
    folder = home / ".aws" / "emulator" / str(port)
    config, keys = configparser.RawConfigParser(), configparser.RawConfigParser()
    config.read(folder / "config")
    keys.read(folder / "emulator_credentials")
    return boto3.client("cloudcontrol", region_name="us-east-1", endpoint_url=config["default"]["endpoint_url"],
                        verify=config["default"].get("ca_bundle"),
                        aws_access_key_id=keys["default"]["aws_access_key_id"],
                        aws_secret_access_key=keys["default"]["aws_secret_access_key"])


def held(cc, type_name: str) -> dict[str, dict]:
    return {r["Identifier"]: json.loads(r["Properties"]) for r in cc.list_resources(TypeName=type_name)["ResourceDescriptions"]}


def test_undo_deletes_and_makes_again_on_the_emulator(emu, tmp_path):
    home, port = emu
    cc = cloud(home, port)

    def cfs(*lines: str) -> str:
        r = CliRunner().invoke(app, ["exec", "--aws-emu", "--write", "--text",
                                     "--action-state", str(tmp_path / "actions"), *lines])
        assert r.exit_code == 0, r.output
        return r.output

    def made(where: str, settings: str) -> str:
        file = cfs(f"new {where}").splitlines()[-1].strip()
        with open(file, "w") as f:
            f.write(settings)
        return next(line.split()[1] for line in cfs("push").splitlines() if line.strip().startswith("identifier"))

    vpc = made("ec2/vpcs", 'CidrBlock: "10.7.0.0/16"\n')                                    # 1
    subnet = made("ec2/subnets", f'VpcId: "{vpc}"\nCidrBlock: "10.7.1.0/24"\n')              # 2
    assert set(held(cc, VPC)) == {vpc} and held(cc, SUBNET)[subnet]["VpcId"] == vpc

    plan = cfs("undo 1")                                       # the VPC's create: its subnet goes first
    assert [line.split()[:3] for line in plan.splitlines() if "DELETE" in line] == [
        ["[3]", "DELETE", f"/us-east-1/ec2/subnets/{subnet}"], ["[4]", "DELETE", f"/us-east-1/ec2/vpcs/{vpc}"]]
    assert set(held(cc, VPC)) == {vpc}                         # planned, not sent
    cfs("push")
    assert held(cc, VPC) == {} and held(cc, SUBNET) == {}

    plan = cfs("undo 3")                                       # the subnet's delete: its VPC is made again first
    assert [line.split()[:2] for line in plan.splitlines() if "CREATE" in line] == [["[5]", "CREATE"], ["[6]", "CREATE"]]
    cfs("push")
    (vpc2,), (subnet2,) = held(cc, VPC), held(cc, SUBNET)
    assert vpc2 != vpc and subnet2 != subnet                   # new ids, and the reference followed
    assert held(cc, VPC)[vpc2]["CidrBlock"] == "10.7.0.0/16"
    assert held(cc, SUBNET)[subnet2]["VpcId"] == vpc2 and held(cc, SUBNET)[subnet2]["CidrBlock"] == "10.7.1.0/24"
    assert f"resource    R1: {vpc} -> {vpc2}" in cfs("status 1")
    assert "nothing to undo" in cfs("undo 3")                  # done once: nothing is left of it

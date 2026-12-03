# Copyright (C) 2022 Anaconda, Inc
# Copyright (C) 2023 conda
# SPDX-License-Identifier: BSD-3-Clause
from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path
from subprocess import check_call
from typing import TYPE_CHECKING
from urllib.request import urlretrieve

import pytest
from conda.base.context import reset_context
from conda.common.compat import on_linux, on_win
from conda.common.url import path_to_url
from conda.core.prefix_data import PrefixData
from conda.exceptions import DryRunExit
from conda.models.channel import Channel
from conda.testing.integration import package_is_installed

from .channel_testing.helpers import (
    http_server_auth_basic,  # noqa: F401
    http_server_auth_basic_email,  # noqa: F401
    http_server_auth_none,  # noqa: F401
    http_server_auth_token,  # noqa: F401
)
from .test_solver import _make_noarch_package
from .utils import conda_subprocess, write_env_config

if TYPE_CHECKING:
    from conda.testing.fixtures import CondaCLIFixture, PathFactoryFixture, TmpEnvFixture

DATA = Path(__file__).parent / "data"


def test_channel_matchspec(conda_cli: CondaCLIFixture, path_factory: PathFactoryFixture) -> None:
    stdout, _, _ = conda_cli(
        "create",
        f"--prefix={path_factory()}",
        "--solver=rattler",
        "--json",
        "--override-channels",
        "--channel=defaults",
        "conda-forge::libblas=*=*openblas",
        "python=3.9",
    )
    result = json.loads(stdout)
    assert result["success"] is True
    for record in result["actions"]["LINK"]:
        if record["name"] == "numpy":
            assert record["channel"] == "conda-forge"
        elif record["name"] == "python":
            assert record["channel"] == "pkgs/main"


def test_channels_installed_unavailable(
    tmp_env: TmpEnvFixture,
    conda_cli: CondaCLIFixture,
) -> None:
    """Ensure we don't fail if a channel coming ONLY from an installed pkg is unavailable"""
    with tmp_env("xz", "--solver=rattler") as prefix:
        pd = PrefixData(prefix)
        pd.load()
        record = pd.get("xz")
        assert record
        record.channel = Channel.from_url("file:///nonexistent")

        _, _, retcode = conda_cli(
            "install",
            f"--prefix={prefix}",
            "zlib",
            "--solver=rattler",
            "--dry-run",
            raises=DryRunExit,
        )


def _setup_conda_forge_as_defaults(prefix, force=False):
    write_env_config(
        prefix,
        force=force,
        channels=["defaults"],
        default_channels=["conda-forge"],
    )


@pytest.mark.skipif(not on_linux, reason="Only run on Linux")
def test_jax_and_jaxlib():
    "https://github.com/conda/conda-libmamba-solver/issues/221"
    env = os.environ.copy()
    env["CONDA_SUBDIR"] = "linux-64"
    for specs in (("jax", "jaxlib"), ("jaxlib", "jax")):
        process = conda_subprocess(
            "create",
            "--name=unused",
            "--solver=rattler",
            "--json",
            "--dry-run",
            "--override-channels",
            "-c",
            "defaults",
            f"conda-forge::{specs[0]}",
            f"conda-forge::{specs[1]}",
            explain=True,
            env=env,
        )
        result = json.loads(process.stdout)
        assert result["success"] is True
        pkgs = {pkg["name"] for pkg in result["actions"]["LINK"]}
        assert specs[0] in pkgs
        assert specs[1] in pkgs


def test_encoding_file_paths(tmp_path: Path):
    tmp_channel = tmp_path / "channel+some+encodable+bits"
    repo = Path(__file__).parent / "data/mamba_repo"
    shutil.copytree(repo, tmp_channel)
    process = conda_subprocess(
        "create",
        "-p",
        tmp_path / "env",
        "-c",
        tmp_channel,
        "test-package",
        "--solver=rattler",
    )
    print(process.stdout)
    print(process.stderr, file=sys.stderr)
    assert process.returncode == 0
    assert list((tmp_path / "env" / "conda-meta").glob("test-package-*.json"))


def test_conda_build_with_aliased_channels(tmp_path):
    "https://github.com/conda/conda-libmamba-solver/issues/363"
    condarc = Path.home() / ".condarc"
    condarc_contents = condarc.read_text() if condarc.is_file() else None
    env = os.environ.copy()
    if on_win:
        env["CONDA_BLD_PATH"] = str(Path(os.environ.get("RUNNER_TEMP", tmp_path), "bld"))
    else:
        env["CONDA_BLD_PATH"] = str(tmp_path / "conda-bld")
    try:
        _setup_conda_forge_as_defaults(Path.home(), force=True)
        conda_subprocess(
            "build",
            DATA / "conda_build_recipes" / "jedi",
            "--override-channels",
            "--channel=defaults",
            capture_output=False,
            env=env,
        )
    finally:
        if condarc_contents:
            condarc.write_text(condarc_contents)
        else:
            condarc.unlink()


def test_http_server_auth_none(
    http_server_auth_none: str,  # noqa: F811
    conda_cli: CondaCLIFixture,
    path_factory: PathFactoryFixture,
):
    conda_cli(
        "create",
        f"--prefix={path_factory()}",
        "--solver=rattler",
        "--json",
        "--override-channels",
        f"--channel={http_server_auth_none}",
        "test-package",
    )


@pytest.mark.parametrize("channel_qualified", [False, True])
def test_http_server_auth_basic(
    http_server_auth_basic,  # noqa: F811
    conda_cli: CondaCLIFixture,
    path_factory: PathFactoryFixture,
    channel_qualified: bool,
):
    prefix = path_factory()
    spec = (
        f"{Channel(http_server_auth_basic).canonical_name}::test-package"
        if channel_qualified
        else "test-package"
    )
    conda_cli(
        "create",
        f"--prefix={prefix}",
        "--solver=rattler",
        "--json",
        "--override-channels",
        f"--channel={http_server_auth_basic}",
        spec,
    )
    assert package_is_installed(prefix, spec)


def test_http_server_auth_basic_email(
    http_server_auth_basic_email,  # noqa: F811
    conda_cli: CondaCLIFixture,
    path_factory: PathFactoryFixture,
):
    conda_cli(
        "create",
        f"--prefix={path_factory()}",
        "--solver=rattler",
        "--json",
        "--override-channels",
        f"--channel={http_server_auth_basic_email}",
        "test-package",
    )


@pytest.mark.parametrize("channel_qualified", [False, True])
def test_http_server_auth_token(
    http_server_auth_token,  # noqa: F811
    conda_cli: CondaCLIFixture,
    path_factory: PathFactoryFixture,
    channel_qualified: bool,
):
    prefix = path_factory()
    spec = (
        f"{Channel(http_server_auth_token).canonical_name}::test-package"
        if channel_qualified
        else "test-package"
    )
    conda_cli(
        "create",
        f"--prefix={prefix}",
        "--solver=rattler",
        "--json",
        "--override-channels",
        f"--channel={http_server_auth_token}",
        spec,
    )
    assert package_is_installed(prefix, spec)


def test_http_server_auth_token_in_defaults(
    http_server_auth_token,  # noqa: F811
    path_factory: PathFactoryFixture,
) -> None:
    condarc = Path.home() / ".condarc"
    condarc_contents = condarc.read_text() if condarc.is_file() else None
    try:
        write_env_config(
            Path.home(),
            force=True,
            channels=["defaults"],
            default_channels=[http_server_auth_token],
        )
        reset_context()
        conda_subprocess("info", capture_output=False)
        conda_subprocess(
            "create",
            f"--prefix={path_factory()}",
            "--solver=rattler",
            "--override-channels",
            "--channel=defaults",
            "test-package",
        )
    finally:
        if condarc_contents:
            condarc.write_text(condarc_contents)
        else:
            condarc.unlink()


def test_local_spec() -> None:
    """https://github.com/conda/conda-libmamba-solver/issues/398"""
    env = os.environ.copy()
    env["CONDA_BLD_PATH"] = str(DATA / "mamba_repo")
    process = conda_subprocess(
        "create",
        "--dry-run",
        "--solver=rattler",
        "--channel=local",
        "test-package",
        env=env,
    )
    assert process.returncode == 0

    process = conda_subprocess(
        "create",
        "--dry-run",
        "--solver=rattler",
        "local::test-package",
        env=env,
    )
    assert process.returncode == 0


@pytest.mark.parametrize("member_first", [False, True])
@pytest.mark.parametrize(
    "spec,expected_build",
    [
        ("test-package", 1),
        ("mygroup::test-package", 1),
        ("mygroup::test-package[build_number=0]", 0),
    ],
)
def test_custom_multichannels(
    tmp_path: Path,
    member_first: bool,
    spec: str,
    expected_build: int,
    isolated_condarc_env: dict[str, str],
) -> None:
    """
    condarc 'custom_multichannels' groups several channels under one name.
    Specs naming the group (e.g. 'mygroup::test-package') must match any member, and
    the members share the multichannel's priority tier: with strict channel
    priority the best build wins regardless of which member provides it, while
    a build that only exists in one member is still selectable through a
    build-qualified spec.
    https://github.com/conda/conda-rattler-solver/issues/8
    """
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    for repo in (repo_a, repo_b):
        shutil.copytree(DATA / "mamba_repo", repo)
    # Move the only build of test-package in repo_b to build 1, so build zero
    # is only available from repo_a.
    repodata = repo_b / "noarch" / "repodata.json"
    repodata_contents = json.loads(repodata.read_text())
    newer = dict(repodata_contents["packages"].pop("test-package-0.1-0.tar.bz2"), build_number=1)
    repodata_contents["packages"]["test-package-0.1-1.tar.bz2"] = newer
    repodata.write_text(json.dumps(repodata_contents))
    shutil.copy(
        repo_a / "noarch" / "test-package-0.1-0.tar.bz2",
        repo_b / "noarch" / "test-package-0.1-1.tar.bz2",
    )

    write_env_config(
        tmp_path,
        force=True,
        channels=[path_to_url(str(repo_a)), "mygroup"] if member_first else ["mygroup"],
        channel_priority="strict",
        custom_multichannels={
            "mygroup": [path_to_url(str(repo_a)), path_to_url(str(repo_b))],
        },
    )

    process = conda_subprocess(
        "create",
        "--dry-run",
        "--json",
        "--solver=rattler",
        spec,
        env=isolated_condarc_env,
    )
    result = json.loads(process.stdout)
    assert result["success"] is True
    (record,) = (pkg for pkg in result["actions"]["LINK"] if pkg["name"] == "test-package")
    # The members share the multichannel's tier, so the best build wins; a
    # build that only exists in one member is still selectable.
    assert record["build_number"] == expected_build


def test_channel_qualified_dependency_is_binding(
    tmp_path: Path,
    conda_cli: CondaCLIFixture,
    path_factory: PathFactoryFixture,
) -> None:
    # #242: dependency names a channel
    high, low = tmp_path / "high", tmp_path / "low"
    _make_noarch_package(high, "zlib", "2.0")
    _make_noarch_package(low, "zlib", "1.0")
    _make_noarch_package(high, "foo", "1.0", depends=(f"{path_to_url(str(low))}::zlib",))

    stdout, _, _ = conda_cli(
        "create",
        f"--prefix={path_factory()}",
        "--solver=rattler",
        "--json",
        "--dry-run",
        "--override-channels",
        f"--channel={high}",
        f"--channel={low}",
        "foo",
        raises=DryRunExit,
    )
    linked = {pkg["name"]: pkg for pkg in json.loads(stdout)["actions"]["LINK"]}
    assert linked["zlib"]["version"] == "1.0"
    assert linked["zlib"]["channel"].endswith("low")


def test_custom_multichannels_member_priority(
    tmp_path: Path,
    isolated_condarc_env: dict[str, str],
) -> None:
    """
    Listing a member of a custom multichannel on its own must not pull the
    whole multichannel to that position: with strict priority and the channel
    list [hotfix, defaults, internal{approved, hotfix}], 'requests' comes from
    'defaults' (2.0), not from 'approved' (2.5).
    https://github.com/conda/conda-rattler-solver/pull/182#issuecomment-6475380055
    """
    approved = tmp_path / "approved"
    hotfix = tmp_path / "hotfix"
    defaults = tmp_path / "defaults_local"
    _make_noarch_package(approved, "requests", "2.5")
    _make_noarch_package(hotfix, "openssl", "3.0.9")
    _make_noarch_package(defaults, "requests", "2.0")

    write_env_config(
        tmp_path,
        force=True,
        channels=[path_to_url(str(hotfix)), path_to_url(str(defaults)), "internal"],
        channel_priority="strict",
        custom_multichannels={
            "internal": [path_to_url(str(approved)), path_to_url(str(hotfix))],
        },
        default_channels=[path_to_url(str(defaults))],
    )

    process = conda_subprocess(
        "create",
        "--dry-run",
        "--json",
        "--solver=rattler",
        "requests",
        env=isolated_condarc_env,
    )
    result = json.loads(process.stdout)
    assert result["success"] is True
    (record,) = (pkg for pkg in result["actions"]["LINK"] if pkg["name"] == "requests")
    assert record["version"] == "2.0"
    # The channel name is context-dependent (conda resolves nested local
    # channels relative to registered locations), so assert on the channel
    # identity rather than an exact string.
    assert record["channel"].endswith("defaults_local")

    # A group-qualified spec matches the first run the package name is
    # encountered in, so 'internal::openssl' resolves from the 'hotfix' member.
    process = conda_subprocess(
        "create",
        "--dry-run",
        "--json",
        "--solver=rattler",
        "internal::openssl",
        env=isolated_condarc_env,
    )
    result = json.loads(process.stdout)
    assert result["success"] is True
    (record,) = (pkg for pkg in result["actions"]["LINK"] if pkg["name"] == "openssl")
    assert record["version"] == "3.0.9"
    assert record["channel"].endswith("hotfix")
    assert "approved" not in record["channel"]


@pytest.mark.parametrize("pin_new_app", [False, True])
def test_custom_multichannel_update(
    tmp_path: Path,
    pin_new_app: bool,
    isolated_condarc_env: dict[str, str],
) -> None:
    """Grouped update sources retain build floors unless a pin requires a downgrade."""
    dependencies = tmp_path / "dependencies"
    applications = tmp_path / "applications"
    _make_noarch_package(dependencies, "dep", "1.0", build="2", build_number=2)
    _make_noarch_package(applications, "app", "1.0", depends=("dep 1.0 2",))

    write_env_config(
        tmp_path,
        force=True,
        channels=["mygroup"],
        channel_priority="strict",
        custom_multichannels={
            "mygroup": [path_to_url(str(dependencies)), path_to_url(str(applications))],
        },
    )
    prefix = tmp_path / "env"
    args = (
        "--solver=rattler",
        "--override-channels",
        "--channel=mygroup",
        f"--prefix={prefix}",
        "--yes",
    )
    conda_subprocess("create", "mygroup::app", *args, env=isolated_condarc_env)

    _make_noarch_package(dependencies, "dep", "1.0", build="0")
    _make_noarch_package(applications, "app", "2.0", depends=("dep 1.0 0",))
    if pin_new_app:
        (prefix / "conda-meta" / "pinned").write_text("app >=2\n")
    conda_subprocess("update", "--all", *args, env=isolated_condarc_env)

    records = PrefixData(prefix)
    assert records.get("app").version == ("2.0" if pin_new_app else "1.0")
    assert records.get("dep").build_number == (0 if pin_new_app else 2)


def test_nameless_channel(
    http_server_auth_none: str,  # noqa: F811
    conda_cli: CondaCLIFixture,
    tmp_path: Path,
):
    out, err, rc = conda_cli(
        "create",
        f"--prefix={tmp_path}",
        "--solver=rattler",
        "--yes",
        "--override-channels",
        f"--channel={http_server_auth_none}",
        "test-package",
    )
    print(out)
    print(err, file=sys.stderr)
    assert not rc
    out, err, rc = conda_cli(
        "install",
        f"--prefix={tmp_path}",
        "--solver=rattler",
        "--yes",
        f"--channel={http_server_auth_none}",
        "zlib",
    )
    print(out)
    print(err, file=sys.stderr)
    assert not rc


def test_unknown_channels_do_not_crash(tmp_env: TmpEnvFixture, conda_cli: CondaCLIFixture) -> None:
    """https://github.com/conda/conda-libmamba-solver/issues/418"""
    DATA = Path(__file__).parent / "data"
    test_pkg = DATA / "mamba_repo" / "noarch" / "test-package-0.1-0.tar.bz2"
    with tmp_env("ca-certificates") as prefix:
        # copy pkg to a new non-channel-like location without repodata around to obtain
        # '<unknown>' channel and reproduce the issue
        temp_pkg = Path(prefix, "test-package-0.1-0.tar.bz2")
        shutil.copy(test_pkg, temp_pkg)
        conda_cli("install", f"--prefix={prefix}", temp_pkg, "--yes")
        assert package_is_installed(prefix, "test-package")
        conda_cli("install", f"--prefix={prefix}", "zlib", "--yes")
        assert package_is_installed(prefix, "zlib")


@pytest.mark.skipif(not on_linux, reason="Only run on Linux")
def test_use_cache_works_offline_fresh_install_keep(tmp_path):
    """
    https://github.com/conda/conda-libmamba-solver/issues/396

    constructor installers have a `-k` switch (keep) to leave the
    pkgs/ cache prepopulated. Offline updating from the cache should be a
    harmless no-op, not a hard crash.
    """
    miniforge_url = (
        "https://github.com/conda-forge/miniforge/releases/"
        f"latest/download/Miniforge3-Linux-{os.uname().machine}.sh"
    )
    urlretrieve(miniforge_url, tmp_path / "miniforge.sh")
    # bkfp: batch, keep, force, prefix
    check_call(["bash", str(tmp_path / "miniforge.sh"), "-bkfp", tmp_path / "miniforge"])
    env = os.environ.copy()
    env["CONDA_ROOT_PREFIX"] = str(tmp_path / "miniforge")
    env["CONDA_PKGS_DIRS"] = str(tmp_path / "miniforge" / "pkgs")
    env["CONDA_ENVS_DIRS"] = str(tmp_path / "miniforge" / "envs")
    env["HOME"] = str(tmp_path)  # ignore ~/.condarc
    args = (
        "update",
        "-p",
        tmp_path / "miniforge",
        "--all",
        "--dry-run",
        "--override-channels",
        "--channel=conda-forge",
    )
    kwargs = {"capture_output": False, "check": True, "env": env}
    conda_subprocess(*args, "--offline", **kwargs)
    conda_subprocess(*args, "--use-index-cache", **kwargs)
    conda_subprocess(*args, "--offline", "--use-index-cache", **kwargs)

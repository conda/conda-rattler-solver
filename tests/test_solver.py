# Copyright (C) 2022 Anaconda, Inc
# Copyright (C) 2023 conda
# SPDX-License-Identifier: BSD-3-Clause
from __future__ import annotations

import bz2
import importlib.util
import inspect
import io
import json
import os
import shutil
import sys
import tarfile
from http.server import SimpleHTTPRequestHandler
from itertools import chain, permutations, repeat
from pathlib import Path
from subprocess import run
from textwrap import dedent
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
import rattler
from conda._private.shards import ShardLike
from conda.base.constants import DEFAULT_CHANNELS, UpdateModifier
from conda.base.context import context, reset_context
from conda.common.compat import on_linux, on_mac, on_win
from conda.core.exclude_newer import ExcludeNewerPolicy
from conda.core.prefix_data import PrefixData
from conda.exceptions import (
    DryRunExit,
    PackagesNotFoundError,
    SpecsConfigurationConflictError,
    UnsatisfiableError,
)
from conda.gateways.shards import build_repodata_subset
from conda.models.channel import Channel
from conda.models.enums import NoarchType
from conda.models.match_spec import MatchSpec
from conda.models.records import PrefixRecord
from conda.testing.integration import package_is_installed
from conda.testing.solver_helpers import SolverTests
from packaging.version import Version
from rattler.exceptions import SolverError as RattlerSolverError

from conda_rattler_solver.exceptions import RattlerUnsatisfiableError
from conda_rattler_solver.index import RattlerIndexHelper
from conda_rattler_solver.solver import RattlerSolver as Solver
from conda_rattler_solver.state import SolverInputState, SolverOutputState
from conda_rattler_solver.utils import empty_repodata_dict

from .utils import conda_subprocess

if TYPE_CHECKING:
    from os import PathLike

    from conda.testing.fixtures import (
        CondaCLIFixture,
        HttpTestServerFixture,
        PipCLIFixture,
        TmpEnvFixture,
    )
    from pytest import FixtureRequest, MonkeyPatch
    from pytest_benchmark.fixture import BenchmarkFixture

HERE = Path(__file__).parent
DATA = HERE / "data"


def _make_noarch_package(
    channel_dir: Path,
    name: str,
    version: str,
    build: str = "0",
    build_number: int = 0,
    depends: tuple[str, ...] = (),
    extra_depends: dict[str, list[str]] | None = None,
) -> None:
    """
    Write a minimal (content-free) noarch package tarball into ``channel_dir / "noarch"``,
    for use as a throwaway local channel in tests that only care about dependency resolution.
    """
    noarch_dir = channel_dir / "noarch"
    noarch_dir.mkdir(parents=True, exist_ok=True)
    fn = f"{name}-{version}-{build}.tar.bz2"
    index_json = {
        "arch": None,
        "build": build,
        "build_number": build_number,
        "depends": list(depends),
        "name": name,
        "noarch": "generic",
        "platform": None,
        "subdir": "noarch",
        "timestamp": 1700000000000,
        "version": version,
    }
    if extra_depends:
        index_json["extra_depends"] = extra_depends
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for relpath, payload in (
            ("info/index.json", json.dumps(index_json).encode()),
            ("info/paths.json", json.dumps({"paths": [], "paths_version": 1}).encode()),
        ):
            info = tarfile.TarInfo(relpath)
            info.size = len(payload)
            tar.addfile(info, io.BytesIO(payload))
    (noarch_dir / fn).write_bytes(bz2.compress(buf.getvalue()))
    index_json["size"] = (noarch_dir / fn).stat().st_size

    repodata_path = noarch_dir / "repodata.json"
    repodata = (
        json.loads(repodata_path.read_text())
        if repodata_path.is_file()
        else {"info": {"subdir": "noarch"}, "packages": {}, "packages.conda": {}}
    )
    repodata["packages"][fn] = index_json
    repodata_path.write_text(json.dumps(repodata))


def _conda_prefix_with_older_channel_conda(
    tmp_path: Path, monkeypatch: MonkeyPatch, installed_version: str = "26.11.0"
) -> tuple[Path, Path]:
    """A local channel with conda 26.10.0 and a prefix running a newer conda."""
    channel = tmp_path / "channel"
    _make_noarch_package(channel, "conda", "26.10.0")
    _make_noarch_package(channel, "fzf", "1.0")
    _make_noarch_package(channel, "fzf", "2.0", depends=("conda <26.11.0",))
    prefix = tmp_path / "env"
    filename = f"conda-{installed_version}-0.tar.bz2"
    PrefixData(prefix)._prefix_records["conda"] = PrefixRecord(
        name="conda",
        version=installed_version,
        build="0",
        build_number=0,
        channel="https://removed.example.invalid/noarch",
        subdir="noarch",
        fn=filename,
        url=f"https://removed.example.invalid/noarch/{filename}",
    )
    monkeypatch.setattr(
        "conda_rattler_solver.state.paths_equal",
        lambda prefix_path, other: Path(prefix_path) == prefix and other == context.conda_prefix,
    )
    return channel, prefix


@pytest.mark.parametrize("command", ["install", "update"])
def test_conda_downgrade_is_allowed_with_explicit_version(
    tmp_path: Path, monkeypatch: MonkeyPatch, command: str
) -> None:
    channel, prefix = _conda_prefix_with_older_channel_conda(tmp_path, monkeypatch)

    solver = Solver(
        prefix=prefix,
        channels=[Channel(channel.as_uri())],
        subdirs=("noarch",),
        specs_to_add=["conda=26.10.0"],
        command=command,
    )
    records = {record.name: record for record in solver.solve_final_state()}

    assert records["conda"].version == "26.10.0"


@pytest.mark.parametrize("installed_version", ["26.11.0", "26.10.0.92+g3980f4d35"])
@pytest.mark.parametrize(
    "command,update_modifier",
    [("install", UpdateModifier.UPDATE_SPECS), ("update", UpdateModifier.UPDATE_ALL)],
)
def test_conda_is_not_downgraded_implicitly(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
    installed_version: str,
    command: str,
    update_modifier: UpdateModifier,
) -> None:
    """The installed conda stays even when the channel only has an older one (#274)."""
    channel, prefix = _conda_prefix_with_older_channel_conda(
        tmp_path, monkeypatch, installed_version
    )

    solver = Solver(
        prefix=prefix,
        channels=[Channel(channel.as_uri())],
        subdirs=("noarch",),
        specs_to_add=["fzf"] if command == "install" else [],
        command=command,
    )
    records = {
        record.name: record for record in solver.solve_final_state(update_modifier=update_modifier)
    }

    assert records["conda"].version == installed_version


def _remove_plug_from_running_conda(
    tmp_path: Path, monkeypatch: MonkeyPatch, history: bool = True, pin: str = ""
) -> Solver:
    """Remove plug from a prefix running conda 26.11.0, which depends on plug."""
    channel = tmp_path / "channel"
    _make_noarch_package(channel, "conda", "26.10.0")
    _make_noarch_package(channel, "plug", "1.0")
    prefix = tmp_path / "env"
    (prefix / "conda-meta").mkdir(parents=True)
    if history:
        (prefix / "conda-meta" / "history").write_text(
            "==> 2026-01-01 00:00:00 <==\n# cmd: conda install conda\n# update specs: ['conda']\n"
        )
    if pin:
        (prefix / "conda-meta" / "pinned").write_text(f"{pin}\n")
    for name, version, depends in (("conda", "26.11.0", ["plug"]), ("plug", "1.0", [])):
        filename = f"{name}-{version}-0.tar.bz2"
        PrefixData(prefix)._prefix_records[name] = PrefixRecord(
            name=name,
            version=version,
            build="0",
            build_number=0,
            depends=depends,
            channel="https://removed.example.invalid/noarch",
            subdir="noarch",
            fn=filename,
            url=f"https://removed.example.invalid/noarch/{filename}",
        )
    monkeypatch.setattr(
        "conda_rattler_solver.state.paths_equal",
        lambda prefix_path, other: Path(prefix_path) == prefix and other == context.conda_prefix,
    )
    return Solver(
        prefix=prefix,
        channels=[Channel(channel.as_uri())],
        subdirs=("noarch",),
        specs_to_remove=["plug"],
        command="remove",
    )


@pytest.mark.parametrize("history", [True, False])
def test_remove_keeps_running_conda(
    tmp_path: Path, monkeypatch: MonkeyPatch, history: bool
) -> None:
    """Removing a dependency of the running conda fails instead of dropping it (#288)."""
    solver = _remove_plug_from_running_conda(tmp_path, monkeypatch, history)

    with pytest.raises(RattlerUnsatisfiableError):
        solver.solve_final_state()


@pytest.mark.parametrize("history", [True, False])
def test_remove_follows_pin_that_rejects_running_conda(
    tmp_path: Path, monkeypatch: MonkeyPatch, history: bool
) -> None:
    solver = _remove_plug_from_running_conda(
        tmp_path, monkeypatch, history=history, pin="conda <26.11"
    )

    records = {record.name: record.version for record in solver.solve_final_state()}

    assert records == {"conda": "26.10.0"}


@pytest.mark.usefixtures("reset_conda_context", "temp_package_cache")
def test_remove_without_channels(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
    conda_cli: CondaCLIFixture,
) -> None:
    """Installed dependencies stay candidates on remove with no channels (#273).

    Covers both an aggressive-update dependency (openssl) and a locked,
    non-aggressive dependency (libfoo), which are kept from installed records only.
    """
    channel = tmp_path / "channel"
    _make_noarch_package(channel, "openssl", "1.0")
    _make_noarch_package(channel, "libfoo", "1.0")
    _make_noarch_package(channel, "app", "1.0", depends=("openssl", "libfoo"))
    _make_noarch_package(channel, "numpy", "1.0")
    prefix = tmp_path / "env"
    condarc = tmp_path / ".condarc"
    condarc.write_text("channels: []  #!final\naggressive_update_packages: [openssl]  #!final\n")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("CONDARC", str(condarc))
    monkeypatch.delenv("CONDA_CHANNELS", raising=False)
    conda_cli(
        "create",
        f"--prefix={prefix}",
        "--solver=rattler",
        "--yes",
        "--override-channels",
        f"--channel={channel}",
        "app",
        "numpy",
    )

    config, _, _ = conda_cli("config", "--show", "channels", "--json")
    assert json.loads(config)["channels"] == []

    out, _, _ = conda_cli(
        "remove",
        f"--prefix={prefix}",
        "--solver=rattler",
        "--dry-run",
        "--json",
        "numpy",
        raises=DryRunExit,
    )

    result = json.loads(out)
    unlinked = {pkg["name"] for pkg in result["actions"].get("UNLINK", [])}
    assert unlinked == {"numpy"}
    assert not result["actions"].get("LINK")
    assert package_is_installed(prefix, "libfoo")


class TestRattlerSolver(SolverTests):
    @property
    def solver_class(self) -> type[Solver]:
        return Solver

    @property
    def tests_to_skip(self):
        return {
            "conda-rattler-solver does not support features": [
                "test_iopro_mkl",
                "test_iopro_nomkl",
                "test_mkl",
                "test_accelerate",
                "test_scipy_mkl",
                "test_pseudo_boolean",
                "test_no_features",
                "test_surplus_features_1",
                "test_surplus_features_2",
                "test_remove",
                # this one below only fails reliably on windows;
                # it passes Linux on CI, but not locally?
                "test_unintentional_feature_downgrade",
            ],
        }


def test_solver_declares_exclude_newer_support() -> None:
    assert Solver.supports_exclude_newer_global is True
    assert Solver.supports_exclude_newer_channel is True
    assert Solver.supports_exclude_newer_package is True


def test_global_exclude_newer_uses_indexed_time_and_keeps_unknown_time(tmp_path: Path) -> None:
    now = 1_700_000_000
    day = 86_400
    channel_dir = tmp_path / "channel" / "noarch"
    channel_dir.mkdir(parents=True)
    records = {}
    for version, indexed_timestamp in (("1.0", now - 2 * day), ("2.0", now), ("3.0", None)):
        record = {
            "name": "policy-test",
            "version": version,
            "build": "0",
            "build_number": 0,
            "depends": [],
            "subdir": "noarch",
            "noarch": "generic",
        }
        if indexed_timestamp is not None:
            record["timestamp"] = (now - 2 * day) * 1000
            record["indexed_timestamp"] = indexed_timestamp * 1000
        records[f"policy-test-{version}-0.tar.bz2"] = record
    (channel_dir / "repodata.json").write_text(
        json.dumps({"info": {"subdir": "noarch"}, "packages": records, "packages.conda": {}})
    )

    policy = ExcludeNewerPolicy(global_cutoff=now - day)
    prefix = tmp_path / "env"
    solver = Solver(
        prefix=prefix,
        channels=(Channel(str(channel_dir.parent)),),
        subdirs=("noarch",),
        specs_to_add=("policy-test",),
    )
    solver.exclude_newer_policy = policy
    in_state = SolverInputState(prefix, requested=("policy-test",))
    out_state = SolverOutputState(solver_input_state=in_state)
    index = RattlerIndexHelper(
        channels=(Channel(str(channel_dir.parent)),),
        subdirs=("noarch",),
        exclude_newer_policy=policy,
    )

    solution = solver._solve_attempt(in_state, out_state, index)

    assert isinstance(solution, list)
    assert [(record.name.source, str(record.version)) for record in solution] == [
        ("policy-test", "3.0")
    ]
    # rattler applied the cutoff; the index still holds every record.
    assert index.exclude_newer_cutoff is not None
    assert {record.version for record in index.search("policy-test")} == {"1.0", "2.0", "3.0"}
    old_record = next(index.search("policy-test=1.0"))
    assert old_record.get("indexed_timestamp") == now - 2 * day

    old_solver = Solver(
        prefix=prefix,
        channels=(Channel(str(channel_dir.parent)),),
        subdirs=("noarch",),
        specs_to_add=("policy-test=1.0",),
    )
    old_solver.exclude_newer_policy = policy
    old_in_state = SolverInputState(prefix, requested=("policy-test=1.0",))
    old_out_state = SolverOutputState(solver_input_state=old_in_state)
    old_out_state = old_solver._solving_loop(old_in_state, old_out_state, index)
    assert old_out_state.records["policy-test"].get("indexed_timestamp") == now - 2 * day


@pytest.mark.parametrize(
    "policy",
    [
        ExcludeNewerPolicy(global_cutoff=1_700_000_000 - 86_400),
        ExcludeNewerPolicy.from_values("", {"keep": "1d", "other": "1d"}, now=1_700_000_000),
    ],
    ids=["rattler-cutoff", "python-filter"],
)
def test_exclude_newer_keeps_installed_records_past_cutoff(
    tmp_path: Path, policy: ExcludeNewerPolicy
) -> None:
    """The cutoff applies to new records only; an installed package past it stays."""
    now = 1_700_000_000
    day = 86_400
    channel_dir = tmp_path / "channel" / "noarch"
    channel_dir.mkdir(parents=True)
    records = {
        f"{name}-{version}-0.tar.bz2": {
            "name": name,
            "version": version,
            "build": "0",
            "build_number": 0,
            "depends": [],
            "subdir": "noarch",
            "noarch": "generic",
            "timestamp": indexed_timestamp * 1000,
            "indexed_timestamp": indexed_timestamp * 1000,
        }
        for name in ("keep", "other")
        for version, indexed_timestamp in (("1.0", now - 2 * day), ("2.0", now))
    }
    (channel_dir / "repodata.json").write_text(
        json.dumps({"info": {"subdir": "noarch"}, "packages": records, "packages.conda": {}})
    )
    prefix = tmp_path / "env"
    (prefix / "conda-meta").mkdir(parents=True)
    PrefixData(prefix)._prefix_records["keep"] = PrefixRecord(
        name="keep",
        version="2.0",
        build="0",
        build_number=0,
        depends=[],
        channel=channel_dir.parent.as_uri(),
        subdir="noarch",
        fn="keep-2.0-0.tar.bz2",
        url=f"{channel_dir.as_uri()}/keep-2.0-0.tar.bz2",
        timestamp=now,
        indexed_timestamp=now,
    )
    channels = (Channel(str(channel_dir.parent)),)
    solver = Solver(prefix=prefix, channels=channels, subdirs=("noarch",), specs_to_add=("other",))
    solver.exclude_newer_policy = policy
    in_state = SolverInputState(prefix, requested=("other",))
    out_state = SolverOutputState(solver_input_state=in_state)
    index = RattlerIndexHelper(channels=channels, subdirs=("noarch",), exclude_newer_policy=policy)

    solution = solver._solve_attempt(in_state, out_state, index)

    assert isinstance(solution, list)
    assert {record.name.source: str(record.version) for record in solution} == {
        "keep": "2.0",
        "other": "1.0",
    }
    # conda links exported records as-is, so the kept record keeps its timestamps.
    (kept,) = (record for record in solution if record.name.source == "keep")
    assert kept.indexed_timestamp.timestamp() == kept.timestamp.timestamp() == now


def test_python_downgrade_reinstalls_noarch_packages(
    tmp_env: TmpEnvFixture,
    conda_cli: CondaCLIFixture,
    pip_cli: PipCLIFixture,
) -> None:
    """
    Reported in https://github.com/conda/conda/issues/11346

    See also test_create::test_noarch_python_package_reinstall_on_pyver_change
    in conda/conda test suite. Note that we use conda-forge here deliberately;
    defaults at the time of writing (March 2022) packages pip as a non-noarch
    build, which means it has a different name across Python versions. conda-forge
    uses noarch here, so the package is the same across Python versions. Probably
    why upstream didn't catch this error before.
    """
    with tmp_env(
        "--override-channels",
        "--channel=conda-forge",
        "--solver=rattler",
        "pip",
        "python=3.15",
    ) as prefix:
        assert PrefixData(prefix).get("python").version.startswith("3.15")
        pip_record = PrefixData(prefix).get("pip")
        assert pip_record.noarch == NoarchType.python
        _, err, rc = pip_cli("--version", prefix=prefix)
        assert rc == 0, err

        conda_cli(
            "install",
            f"--prefix={prefix}",
            "--solver=rattler",
            "--override-channels",
            "--channel=conda-forge",
            "python=3.14",
            "--yes",
        )
        PrefixData._cache_.clear()
        assert PrefixData(prefix).get("python").version.startswith("3.14")
        assert PrefixData(prefix).get("pip") == pip_record
        _, err, rc = pip_cli("--version", prefix=prefix)
        assert rc == 0, err


@pytest.mark.usefixtures("reset_conda_context")
def test_defaults_specs_work(conda_cli: CondaCLIFixture, monkeypatch: MonkeyPatch) -> None:
    """
    See https://github.com/conda/conda-libmamba-solver/issues/173

    defaults is secretly (main, r and msys2), and repos are built using those
    actual channels. The channels are grouped in a 'rattler.MultiSource', so
    'defaults::-style specs match any of its members. Member names work too:
    conda canonicalizes them to the multichannel name ('pkgs/main::' becomes
    'defaults::') before the specs reach the solver.
    """
    monkeypatch.setitem(context.__dict__, "_default_channels", DEFAULT_CHANNELS)
    out, err, rc = conda_cli(
        "create",
        "--dry-run",
        "--json",
        "--solver=rattler",
        "--override-channels",
        "--channel=conda-forge",
        "python=3.14",
        "defaults::libarchive",
        raises=DryRunExit,
    )
    data = json.loads(out)
    assert data.get("success") is True
    for link in data["actions"]["LINK"]:
        if link["name"] == "libarchive":
            assert link["channel"] in ("defaults", "pkgs/main")
            break
    else:
        raise AssertionError("libarchive not found in LINK actions")

    out, err, rc = conda_cli(
        "create",
        "--dry-run",
        "--json",
        "--solver=rattler",
        "--override-channels",
        "--channel=conda-forge",
        "pkgs/main::python=3.14",
        raises=DryRunExit,
    )
    data = json.loads(out)
    assert data.get("success") is True
    for link in data["actions"]["LINK"]:
        if link["name"] == "python":
            assert link["channel"] in ("defaults", "pkgs/main")
            break
    else:
        raise AssertionError("python not found in LINK actions")


def test_channel_history_survives_package_base_url(tmp_path, tmp_env):
    from conda.core.subdir_data import SubdirData
    from conda.history import History

    channel = tmp_path / "channel"
    _make_noarch_package(channel, "demo", "1.0")
    _make_noarch_package(channel, "other", "1.0", depends=("demo >=2",))
    requested = MatchSpec(f"{channel.as_uri()}::demo")
    with tmp_env(
        str(requested),
        "--solver=rattler",
        "--override-channels",
        f"--channel={channel}",
    ) as prefix:
        assert History(prefix).get_requested_specs_map()["demo"].get_raw_value("channel")
        _make_noarch_package(channel, "demo", "2.0")
        repodata = channel / "noarch" / "repodata.json"
        data = json.loads(repodata.read_text())
        data["info"]["base_url"] = "https://cdn.example.test/packages/noarch/"
        data["repodata_version"] = 2
        repodata.write_text(json.dumps(data))
        SubdirData._cache_.clear()

        solver = Solver(
            prefix=prefix,
            channels=[Channel(channel.as_uri())],
            subdirs=("noarch",),
            specs_to_add=["other"],
        )
        records = {record.name: record for record in solver.solve_final_state()}

        assert records["demo"].version == "2.0"
        assert not solver.neutered_specs
        assert requested.match(records["demo"])
        assert records["other"].url == (
            "https://cdn.example.test/packages/noarch/other-1.0-0.tar.bz2"
        )


def test_determinism(tmpdir):
    "Based on https://github.com/conda/conda-libmamba-solver/issues/75"
    env = os.environ.copy()
    env.pop("PYTHONHASHSEED", None)
    env["CONDA_PKGS_DIRS"] = str(tmpdir / "pkgs")
    installed_bokeh_versions = []
    # conda-forge lacks bokeh's compiled dependencies on win-arm64.
    channel = (
        "https://repo.anaconda.com/pkgs/main" if context.subdir == "win-arm64" else "conda-forge"
    )
    common_args = (
        sys.executable,
        "-mconda",
        "create",
        "--name=unused",
        "--dry-run",
        "--yes",
        "--json",
        "--solver=rattler",
        f"--channel={channel}",
        "--override-channels",
    )
    pkgs = ("python=3.14", "bokeh", "hvplot")
    # Two things being tested in the same loop:
    # - Repeated attempts of the same input should give the same result
    # - Input order (from the user side) should not matter, and should give the same result
    for i, pkg_list in enumerate(chain(repeat(pkgs, 10), permutations(pkgs, len(pkgs)))):
        offline = ("--offline",) if i else ()
        process = run([*common_args, *offline, *pkg_list], env=env, text=True, capture_output=True)
        if process.returncode:
            print("Attempt:", i)
            print(process.stdout)
            print(process.stderr, file=sys.stderr)
            process.check_returncode()
        data = json.loads(process.stdout)
        assert data["success"] is True
        for pkg in data["actions"]["LINK"]:
            if pkg["name"] == "bokeh":
                installed_bokeh_versions.append(pkg["version"])
                break
        else:
            raise AssertionError("Didn't find bokeh!")
    assert len(set(installed_bokeh_versions)) == 1


def test_update_from_latest_not_downgrade(
    tmp_env: TmpEnvFixture,
    conda_cli: CondaCLIFixture,
) -> None:
    """Based on two issues where an upgrade caused a downgrade in a given package

    Suppose we have two python versions 3.11.2 and 3.11.3. The bug is when:
    $ conda install python | grep python
    python 3.11.3
    $ conda update python | grep python
    python 3.11.2

    Update should not downgrade the package
     - https://github.com/conda/conda-libmamba-solver/issues/71
     - https://github.com/conda/conda-libmamba-solver/issues/156
    """
    with tmp_env(
        "--override-channels",
        "--channel=conda-forge",
        "--solver=rattler",
        "python",
    ) as prefix:
        original_python = PrefixData(prefix).get("python")
        conda_cli(
            "update",
            f"--prefix={prefix}",
            "--solver=rattler",
            "--override-channels",
            "--channel=conda-forge",
            "python",
        )
        update_python = PrefixData(prefix).get("python")
        assert original_python.version == update_python.version


def test_update_deps_upgrades_dependencies(
    tmp_env: TmpEnvFixture,
    conda_cli: CondaCLIFixture,
    tmp_path: Path,
) -> None:
    channel = tmp_path / "channel"
    _make_noarch_package(channel, "dep", "1.0")
    _make_noarch_package(channel, "app", "1.0", depends=("dep >=1",))
    args = ("--override-channels", f"--channel={channel}", "--solver=rattler")
    with tmp_env("app", *args) as prefix:
        _make_noarch_package(channel, "dep", "2.0")

        out, _, _ = conda_cli(
            "update", "app", "--update-deps", f"--prefix={prefix}", *args, "--yes"
        )

        PrefixData._cache_.clear()
        records = PrefixData(prefix)
        assert records.get("app").version == "1.0"
        assert records.get("dep").version == "2.0"
        # The recursive --update-deps solve runs inside this one without its own output.
        assert out.count("Collecting package metadata") == 1
        assert out.count("Solving environment") == 1


@pytest.mark.parametrize(
    "command,spec,expected_version",
    [("update", "app", "3.0"), ("install", "app=1.0", "1.0")],
)
def test_update_deps_does_not_downgrade_unless_requested(
    tmp_env: TmpEnvFixture,
    conda_cli: CondaCLIFixture,
    tmp_path: Path,
    command: str,
    spec: str,
    expected_version: str,
) -> None:
    channel = tmp_path / "channel"
    _make_noarch_package(channel, "runtime", "1.0")
    _make_noarch_package(channel, "plugin", "2.0", depends=("runtime >=1,<2",))
    _make_noarch_package(channel, "app", "2.0", depends=("plugin >=2",))
    args = ("--override-channels", f"--channel={channel}", "--solver=rattler")
    with tmp_env("app", *args) as prefix:
        _make_noarch_package(channel, "runtime", "2.0")
        _make_noarch_package(channel, "plugin", "1.0", depends=("runtime >=1",))
        _make_noarch_package(channel, "app", "1.0", depends=("plugin >=1",))
        _make_noarch_package(channel, "app", "3.0", depends=("plugin >=2",))

        conda_cli(command, spec, "--update-deps", f"--prefix={prefix}", *args, "--yes")

        PrefixData._cache_.clear()
        assert PrefixData(prefix).get("app").version == expected_version


@pytest.mark.parametrize("update_args", [("--all",), ("libxml2",), ("libxml2", "--update-deps")])
@pytest.mark.parametrize("pin_unrelated", [False, True])
def test_update_does_not_downgrade_installed_builds(
    tmp_env: TmpEnvFixture,
    conda_cli: CondaCLIFixture,
    tmp_path: Path,
    update_args: tuple[str, ...],
    pin_unrelated: bool,
) -> None:
    """Updating libxml2 must not replace gettext with an older build (#126)."""
    channel = tmp_path / "channel"
    _make_noarch_package(channel, "libxml2", "2.15.3")
    _make_noarch_package(
        channel,
        "gettext",
        "0.25.1",
        build="2",
        build_number=2,
        depends=("libxml2 2.15.3.*",),
    )
    args = ("--override-channels", f"--channel={channel}", "--solver=rattler")
    specs = ["gettext", "libxml2"]
    if pin_unrelated:
        _make_noarch_package(channel, "unrelated", "2.0")
        specs.append("unrelated")
    with tmp_env(*specs, *args) as prefix:
        _make_noarch_package(channel, "libxml2", "2.15.4")
        _make_noarch_package(channel, "gettext", "0.25.1", build="0")
        if pin_unrelated:
            _make_noarch_package(channel, "unrelated", "1.0")
            (prefix / "conda-meta" / "pinned").write_text("unrelated <2\n")
        conda_cli("update", f"--prefix={prefix}", *update_args, *args, "--yes")
        PrefixData._cache_.clear()
        records = PrefixData(prefix)
        assert records.get("gettext").build_number == 2
        assert records.get("libxml2").version == "2.15.3"
        if pin_unrelated:
            assert records.get("unrelated").version == "1.0"


@pytest.mark.parametrize("update_args", [("app",), ("--all",), ("app", "--update-deps")])
def test_update_allows_build_downgrade_required_by_pin(
    tmp_env: TmpEnvFixture,
    conda_cli: CondaCLIFixture,
    tmp_path: Path,
    update_args: tuple[str, ...],
) -> None:
    channel = tmp_path / "channel"
    _make_noarch_package(channel, "dep", "1.0", build="2", build_number=2)
    _make_noarch_package(channel, "app", "1.0", depends=("dep 1.0 2",))
    args = ("--override-channels", f"--channel={channel}", "--solver=rattler")
    with tmp_env("app", "dep", *args) as prefix:
        _make_noarch_package(channel, "dep", "1.0", build="0")
        _make_noarch_package(channel, "app", "2.0", depends=("dep 1.0 0",))
        (prefix / "conda-meta" / "pinned").write_text("app >=2\n")

        conda_cli("update", f"--prefix={prefix}", *update_args, *args, "--yes")

        PrefixData._cache_.clear()
        records = PrefixData(prefix)
        assert records.get("app").version == "2.0"
        assert records.get("dep").version == "1.0"
        assert records.get("dep").build_number == 0


def test_update_build_protection_preserves_strict_channel_priority(
    tmp_env: TmpEnvFixture,
    conda_cli: CondaCLIFixture,
    tmp_path: Path,
) -> None:
    high = tmp_path / "high"
    low = tmp_path / "low"
    _make_noarch_package(high, "foo", "1.0", build="0")
    _make_noarch_package(low, "foo", "1.0", build="2", build_number=2)
    args = ("--override-channels", "--solver=rattler", "--strict-channel-priority")
    with tmp_env("foo", f"--channel={low}", *args) as prefix:
        _make_noarch_package(low, "foo", "2.0")
        conda_cli(
            "update",
            "--all",
            f"--prefix={prefix}",
            f"--channel={high}",
            f"--channel={low}",
            *args,
            "--yes",
        )
        PrefixData._cache_.clear()
        retained = PrefixData(prefix).get("foo")
        assert (retained.version, retained.build_number) == ("1.0", 2)


def test_update_keeps_unavailable_installed_build(
    tmp_env: TmpEnvFixture,
    conda_cli: CondaCLIFixture,
    tmp_path: Path,
) -> None:
    channel = tmp_path / "channel"
    _make_noarch_package(channel, "foo", "1.0", build="2", build_number=2)
    args = ("--override-channels", f"--channel={channel}", "--solver=rattler")
    with tmp_env("foo", *args) as prefix:
        (channel / "noarch" / "repodata.json").unlink()
        _make_noarch_package(channel, "foo", "1.0", build="0")
        conda_cli("update", "--all", f"--prefix={prefix}", *args, "--yes")
        PrefixData._cache_.clear()
        assert PrefixData(prefix).get("foo").build_number == 2


@pytest.mark.parametrize("version,build_number", [("1.0", 3), ("2.0", 0)])
def test_update_all_allows_newer_versions_and_builds(
    tmp_env: TmpEnvFixture,
    conda_cli: CondaCLIFixture,
    tmp_path: Path,
    version: str,
    build_number: int,
) -> None:
    channel = tmp_path / "channel"
    _make_noarch_package(channel, "foo", "1.0", build="2", build_number=2)
    args = ("--override-channels", f"--channel={channel}", "--solver=rattler")
    with tmp_env("foo", *args) as prefix:
        _make_noarch_package(
            channel, "foo", version, build=str(build_number), build_number=build_number
        )
        conda_cli("update", "--all", f"--prefix={prefix}", *args, "--yes")
        PrefixData._cache_.clear()
        updated = PrefixData(prefix).get("foo")
        assert (updated.version, updated.build_number) == (version, build_number)


def test_install_allows_explicit_build_downgrade(
    tmp_env: TmpEnvFixture,
    conda_cli: CondaCLIFixture,
    tmp_path: Path,
) -> None:
    channel = tmp_path / "channel"
    _make_noarch_package(channel, "foo", "1.0", build="2", build_number=2)
    args = ("--override-channels", f"--channel={channel}", "--solver=rattler")
    with tmp_env("foo", *args) as prefix:
        _make_noarch_package(channel, "foo", "1.0", build="0")
        conda_cli("install", "foo=1.0=0", f"--prefix={prefix}", *args, "--yes")
        PrefixData._cache_.clear()
        assert PrefixData(prefix).get("foo").build_number == 0


@pytest.mark.parametrize("command", ["install", "update"])
def test_wheel_records_are_solver_candidates(tmp_path: Path, command: str) -> None:
    """
    The channel only has ``foo`` as a wheel. Update solves use ``rattler.solve()``,
    which drops wheels from its sources unless it is given a package format
    selection, so both solve paths have to pass one.
    """
    channel = tmp_path / "channel"
    (channel / "noarch").mkdir(parents=True)
    repodata = empty_repodata_dict("noarch")
    repodata["v3"]["whl"]["foo-1.0-py3_none_any_0"] = {
        "build": "py3_none_any_0",
        "build_number": 0,
        "depends": [],
        "fn": "foo-1.0-py3-none-any.whl",
        "name": "foo",
        "noarch": "python",
        "sha256": "0" * 64,
        "size": 1,
        "subdir": "noarch",
        "timestamp": 1700000000000,
        "url": "https://example.invalid/foo-1.0-py3-none-any.whl",
        "version": "1.0",
    }
    (channel / "noarch" / "repodata.json").write_text(json.dumps(repodata))

    solver = Solver(
        prefix=str(tmp_path / "prefix"),
        channels=[Channel(str(channel))],
        subdirs=("noarch",),
        specs_to_add=("foo",),
        command=command,
    )
    solution = solver.solve_final_state()
    assert [(record.name, record.version) for record in solution] == [("foo", "1.0")]


@pytest.mark.parametrize("extras", [(), ("feature",)])
def test_update_resolves_url_specs_without_network_requests(
    tmp_env: TmpEnvFixture,
    http_test_server: HttpTestServerFixture,
    monkeypatch: MonkeyPatch,
    extras: tuple[str, ...],
) -> None:
    channel = http_test_server.directory
    _make_noarch_package(channel, "foo", "0.5")
    requests = []

    class RecordingHandler(SimpleHTTPRequestHandler):
        def __init__(self, *args, directory=None, **kwargs):
            super().__init__(
                *args,
                directory=directory if directory is not None else str(channel),
                **kwargs,
            )

        def log_request(self, *args):
            requests.append(self.path)
            super().log_request(*args)

    monkeypatch.setattr(http_test_server.server, "RequestHandlerClass", RecordingHandler)
    with tmp_env("foo", "--override-channels", f"--channel={channel}") as prefix:
        # A unique build prevents Rattler's archive cache from hiding a download.
        _make_noarch_package(channel, "foo", "1.0", build=prefix.name)
        _make_noarch_package(channel, "foo", "2.0")
        _make_noarch_package(channel, "bar", "1.0")
        filename = f"foo-1.0-{prefix.name}.tar.bz2"
        repodata_path = channel / "noarch" / "repodata.json"
        repodata = json.loads(repodata_path.read_text())
        repodata["packages"][filename]["extra_depends"] = {"feature": ["bar"]}
        repodata_path.write_text(json.dumps(repodata))
        url = http_test_server.get_url(f"noarch/{filename}")
        requested = (MatchSpec(name="foo", url=url, **({"extras": extras} if extras else {})),)
        solver = Solver(
            prefix=prefix,
            channels=[Channel(http_test_server.url)],
            subdirs=("noarch",),
            specs_to_add=requested,
            command="update",
        )
        in_state = SolverInputState(prefix, requested=requested, command="update")
        out_state = SolverOutputState(solver_input_state=in_state)
        index = RattlerIndexHelper(
            channels=solver.channels, subdirs=("noarch",), in_state=in_state
        )
        requests.clear()
        solution = solver._solve_attempt(in_state, out_state, index)
        assert requests == []
        assert isinstance(solution, list)
        assert {record.name.source: str(record.version) for record in solution} == (
            {"foo": "1.0", "bar": "1.0"} if extras else {"foo": "1.0"}
        )


def test_name_only_update_python_honors_named_package_lock(
    tmp_env: TmpEnvFixture,
) -> None:
    args = ("--override-channels", "--channel=defaults", "--solver=rattler")

    def planned_python_version(prefix: Path, command: str, python_spec: str) -> str:
        installed_version = PrefixData(prefix).get("python").version
        process = conda_subprocess(
            command,
            f"--prefix={prefix}",
            *args,
            "--dry-run",
            "--json",
            python_spec,
        )
        for record in json.loads(process.stdout).get("actions", {}).get("LINK", ()):
            if record["name"] == "python":
                return record["version"]
        return installed_version

    with tmp_env("python=3.13", "conda", *args) as prefix:
        installed_minor = PrefixData(prefix).get("python").version.rsplit(".", 1)[0]
        assert planned_python_version(prefix, "update", "python").startswith(f"{installed_minor}.")
        assert planned_python_version(prefix, "install", "python=3.14").startswith("3.14.")

    with tmp_env("python=3.13", *args) as prefix:
        installed_minor = PrefixData(prefix).get("python").version.rsplit(".", 1)[0]
        assert not planned_python_version(prefix, "update", "python").startswith(
            f"{installed_minor}."
        )


_CLASSIC_FLOATS_PYTHON = {
    "classic": "3.14.0",
    "libmamba": "3.13.1",
    "rattler": "3.13.1",
}


def _record(name, version, depends=(), build="0"):
    return {
        "name": name,
        "version": version,
        "build": build,
        "build_number": 0,
        "depends": list(depends),
        "subdir": context.subdir,
        "timestamp": 0,
        "size": 0,
    }


@pytest.mark.parametrize(
    "scenario,command,special,pin,expected_python",
    [
        pytest.param(
            "unrequested-conda",
            ("update", "python"),
            "conda",
            None,
            _CLASSIC_FLOATS_PYTHON,
            id="keep-minor-allow-patch",
        ),
        pytest.param(
            "explicit-python-pin",
            ("update", "python"),
            "conda",
            "python=3.14",
            "3.14.0",
            id="explicit-pin",
        ),
        pytest.param(
            "update-python-and-conda",
            ("update", "python", "conda"),
            "conda",
            None,
            "3.14.0",
            id="update-python-and-conda",
        ),
        pytest.param(
            "unversioned-python-dependency",
            ("update", "python"),
            "console_shortcut",
            None,
            "3.14.0",
            id="unversioned-python-dependency",
        ),
        pytest.param(
            "explicit-python-install",
            ("install", "python=3.14"),
            "conda",
            None,
            "3.14.0",
            id="explicit-python-install",
        ),
        pytest.param(
            "no-special-package",
            ("update", "python"),
            None,
            None,
            "3.14.0",
            id="no-special-package",
        ),
        pytest.param(
            "transitive-python-dependency",
            ("update", "python"),
            "transitive-conda",
            None,
            _CLASSIC_FLOATS_PYTHON,
            id="transitive-python-dependency",
        ),
        pytest.param(
            "update-transitive-conda",
            ("update", "python", "conda"),
            "transitive-conda",
            None,
            "3.14.0",
            id="update-transitive-conda",
        ),
        pytest.param(
            "update-other-python-dependent-package",
            ("update", "python", "python-consumer"),
            "conda",
            None,
            _CLASSIC_FLOATS_PYTHON,
            id="update-other-python-dependent-package",
        ),
        pytest.param(
            "pinned-consumer-releases-conda",
            ("update", "python", "python-consumer"),
            "conda",
            "python-consumer=2.0",
            "3.14.0",
            id="conflicting-request-releases-conda",
        ),
        pytest.param(
            "conda-not-in-history",
            ("update", "python"),
            "conda",
            "python=3.14",
            "3.14.0",
            id="conda-not-in-history",
        ),
        pytest.param(
            "pinned-special-package",
            ("update", "python"),
            "conda",
            "python=3.14\nconda",
            "3.14.0",
            id="pinned-special-package",
        ),
    ],
)
def test_python_updates_match_reference_solvers(
    tmp_path, scenario, command, special, pin, expected_python
):
    channel = tmp_path / "channel"
    prefix = tmp_path / "prefix"
    metadata = prefix / "conda-meta"
    metadata.mkdir(parents=True)

    available = [
        _record("python", version, build="h_fixture_0_cpython")
        for version in ("3.13.0", "3.13.1", "3.14.0")
    ]
    installed = [available[0]]
    if special == "conda":
        available.extend(
            [
                _record("conda", "1.0", ["python >=3.13,<3.14"], "py313_0"),
                _record("conda", "1.0", ["python >=3.14,<3.15"], "py314_0"),
                _record("conda", "2.0", ["python >=3.14,<3.15"], "py314_0"),
            ]
        )
        installed.append(available[3])
    elif special == "console_shortcut":
        available.append(_record("console_shortcut", "1.0", ["python"]))
        installed.append(available[3])
    elif special == "transitive-conda":
        available.extend(
            [
                _record("conda", "1.0", ["python-helper =1.0"]),
                _record("python-helper", "1.0", ["python >=3.13,<3.14"]),
                _record("conda", "2.0", ["python-helper =2.0"]),
                _record("python-helper", "2.0", ["python >=3.14,<3.15"]),
            ]
        )
        installed.extend(available[3:5])
    if "python-consumer" in command:
        available.extend(
            [
                _record("python-consumer", "1.0", ["python >=3.13"]),
                _record("python-consumer", "2.0", ["python >=3.14"]),
            ]
        )
        installed.append(available[-2])

    def filename(record):
        return f"{record['name']}-{record['version']}-{record['build']}.tar.bz2"

    for subdir in (context.subdir, "noarch"):
        directory = channel / subdir
        directory.mkdir(parents=True)
        packages = {filename(record): record for record in available}
        (directory / "repodata.json").write_text(
            json.dumps(
                {
                    "info": {"subdir": subdir},
                    "packages": packages if subdir == context.subdir else {},
                    "packages.conda": {},
                    "repodata_version": 1,
                }
            )
        )

    for record in installed:
        name = filename(record)
        (metadata / f"{name.removesuffix('.tar.bz2')}.json").write_text(
            json.dumps(
                {
                    **record,
                    "fn": name,
                    "channel": channel.as_uri(),
                    "url": f"{channel.as_uri()}/{context.subdir}/{name}",
                    "files": [],
                }
            )
        )
    specs = [record["name"] for record in installed if record["name"] != "python-helper"]
    specs[0] = "python=3.13"
    if scenario == "conda-not-in-history":
        specs.remove("conda")
    history = ["==> 2026-01-01 00:00:00 <==", "# cmd: conda create", f"# update specs: {specs!r}"]
    history.extend(
        f"+{channel.as_uri()}/{context.subdir}::{filename(record).removesuffix('.tar.bz2')}"
        for record in installed
    )
    (metadata / "history").write_text("\n".join(history) + "\n")
    if pin:
        (metadata / "pinned").write_text(pin + "\n")

    condarc = tmp_path / "condarc"
    condarc.write_text("{}\n")
    env = {
        key: value for key, value in os.environ.items() if not key.startswith(("CONDA_", "MAMBA_"))
    }
    env.update(
        {
            "CONDARC": str(condarc),
            "CONDA_SUBDIR": context.subdir,
            "CONDA_PKGS_DIRS": str(tmp_path / "pkgs"),
            "CONDA_ENVS_PATH": str(tmp_path / "envs"),
            "CONDA_AUTO_UPDATE_CONDA": "false",
            "CONDA_ADD_PIP_AS_PYTHON_DEPENDENCY": "false",
            "CONDA_SAT_SOLVER": "pycosat",
            "CONDA_AGGRESSIVE_UPDATE_PACKAGES": "",
            "CONDA_PINNED_PACKAGES": "",
            "CONDA_REPODATA_USE_ZST": "false",
            "CONDA_REPODATA_USE_SHARDS": "false",
            "CONDA_REPORT_ERRORS": "false",
            "CONDA_NUMBER_CHANNEL_NOTICES": "0",
            "CONDA_ALWAYS_YES": "true",
        }
    )
    original_metadata = {path.name: path.read_bytes() for path in metadata.iterdir()}
    results = {}
    for solver in ("classic", "libmamba", "rattler"):
        process = conda_subprocess(
            command[0],
            "--prefix",
            prefix,
            "--solver",
            solver,
            "--dry-run",
            "--json",
            "--offline",
            "--override-channels",
            "--channel",
            channel.as_uri(),
            "--repodata-fn",
            "repodata.json",
            *command[1:],
            env=env,
            check=False,
        )
        result = json.loads(process.stdout)
        if process.returncode:
            results[solver] = {"error": result.get("exception_name", "UnknownError")}
        else:
            final = {record["name"]: record["version"] for record in installed}
            actions = result.get("actions", {})
            for record in actions.get("UNLINK", []):
                final.pop(record["name"], None)
            final.update({record["name"]: record["version"] for record in actions.get("LINK", [])})
            results[solver] = final
        assert {path.name: path.read_bytes() for path in metadata.iterdir()} == original_metadata

    print(json.dumps({"scenario": scenario, "results": results}, sort_keys=True))
    for solver, result in results.items():
        expected = (
            expected_python[solver] if isinstance(expected_python, dict) else expected_python
        )
        assert result.get("python") == expected, (solver, results)
        assert {record["name"] for record in installed} <= result.keys(), (solver, results)
        if "conda" in command[1:]:
            assert result["conda"] == "2.0", (solver, results)
        if "python-consumer" in command[1:]:
            assert result["python-consumer"] == ("2.0" if expected == "3.14.0" else "1.0"), (
                solver,
                results,
            )


@pytest.mark.parametrize("solver", ["classic", "rattler"])
@pytest.mark.parametrize("include_installed_channel", [False, True])
@pytest.mark.parametrize(
    "package_spec,available_version,expected_version,expected_build",
    [
        pytest.param("ca-certificates", "1.0", "2.0", "low", id="keep-newer-installed"),
        pytest.param("ca-certificates", "3.0", "3.0", "low", id="allow-upgrade"),
        pytest.param("ca-certificates=1.0", "1.0", "1.0", "high", id="explicit-downgrade"),
    ],
)
def test_install_keeps_unrequested_history_packages(
    tmp_env: TmpEnvFixture,
    conda_cli: CondaCLIFixture,
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
    solver: str,
    include_installed_channel: bool,
    package_spec: str,
    available_version: str,
    expected_version: str,
    expected_build: str,
) -> None:
    low = tmp_path / "low"
    high = tmp_path / "high"
    _make_noarch_package(low, "ca-certificates", "2.0")
    _make_noarch_package(low, "app", "1.0", build="low", depends=("ca-certificates >=2",))
    _make_noarch_package(high, "ca-certificates", available_version)
    _make_noarch_package(high, "ca-certificates", "4.0", depends=("__unavailable",))
    _make_noarch_package(high, "app", "1.0", build="high", depends=("ca-certificates >=1",))
    # Override host channel priority to flexible
    monkeypatch.setenv("CONDA_CHANNEL_PRIORITY", "flexible")
    monkeypatch.setenv("CONDA_AGGRESSIVE_UPDATE_PACKAGES", "")
    reset_context()
    args = ("--override-channels", f"--solver={solver}")
    with tmp_env("app", f"--channel={low}", *args) as prefix:
        channels = [f"--channel={high}"]
        if include_installed_channel:
            channels.append(f"--channel={low}")
        conda_cli("install", f"--prefix={prefix}", package_spec, *channels, *args, "--yes")
        PrefixData._cache_.clear()
        installed = PrefixData(prefix)
        assert installed.get("ca-certificates").version == expected_version
        assert installed.get("app").build == expected_build


@pytest.mark.skipif(not on_linux, reason="Linux only")
def test_too_aggressive_update_to_conda_forge_packages(tmp_env: TmpEnvFixture) -> None:
    """
    Comes from report in https://github.com/conda/conda-libmamba-solver/issues/240
    We expect a minimum change to the 'base' environment if we only ask for a single package.
    conda classic would just change a few (<5) packages, but libmamba seemed to upgrade
    EVERYTHING it can to conda-forge.

    In July 2024 this test was updated so it updates ca-certificates instead of libzlib to account
    for differences in how conda-forge and defaults package this library.
    """
    with tmp_env("conda", "python", "--override-channels", "--channel=defaults") as prefix:
        cmd = (
            "install",
            "-p",
            prefix,
            "-c",
            "conda-forge",
            "ca-certificates",
            "--json",
            "--dry-run",
            "-y",
            "-vvv",
        )
        env = os.environ.copy()
        env.pop("CONDA_SOLVER", None)
        # libmamba seems to take these more seriously than conda... by default the aggressive
        # update list is ca-certificates, openssl and certifi. We clear it in this test so we
        # can only test the CLI specs _we_ pass.
        env["CONDA_AGGRESSIVE_UPDATE_PACKAGES"] = ""
        p_classic = conda_subprocess(*cmd, "--solver=classic", explain=True, env=env)
        p_rattler = conda_subprocess(*cmd, "--solver=rattler", explain=True, env=env)
        data_classic = json.loads(p_classic.stdout)
        data_rattler = json.loads(p_rattler.stdout)
        assert (
            len(data_rattler.get("actions", {}).get("LINK", ()))
            <= len(data_classic.get("actions", {}).get("LINK", ()))
            <= 1
        )


@pytest.mark.skipif(context.subdir != "linux-64", reason="Linux-64 only")
def test_pinned_with_cli_build_string(tmp_env: TmpEnvFixture) -> None:
    specs = (
        "scipy=1.7.3=py37hf2a6cf1_0",
        "python=3.7.3",
        "pandas=1.2.5=py37h295c915_0",
    )
    channels = (
        "--override-channels",
        "--channel=conda-forge",
        "--channel=defaults",
    )
    with tmp_env(*specs, *channels) as prefix:
        Path(prefix, "conda-meta").mkdir(exist_ok=True)
        Path(prefix, "conda-meta", "pinned").write_text(
            dedent(
                """
                python ==3.7.3
                pandas ==1.2.5 py37h295c915_0
                scipy ==1.7.3 py37hf2a6cf1_0
                """
            ).lstrip()
        )
        # We ask for the same packages or name-only, it should be compatible
        for valid_specs in (specs, ("python", "pandas", "scipy")):
            p = conda_subprocess(
                "install",
                "-p",
                prefix,
                *valid_specs,
                *channels,
                "--dry-run",
                "--json",
                explain=True,
                check=False,
            )
            data = json.loads(p.stdout)
            assert data.get("success")
            assert data["message"] == "All requested packages already installed."

        # However if we ask for a different version, it should fail
        invalid_specs = ("python=3.8", "pandas=1.2.4", "scipy=1.7.2")
        p = conda_subprocess(
            "install",
            "-p",
            prefix,
            *invalid_specs,
            *channels,
            "--dry-run",
            "--json",
            explain=True,
            check=False,
        )
        data = json.loads(p.stdout)
        assert not data.get("success")
        assert data["exception_name"] == "SpecsConfigurationConflictError"

        non_existing_specs = ("python=0", "pandas=1000", "scipy=24")
        p = conda_subprocess(
            "install",
            "-p",
            prefix,
            *non_existing_specs,
            *channels,
            "--dry-run",
            "--json",
            explain=True,
            check=False,
        )
        data = json.loads(p.stdout)
        assert not data.get("success")
        assert data["exception_name"] in (
            "PackagesNotFoundError",
            "PackagesNotFoundInChannelsError",
        )


@pytest.mark.parametrize(
    "pin,requested,expected_error",
    [
        ("demo >=1", "demo", None),
        ("demo <2", "demo >=2", SpecsConfigurationConflictError),
        ("demo >=3", "demo", PackagesNotFoundError),
    ],
    ids=("compatible", "conflicting", "missing-candidate"),
)
def test_pin_validation_runs_once_per_solve(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
    pin: str,
    requested: str,
    expected_error: type[Exception] | None,
) -> None:
    channel = tmp_path / "channel"
    _make_noarch_package(channel, "demo", "1.0")
    _make_noarch_package(channel, "demo", "2.0")
    prefix = tmp_path / "prefix"
    metadata = prefix / "conda-meta"
    metadata.mkdir(parents=True)
    (metadata / "pinned").write_text(pin + "\n")

    validations = 0
    check_for_pin_conflicts = SolverOutputState.check_for_pin_conflicts

    def count_validation(self, index):
        nonlocal validations
        validations += 1
        return check_for_pin_conflicts(self, index)

    monkeypatch.setattr(SolverOutputState, "check_for_pin_conflicts", count_validation)
    solver = Solver(
        prefix=prefix,
        channels=[Channel(channel.as_uri())],
        subdirs=("noarch",),
        specs_to_add=[requested],
        command="create",
    )

    if expected_error is None:
        solution = solver.solve_final_state()
        assert [(record.name, record.version) for record in solution] == [("demo", "2.0")]
    else:
        with pytest.raises(expected_error) as exc:
            solver.solve_final_state()
        assert exc.value.allow_retry is False
    assert validations == 1

    if expected_error is None:
        (metadata / "pinned").write_text("demo >=3\n")
        with pytest.raises(PackagesNotFoundError) as exc:
            solver.solve_final_state()
        assert exc.value.allow_retry is False
        assert validations == 2


def test_update_build_downgrade_fallback_does_not_revalidate_pins(
    tmp_path: Path,
    tmp_env: TmpEnvFixture,
    monkeypatch: MonkeyPatch,
) -> None:
    from conda.core.subdir_data import SubdirData

    channel = tmp_path / "channel"
    _make_noarch_package(channel, "dep", "1.0", build="2", build_number=2)
    _make_noarch_package(channel, "app", "1.0", depends=("dep 1.0 2",))
    with tmp_env("app", "dep", "--override-channels", f"--channel={channel}") as prefix:
        _make_noarch_package(channel, "dep", "1.0", build="0")
        _make_noarch_package(channel, "app", "2.0", depends=("dep 1.0 0",))
        (prefix / "conda-meta" / "pinned").write_text("app >=2\n")
        SubdirData.clear_cached_local_channel_data()

        validations = 0
        check_for_pin_conflicts = SolverOutputState.check_for_pin_conflicts

        def count_validation(self, index):
            nonlocal validations
            validations += 1
            return check_for_pin_conflicts(self, index)

        monkeypatch.setattr(SolverOutputState, "check_for_pin_conflicts", count_validation)
        solver = Solver(
            prefix=prefix,
            channels=[Channel(channel.as_uri())],
            subdirs=("noarch",),
            specs_to_add=["app"],
            command="update",
        )

        solution = solver.solve_final_state(update_modifier=UpdateModifier.UPDATE_SPECS)
        assert [(record.name, record.version, record.build_number) for record in solution] == [
            ("dep", "1.0", 0),
            ("app", "2.0", 0),
        ]
        assert validations == 1


def test_constraining_pin_and_requested():
    env = os.environ.copy()
    env["CONDA_PINNED_PACKAGES"] = "python=3.14"

    # This should fail because it contradicts the pinned packages
    p = conda_subprocess(
        "create",
        "-n",
        "unused",
        "--dry-run",
        "--json",
        "python=3.15",
        "--override-channels",
        "-c",
        "conda-forge",
        env=env,
        explain=True,
        check=False,
    )
    data = json.loads(p.stdout)
    assert not data.get("success")
    assert data["exception_name"] == "SpecsConfigurationConflictError"

    # This is ok because it's a no-op
    p = conda_subprocess(
        "create",
        "-n",
        "unused",
        "--dry-run",
        "--json",
        "python",
        "--override-channels",
        "-c",
        "conda-forge",
        env=env,
        explain=True,
        check=False,
    )
    data = json.loads(p.stdout)
    assert data.get("success")
    assert data.get("dry_run")
    python = next(pkg for pkg in data["actions"]["LINK"] if pkg["name"] == "python")
    assert python["version"].startswith("3.14.")


def test_locking_pins(
    monkeypatch: MonkeyPatch,
    tmp_env: TmpEnvFixture,
    conda_cli: CondaCLIFixture,
) -> None:
    monkeypatch.setenv("CONDA_PINNED_PACKAGES", "zlib")
    with tmp_env("zlib") as prefix:
        # Should install just fine
        zlib = PrefixData(prefix).get("zlib")
        assert zlib

        # This should fail because it contradicts the lock packages
        out, err, retcode = conda_cli(
            "install",
            f"--prefix={prefix}",
            "--dry-run",
            "zlib=1.2.11",
            "--json",
            raises=SpecsConfigurationConflictError,
        )
        assert str(zlib) in retcode.value.dump_map()["error"]

        # This is a no-op and ok. It won't involve changes.
        try:
            out, err, retcode = conda_cli(
                "install",
                f"--prefix={prefix}",
                "zlib",
                "--dry-run",
                "--json",
            )
        except DryRunExit:
            assert True
        else:
            data = json.loads(out)
            assert data.get("success")
            assert data["message"] == "All requested packages already installed."


def test_ca_certificates_pins(tmp_env: TmpEnvFixture, conda_cli: CondaCLIFixture) -> None:
    ca_certificates_pin = "ca-certificates=2023"
    with tmp_env() as prefix:
        Path(prefix, "conda-meta").mkdir(exist_ok=True)
        Path(prefix, "conda-meta", "pinned").write_text(f"{ca_certificates_pin}\n")

        for cli_spec in (
            "ca-certificates",
            "ca-certificates=2023",
            "ca-certificates>0",
            "ca-certificates<2024",
            "ca-certificates!=2022",
        ):
            out, err, retcode = conda_cli(
                "install",
                f"--prefix={prefix}",
                cli_spec,
                "--dry-run",
                "--json",
                "--override-channels",
                "--channel=conda-forge",
                raises=DryRunExit,
            )
            data = json.loads(out)
            assert data.get("success")
            assert data.get("dry_run")

            for pkg in data["actions"]["LINK"]:
                if pkg["name"] == "ca-certificates":
                    assert pkg["version"].startswith("2023."), cli_spec
                    break
            else:
                raise AssertionError("ca-certificates not found in LINK actions")


@pytest.mark.usefixtures("reset_conda_context")
def test_python_update_should_not_uninstall_history(
    tmp_env: TmpEnvFixture,
    conda_cli: CondaCLIFixture,
    monkeypatch: MonkeyPatch,
) -> None:
    """
    https://github.com/conda/conda-libmamba-solver/issues/341

    Original report complained about an upgrade to Python 3.12 removing numpy from the
    (originally) py311 environment because at that point in time numpy for py312 was not yet
    available in defaults. Since at some point it will be, we will test for similar behavior
    here, but in a way that we know will never be reverted: typing_extensions being available for
    Python 2.7.

    Given a Python 3.8 + typing-extensions environment, the solver should not allow us to
    change to Python 2.7 because typing-extensions is in history, and the only solution to get
    Python 2.7 is to remove it. Hence, we expect a conflict that mentions both.
    """
    channels = "--override-channels", "-c", "conda-forge"
    solver = "--solver", "rattler"
    # These platforms have no Python 2.7 builds.
    platform = {"osx-arm64": "osx-64", "win-arm64": "win-64"}.get(context.subdir)
    if context.subdir in ("win-64", "win-arm64"):
        # conda-forge no longer provides the vc 9 runtime required by Python 2.7.
        channels += ("-c", "https://repo.anaconda.com/pkgs/main", "--no-channel-priority")
    if platform:
        monkeypatch.setenv("CONDA_SUBDIR", platform)
    with tmp_env("python=3.8", "typing_extensions>=4.8", *channels, *solver) as prefix:
        assert package_is_installed(prefix, "python=3.8")
        assert package_is_installed(prefix, "typing_extensions>=4.8")
        with pytest.raises(RattlerUnsatisfiableError) as exc:
            conda_cli(
                "install",
                f"--prefix={prefix}",
                "python=2.7",
                *channels,
                *solver,
                "--dry-run",
            )
        message = str(exc.value).replace("-", "_")
        assert "python 2.7" in message
        assert "typing_extensions" in message


@pytest.mark.usefixtures("reset_conda_context")
def test_python_downgrade_with_pins_removes_truststore(
    tmp_env: TmpEnvFixture,
    monkeypatch: MonkeyPatch,
) -> None:
    """
    https://github.com/conda/conda-libmamba-solver/issues/354
    """
    channels = "--override-channels", "-c", "conda-forge"
    solver = "--solver", "rattler"
    # These Python versions predate win-arm64 support.
    if context.subdir == "win-arm64":
        monkeypatch.setenv("CONDA_SUBDIR", "win-64")
    with tmp_env("python=3.10", "conda=23.9", *channels, *solver) as prefix:
        assert package_is_installed(prefix, "truststore")
        zstd_version = PrefixData(prefix).get("zstd").version
        for pin in (None, "zstd", f"zstd={zstd_version}"):
            env = os.environ.copy()
            if pin:
                env["CONDA_PINNED_PACKAGES"] = pin
            p = conda_subprocess(
                "install",
                f"--prefix={prefix}",
                *channels,
                *solver,
                "--dry-run",
                "--json",
                "python=3.9",
                env=env,
                check=False,
            )
            data = json.loads(p.stdout)
            assert p.returncode == 0
            assert data.get("success")
            assert data.get("dry_run")
            link_dict = {pkg["name"]: pkg for pkg in data["actions"]["LINK"]}
            unlink_dict = {pkg["name"]: pkg for pkg in data["actions"]["UNLINK"]}
            assert link_dict["python"]["version"].startswith("3.9.")
            assert "truststore" in unlink_dict
            if pin:
                # shouldn't have changed!
                assert unlink_dict.get("zstd") == link_dict.get("zstd")


@pytest.mark.parametrize("spec", ("__glibc", "__unix", "__linux", "__osx", "__win"))
def test_install_virtual_packages(conda_cli: CondaCLIFixture, spec: str) -> None:
    """
    Ensures a solver knows how to deal with virtual specs in the CLI.
    This mean succeeding only if the virtual package is available.
    https://github.com/conda/conda-libmamba-solver/issues/480

    TODO: Remove once https://github.com/conda/conda/pull/13784 is merged
    """
    if any(
        [
            on_linux and spec in ("__glibc", "__unix", "__linux"),
            on_mac and spec in ("__unix", "__osx"),
            on_win and spec == "__win",
        ]
    ):
        raises = DryRunExit  # success
    else:
        raises = (UnsatisfiableError, PackagesNotFoundError)
    conda_cli("create", "--dry-run", "--offline", spec, raises=raises)


def test_urls_are_percent_decoded(tmp_path: Path) -> None:
    solver = Solver(
        prefix=tmp_path, channels=["conda-forge"], specs_to_add=["x264"], command="create"
    )
    records = solver.solve_final_state()
    for record in records:
        if record.name == "x264":
            print(record.url)
            assert "!" in record.url
            assert "%" not in record.url
            break
    else:
        pytest.fail("Solution didn't include x264")


def test_prune_existing_env(
    conda_cli: CondaCLIFixture,
    tmp_path: Path,
    tmp_env: TmpEnvFixture,
) -> None:
    """
    https://github.com/conda/conda-libmamba-solver/issues/595
    """
    (tmp_path / "env.yml").write_text(
        dedent(
            """
        channels:
        - defaults
        dependencies:
        - ca-certificates
        """
        )
    )
    with tmp_env("zstd") as prefix:
        out, err, rc = conda_cli(
            "env",
            "update",
            f"--prefix={prefix}",
            f"--file={tmp_path / 'env.yml'}",
            "--prune",
        )
        assert rc == 0
        PrefixData._cache_.clear()
        assert not PrefixData(prefix).get("zstd", None)
        assert PrefixData(prefix).get("ca-certificates")


def test_prune_existing_env_dependencies_are_solved(
    conda_cli: CondaCLIFixture,
    tmp_path: Path,
    tmp_env: TmpEnvFixture,
) -> None:
    """
    https://github.com/conda/conda-libmamba-solver/issues/595
    """
    (tmp_path / "env.yml").write_text(
        dedent(
            """
            channels:
            - conda-forge
            dependencies:
            - python=3.12
            - numpy=2.1.2
            """
        )
    )
    with tmp_env("python=3.12") as prefix:
        out, err, rc = conda_cli(
            "env",
            "update",
            f"--prefix={prefix}",
            f"--file={tmp_path / 'env.yml'}",
            "--prune",
            "-vv",
        )
        print(out)
        print(err, file=sys.stderr)
        assert rc == 0
        PrefixData._cache_.clear()
        assert PrefixData(prefix).get("python").version.startswith("3.12")
        assert PrefixData(prefix).get("numpy")
        out, err, rc = conda_cli("run", f"--prefix={prefix}", "python", "-c", "import numpy")
        print(out)
        print(err, file=sys.stderr)
        assert rc == 0


@pytest.mark.skipif(
    "root_extras" not in inspect.signature(build_repodata_subset).parameters
    or Version(rattler.__version__) < Version("0.27.0"),
    reason="root_extras requires conda>=26.10 and py-rattler>=0.27",
)
@pytest.mark.parametrize("prune", [False, True])
def test_prune_keeps_dependencies_of_requested_extras(
    http_test_server: HttpTestServerFixture,
    tmp_path: Path,
    prune: bool,
) -> None:
    """
    https://github.com/conda/conda-rattler-solver/issues/184

    `PrefixGraph` only follows `depends`, so pruning dropped packages that were
    only required by an explicitly requested extra. Unrelated packages must still go.
    """
    channel = http_test_server.directory
    _make_noarch_package(channel, "pkg-a", "1.0", extra_depends={"cli": ["pkg-b"]})
    _make_noarch_package(channel, "pkg-b", "1.0")
    _make_noarch_package(channel, "pkg-c", "1.0")
    prefix = tmp_path / "env"
    (prefix / "conda-meta").mkdir(parents=True)
    solver = Solver(
        prefix=prefix,
        channels=[Channel(http_test_server.url)],
        subdirs=("noarch",),
        specs_to_add=("pkg-a=1[extras=cli]",),
        command="install",
    )
    names = {record.name for record in solver.solve_final_state(prune=prune)}
    assert names == {"pkg-a", "pkg-b"}


@pytest.mark.skipif(
    "root_extras" not in inspect.signature(build_repodata_subset).parameters
    or Version(rattler.__version__) < Version("0.27.0"),
    reason="root_extras requires conda>=26.10 and py-rattler>=0.27",
)
def test_prune_still_removes_unrelated_packages_with_extras(
    tmp_env: TmpEnvFixture,
    http_test_server: HttpTestServerFixture,
) -> None:
    """Companion to the test above: the extras anchor must not keep everything."""
    channel = http_test_server.directory
    _make_noarch_package(channel, "pkg-a", "1.0", extra_depends={"cli": ["pkg-b"]})
    _make_noarch_package(channel, "pkg-b", "1.0")
    _make_noarch_package(channel, "pkg-c", "1.0")
    with tmp_env(
        "pkg-c", "--override-channels", f"--channel={channel}", "--solver=rattler"
    ) as prefix:
        PrefixData._cache_.clear()
        assert PrefixData(prefix).get("pkg-c")
        solver = Solver(
            prefix=prefix,
            channels=[Channel(http_test_server.url)],
            subdirs=("noarch",),
            specs_to_add=("pkg-a=1[extras=cli]",),
            command="install",
        )
        names = {record.name for record in solver.solve_final_state(prune=True)}
        assert names == {"pkg-a", "pkg-b"}


def test_satisfied_skip_solve_matchspec(
    conda_cli: CondaCLIFixture, tmp_env: TmpEnvFixture
) -> None:
    with tmp_env("ca-certificates") as prefix:
        conda_cli(
            "install",
            f"--prefix={prefix}",
            "--satisfied-skip-solve",
            "ca-certificates>10000",
            raises=PackagesNotFoundError,
        )


# @pytest.mark.skipif(context.subdir != "linux-64", reason="Linux x64 only")
@pytest.mark.parametrize(
    "specs",
    (
        pytest.param(("pytorch", "torchvision"), id="pytorch"),
        pytest.param(("pytorch>0", "torchvision"), id="pytorch>0"),
        pytest.param(("pytorch=2", "torchvision"), id="pytorch=2"),
    ),
)
def test_pytorch_gpu(specs, tmp_path):
    """
    https://github.com/conda/conda-libmamba-solver/issues/646

    This test must run in a subprocess because it's sensitive to side effects
    from other tests. There must be some global state in the libmamba Database / Pool
    objects. When run in isolation, it always passed.
    """
    assert importlib.util.find_spec("nvidia_virtual_packages"), (
        "The `nvidia-virtual-packages` conda plugin is required to provide `__cuda_arch`; "
        "install it (see tests/requirements.txt)."
    )

    env = os.environ.copy()
    env["CONDA_OVERRIDE_CUDA"] = "12.6"
    # Recent conda-forge CUDA builds (e.g. torchvision -> libcudnn -> cuda-arch) require the
    # `__cuda_arch` virtual package, which is provided by the `nvidia-virtual-packages` conda
    # plugin. Without it, only CPU builds are installable.
    # https://github.com/conda-forge/cudnn-feedstock/issues/157
    env["CONDA_OVERRIDE_CUDA_ARCH"] = "8.0"
    env["CONDA_OVERRIDE_GLIBC"] = "2.30"
    env["CONDA_OVERRIDE_LINUX"] = "5.15.167.4"
    env["CONDA_OVERRIDE_ARCHSPEC"] = "skylake"
    env["CONDA_OVERRIDE_OSX"] = ""

    p = conda_subprocess(
        "create",
        "--dry-run",
        "--override-channels",
        "--channel=conda-forge",
        "--platform=linux-64",
        "--json",
        *specs,
        env=env,
    )
    result = json.loads(p.stdout)
    assert result["success"]
    for record in result["actions"]["LINK"]:
        if record["name"] == "pytorch":
            print(record)
            assert "cuda" in record["build_string"]
            break
    else:
        raise AssertionError("No pytorch found")


def test_channel_subdir_set_correctly(tmp_env: TmpEnvFixture) -> None:
    """
    https://github.com/conda/conda-libmamba-solver/issues/662
    """
    with tmp_env(
        "--override-channels",
        "--channel=conda-forge",
        "--solver=rattler",
        "tzdata",
        "bzip2",
    ) as prefix:
        cm_path: Path = prefix / "conda-meta"
        for prec_path in cm_path.glob("*.json"):
            if prec_path.name.startswith("bzip2-"):
                payload = json.loads(prec_path.read_text())
                assert not payload["channel"].endswith("noarch")
            if prec_path.name.startswith("tzdata-"):
                payload = json.loads(prec_path.read_text())
                assert payload["channel"].endswith("noarch")


def test_conditional_specs_in_cli(conda_cli):
    out, err, exc = conda_cli(
        "create",
        "--dry-run",
        "--json",
        "--solver=rattler",
        "--channel=conda-forge",
        "--override-channels",
        "libzlib=1.3",
        "ca-certificates[when='libzlib=1.2']",
        raises=DryRunExit,
    )
    data = json.loads(out)
    has_zlib = False
    for entry in data["actions"]["LINK"]:
        if entry["name"] == "libzlib":
            has_zlib = True
        elif entry["name"] == "ca-certificates":
            raise AssertionError(
                f"ca-certificates should not be installed; got {data['actions']['LINK']}"
            )
    assert has_zlib


def _add_pip_repodata(include_pip: bool = True) -> dict:
    def record(name: str, version: str, *depends: str) -> dict:
        return {
            "name": name,
            "version": version,
            "build": "0",
            "build_number": 0,
            "depends": list(depends),
        }

    packages = {
        "application-2-1.0-0.tar.bz2": record("application-2", "1.0", "python 2.*"),
        "application-3-1.0-0.tar.bz2": record("application-3", "1.0", "python 3.*"),
        "application-4-1.0-0.tar.bz2": record("application-4", "1.0", "python 4.*"),
        "python-2.7.18-0.tar.bz2": record("python", "2.7.18"),
        "python-3.13.0-0.tar.bz2": record("python", "3.13.0"),
        "python-4.0.0-0.tar.bz2": record("python", "4.0.0"),
        "standalone-1.0-0.tar.bz2": record("standalone", "1.0"),
    }
    if include_pip:
        packages["pip-25.0-0.tar.bz2"] = record("pip", "25.0")
    return {
        "info": {"subdir": "noarch"},
        "packages": packages,
        "packages.conda": {},
        "repodata_version": 1,
    }


def _add_pip_index(
    tmp_path: Path,
    in_state: SolverInputState,
    repodata: dict,
    repodata_use_shards: bool,
) -> RattlerIndexHelper:
    if repodata_use_shards:
        url = "https://example.invalid/noarch"
        shardlike = ShardLike(repodata, url)
        for record in repodata["packages"].values():
            shardlike.visit_package(record["name"])
        return RattlerIndexHelper(
            channels=[Channel(url)],
            subdirs=("noarch",),
            in_state=in_state,
            build_repodata_subset=lambda *_args, **_kwargs: {url: shardlike},
        )

    channel = tmp_path / "channel" / "noarch"
    channel.mkdir(parents=True)
    (channel / "repodata.json").write_text(json.dumps(repodata))
    return RattlerIndexHelper(
        channels=[Channel(str(channel.parent))],
        subdirs=("noarch",),
    )


@pytest.mark.parametrize("repodata_use_shards", (False, True), ids=("repodata", "shards"))
def test_add_pip_as_python_dependency(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
    repodata_use_shards: bool,
) -> None:
    monkeypatch.setattr(context, "repodata_use_shards", repodata_use_shards)
    prefix = tmp_path / "env"
    requested = ("application-3",)
    solver = Solver(
        prefix=prefix,
        channels=(),
        subdirs=("noarch",),
        specs_to_add=requested,
    )
    in_state = SolverInputState(prefix, requested=requested)
    index = _add_pip_index(
        tmp_path,
        in_state,
        _add_pip_repodata(),
        repodata_use_shards,
    )

    # Check that enabling pip does not affect later solves using the same index.
    for add_pip in (False, True, False):
        monkeypatch.setattr(context, "add_pip_as_python_dependency", add_pip)
        out_state = SolverOutputState(solver_input_state=in_state)
        solution = solver._solve_attempt(in_state, out_state, index)

        assert isinstance(solution, list)
        assert ("pip" in {record.name.source for record in solution}) is add_pip
        solver._export_solved_records(solution, out_state, index)
        assert ("pip" in out_state.records["python"].depends) is add_pip


def test_add_pip_in_index_search(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    prefix = tmp_path / "env"
    in_state = SolverInputState(prefix, requested=("python",))
    index = _add_pip_index(
        tmp_path,
        in_state,
        _add_pip_repodata(),
        repodata_use_shards=False,
    )

    # Check that enabling pip does not affect later searches using the same index.
    for add_pip in (False, True, False):
        monkeypatch.setattr(context, "add_pip_as_python_dependency", add_pip)
        dependencies = {
            record.version: "pip" in record.depends for record in index.search("python")
        }

        assert dependencies == {
            "2.7.18": add_pip,
            "3.13.0": add_pip,
            "4.0.0": False,
        }


def test_sharded_install_can_downgrade_build(tmp_path: Path, monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setattr(context, "repodata_use_shards", True)
    prefix = tmp_path / "env"
    PrefixData(prefix)._prefix_records["standalone"] = PrefixRecord(
        name="standalone",
        version="1.0",
        build="2",
        build_number=2,
        channel="https://example.invalid/noarch",
        subdir="noarch",
        fn="standalone-1.0-2.tar.bz2",
        url="https://example.invalid/noarch/standalone-1.0-2.tar.bz2",
        depends=(),
    )
    requested = ("standalone=1.0=0",)
    in_state = SolverInputState(prefix, requested=requested, command="install")
    solver = Solver(prefix, channels=(), subdirs=("noarch",), specs_to_add=requested)
    index = _add_pip_index(tmp_path, in_state, _add_pip_repodata(), repodata_use_shards=True)

    (record,) = solver._solve_attempt(
        in_state, SolverOutputState(solver_input_state=in_state), index
    )

    assert record.name.normalized == "standalone"
    assert record.build_number == 0


def test_add_pip_does_not_patch_locked_python(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    monkeypatch.setattr(context, "add_pip_as_python_dependency", True)

    prefix = tmp_path / "env"
    PrefixData(prefix)._prefix_records["python"] = PrefixRecord(
        name="python",
        version="3.13.0",
        build="0",
        build_number=0,
        channel="https://example.invalid/noarch",
        subdir="noarch",
        fn="python-3.13.0-0.tar.bz2",
        url="https://example.invalid/noarch/python-3.13.0-0.tar.bz2",
        depends=(),
    )
    metadata = prefix / "conda-meta"
    metadata.mkdir(parents=True, exist_ok=True)
    (metadata / "history").write_text(
        "==> 2026-01-01 00:00:00 <==\n# cmd: conda install python\n# update specs: ['python']\n"
    )
    in_state = SolverInputState(prefix, requested=("standalone",))
    out_state = SolverOutputState(solver_input_state=in_state)
    solver = Solver(
        prefix=prefix,
        channels=(),
        subdirs=("noarch",),
        specs_to_add=("standalone",),
    )
    index = _add_pip_index(
        tmp_path,
        in_state,
        _add_pip_repodata(),
        repodata_use_shards=False,
    )

    out_state = solver._solving_loop(in_state, out_state, index)

    assert set(out_state.records) == {"python", "standalone"}
    assert "pip" not in out_state.records["python"].depends


def test_add_pip_requires_a_pip_candidate(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    monkeypatch.setattr(context, "add_pip_as_python_dependency", True)

    prefix = tmp_path / "env"
    requested = ("application-3",)
    solver = Solver(
        prefix=prefix,
        channels=(),
        subdirs=("noarch",),
        specs_to_add=requested,
    )
    in_state = SolverInputState(prefix, requested=requested)
    out_state = SolverOutputState(solver_input_state=in_state)
    index = _add_pip_index(
        tmp_path,
        in_state,
        _add_pip_repodata(include_pip=False),
        repodata_use_shards=False,
    )

    result = solver._solve_attempt(in_state, out_state, index)

    assert isinstance(result, RattlerSolverError)
    assert "pip *, for which no candidates were found" in str(result)


@pytest.mark.usefixtures("solver_rattler")
def test_maybe_raise_for_problems_survives_bare_extras_brackets(
    tmp_path: Path,
) -> None:
    """
    Regression test: rattler's solver renders a requested "extra" as a bare
    bracket synthetic name (`httpx[cli]`, no `extras=` key) in its
    human-readable diagnostic text. Re-parsing that text as a conda
    MatchSpec must not crash with InvalidMatchSpec; it should degrade to a
    name(+version) MatchSpec so the real "no candidates"/"unsatisfiable"
    problem can still be reported.
    """
    prefix = tmp_path / "env"
    solver = Solver(
        prefix=prefix,
        channels=(),
        subdirs=("noarch",),
        specs_to_add=("httpx[extras=cli]",),
    )
    in_state = SolverInputState(prefix, requested=("httpx[extras=cli]",))
    out_state = SolverOutputState(solver_input_state=in_state)
    problems = (
        "Cannot solve the request because of:\n"
        "  ├─ No candidates were found for httpx[cli] ==0.28.0.\n"
    )

    with pytest.raises(PackagesNotFoundError) as exc_info:
        solver._maybe_raise_for_problems(problems, in_state, out_state)

    assert "httpx==0.28.0" in str(exc_info.value)


@pytest.mark.usefixtures("solver_rattler")
@pytest.mark.parametrize(
    "diagnostic_spec",
    (
        pytest.param("httpx [extras=[cli]]", id="bare-extras-conflict"),
        pytest.param(
            'httpx [extras=[cli], md5="7cb326b464b75a04aa57954631097aa4"]',
            id="truncated-extras-and-md5",
        ),
    ),
)
def test_maybe_raise_for_problems_preserves_extras_conflict(
    tmp_path: Path, diagnostic_spec: str
) -> None:
    """Preserve the solver diagnostic reported in conda/conda#16724 after a retry."""
    prefix = tmp_path / "env"
    solver = Solver(
        prefix=prefix,
        channels=(),
        subdirs=("noarch",),
        specs_to_add=(diagnostic_spec,),
    )
    in_state = SolverInputState(prefix, requested=(diagnostic_spec,))
    out_state = SolverOutputState(solver_input_state=in_state)
    problems = (
        f"Cannot solve the request because of: {diagnostic_spec} "
        "cannot be installed because there are no viable options:\n"
        "└─ httpx 0.28.0 would require\n"
        "   └─ rich <14,>=10, for which no candidates were found.\n"
        "The following packages are incompatible\n"
        "└─ httpx[cli] can be installed with any of the following options:\n"
        "   └─ httpx[cli]\n"
    )

    solver._maybe_raise_for_problems(problems, in_state, out_state)

    with pytest.raises(RattlerUnsatisfiableError) as exc_info:
        solver._maybe_raise_for_problems(problems, in_state, out_state)

    assert str(exc_info.value) == problems
    assert exc_info.value.allow_retry is False


@pytest.mark.usefixtures("solver_rattler")
@pytest.mark.parametrize(
    "spec",
    (
        pytest.param('httpx[extras="cli"]==0.28.1', id="extras-then-version"),
        pytest.param('httpx==0.28.1[extras="cli"]', id="version-then-extras"),
        pytest.param('httpx[version="0.28.1",extras="cli"]', id="version-in-bracket"),
    ),
)
def test_solve_version_with_extras(tmp_path: Path, spec: str) -> None:
    """
    Specs combining a version with extras (conda/conda-rattler-solver#149) must
    survive conversion in a real solve and pull in the extra's dependencies.
    """
    # Sparse repodata loading follows `depends` but not `extra_depends`, so the
    # unselected httpx 0.28.0 depends on click to make it loadable. click can then
    # only be installed via the 0.28.1 `cli` extra.
    packages = {
        ("httpx", "0.28.0"): {"depends": ["click"]},
        ("httpx", "0.28.1"): {"extra_depends": {"cli": ["click"]}},
        ("click", "8.0"): {},
    }
    repodata = {
        "info": {"subdir": "noarch"},
        "packages": {
            f"{name}-{version}-0.tar.bz2": {
                "name": name,
                "version": version,
                "build": "0",
                "build_number": 0,
                "depends": [],
                **extra,
            }
            for (name, version), extra in packages.items()
        },
        "packages.conda": {},
        "repodata_version": 1,
    }
    prefix = tmp_path / "env"
    solver = Solver(
        prefix=prefix,
        channels=(),
        subdirs=("noarch",),
        specs_to_add=(spec,),
    )
    in_state = SolverInputState(prefix, requested=(spec,))
    out_state = SolverOutputState(solver_input_state=in_state)
    index = _add_pip_index(tmp_path, in_state, repodata, repodata_use_shards=False)

    solution = solver._solve_attempt(in_state, out_state, index)

    assert isinstance(solution, list), solution
    versions = {record.name.source: str(record.version) for record in solution}
    assert versions == {"httpx": "0.28.1", "click": "8.0"}


@pytest.mark.parametrize(
    "python_depends,expected_names",
    (
        pytest.param(("pip",), set(), id="python-depends-on-pip"),
        pytest.param((), {"python"}, id="legacy-python-without-pip-dependency"),
    ),
)
def test_removing_pip_respects_installed_python_metadata(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
    python_depends: tuple[str, ...],
    expected_names: set[str],
) -> None:
    monkeypatch.setattr(context, "add_pip_as_python_dependency", True)

    prefix = tmp_path / "env"
    requested = ("pip",)
    solver = Solver(
        prefix=prefix,
        channels=(),
        subdirs=("noarch",),
        specs_to_remove=requested,
        command="remove",
    )
    for name, version, depends in (
        ("python", "3.13.0", python_depends),
        ("pip", "25.0", ()),
    ):
        filename = f"{name}-{version}-0.tar.bz2"
        PrefixData(prefix)._prefix_records[name] = PrefixRecord(
            name=name,
            version=version,
            build="0",
            build_number=0,
            channel="https://example.invalid/noarch",
            subdir="noarch",
            fn=filename,
            url=f"https://example.invalid/noarch/{filename}",
            depends=depends,
        )
    metadata = prefix / "conda-meta"
    metadata.mkdir(parents=True, exist_ok=True)
    (metadata / "history").write_text(
        "==> 2026-01-01 00:00:00 <==\n# cmd: conda install python\n# update specs: ['python']\n"
    )
    in_state = SolverInputState(prefix, requested=requested, command="remove")
    out_state = SolverOutputState(solver_input_state=in_state)
    repodata = _add_pip_repodata()
    for filename in tuple(repodata["packages"]):
        if filename.startswith(("python-2.", "python-4.")):
            repodata["packages"].pop(filename)
    index = _add_pip_index(
        tmp_path,
        in_state,
        repodata,
        repodata_use_shards=False,
    )

    out_state = solver._solving_loop(in_state, out_state, index)

    assert set(out_state.records) == expected_names
    if "python" in expected_names:
        assert out_state.records["python"].depends == python_depends


def test_add_pip_from_offline_package_cache(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    monkeypatch.setattr(context, "add_pip_as_python_dependency", True)
    packages_dir = tmp_path / "pkgs"
    packages_dir.mkdir()
    for name, version in (("python", "3.13.0"), ("pip", "25.0")):
        filename = f"{name}-{version}-0.conda"
        info_dir = packages_dir / f"{name}-{version}-0" / "info"
        info_dir.mkdir(parents=True)
        record = {
            "name": name,
            "version": version,
            "build": "0",
            "build_number": 0,
            "depends": [],
            "subdir": context.subdir,
            "fn": filename,
            "channel": f"https://example.invalid/{context.subdir}",
            "url": f"https://example.invalid/{context.subdir}/{filename}",
        }
        (info_dir / "index.json").write_text(json.dumps(record))
        (info_dir / "repodata_record.json").write_text(json.dumps(record))

    prefix = tmp_path / "env"
    requested = ("python",)
    solver = Solver(
        prefix=prefix,
        channels=(),
        subdirs=(context.subdir, "noarch"),
        specs_to_add=requested,
    )
    in_state = SolverInputState(prefix, requested=requested)
    out_state = SolverOutputState(solver_input_state=in_state)
    index = RattlerIndexHelper(
        channels=(),
        subdirs=(context.subdir, "noarch"),
        pkgs_dirs=(str(packages_dir),),
        in_state=in_state,
    )

    solution = solver._solve_attempt(in_state, out_state, index)

    assert isinstance(solution, list)
    assert {record.name.source for record in solution} == {"python", "pip"}


def test_conditional_specs_in_repodata_virtual(conda_cli):
    out, err, exc = conda_cli(
        "create",
        "--dry-run",
        "--json",
        "--solver=rattler",
        f"--channel={DATA / 'conditional-repodata'}",
        "--override-channels",
        "package",
        raises=DryRunExit,
    )
    data = json.loads(out)
    expected_dependency = f"{context.subdir.split('-')[0]}-dependency"
    to_install = {entry["name"] for entry in data["actions"]["LINK"]}
    assert "package" in to_install
    assert expected_dependency in to_install


def test_conditional_specs_in_repodata_side1(conda_cli):
    out, err, exc = conda_cli(
        "create",
        "--dry-run",
        "--json",
        "--solver=rattler",
        f"--channel={DATA / 'conditional-repodata'}",
        "--override-channels",
        "conditional-dependency",
        "side-dependency=0.1",
        raises=DryRunExit,
    )
    data = json.loads(out)
    to_install = {entry["name"] for entry in data["actions"]["LINK"]}
    assert "conditional-dependency" in to_install
    assert "side-dependency" in to_install
    # We do NOT want 'package' here. It should only show up when side-dependency=0.2 is requested.
    assert "package" not in to_install


def test_conditional_specs_in_repodata_side2(conda_cli):
    out, err, exc = conda_cli(
        "create",
        "--dry-run",
        "--json",
        "--solver=rattler",
        f"--channel={DATA / 'conditional-repodata'}",
        "--override-channels",
        "conditional-dependency",
        "side-dependency=0.2",
        raises=DryRunExit,
    )
    data = json.loads(out)
    to_install = {entry["name"] for entry in data["actions"]["LINK"]}
    assert "conditional-dependency" in to_install
    assert "side-dependency" in to_install
    # We DO want 'package' here. It should only show up when side-dependency=0.2 is requested.
    assert "package" in to_install


def test_python_does_not_change_unless_wanted(
    tmp_env: TmpEnvFixture, conda_cli: CondaCLIFixture
) -> None:
    """
    Reinstalling colorama must keep the installed Python unless updates are requested.

    Start with an older Python patch release so --update-deps and requesting Python
    can each produce a newer version.
    """
    args = "--override-channels", "--channel=conda-forge", "--solver=rattler"
    python_version = "3.14.3"
    with tmp_env(
        *args,
        f"python={python_version}",
        "colorama",
    ) as prefix:
        out, err, rc = conda_cli(
            "install",
            *args,
            f"--prefix={prefix}",
            "--json",
            "--dry-run",
            "--freeze-installed",  # this is the default
            "colorama",
        )
        assert rc == 0
        assert json.loads(out)["message"] == "All requested packages already installed."

        out, err, rc = conda_cli(
            "install",
            *args,
            f"--prefix={prefix}",
            "--json",
            "--dry-run",
            "--update-specs",  # we don't freeze, but history still pins python so nothing changes
            "colorama",
        )
        assert rc == 0
        assert json.loads(out)["message"] == "All requested packages already installed."

        out, err, rc = conda_cli(
            "install",
            *args,
            f"--prefix={prefix}",
            "--json",
            "--dry-run",
            "--update-deps",  # now we do force a python update
            "colorama",
            raises=DryRunExit,
        )
        data = json.loads(out)
        link_names = {pkg["name"] for pkg in data["actions"]["LINK"]}
        unlink_names = {pkg["name"] for pkg in data["actions"]["UNLINK"]}
        assert "python" in unlink_names.intersection(link_names)
        linked_python = next(pkg for pkg in data["actions"]["LINK"] if pkg["name"] == "python")
        assert Version(linked_python["version"]) > Version(python_version)

        out, err, rc = conda_cli(
            "install",
            *args,
            f"--prefix={prefix}",
            "--json",
            "--dry-run",
            "python",  # adding a bare python here also causes the update
            "colorama",
            raises=DryRunExit,
        )
        data = json.loads(out)
        link_names = {pkg["name"] for pkg in data["actions"]["LINK"]}
        unlink_names = {pkg["name"] for pkg in data["actions"]["UNLINK"]}
        assert "python" in unlink_names.intersection(link_names)
        linked_python = next(pkg for pkg in data["actions"]["LINK"] if pkg["name"] == "python")
        assert Version(linked_python["version"]) > Version(python_version)


@pytest.mark.usefixtures("solver_rattler")
def test_installed_packages_included_in_solver(
    tmp_env: TmpEnvFixture, conda_cli: CondaCLIFixture, tmp_path: PathLike
) -> None:
    """
    Test that installed packages are included in the solver's consideration when
    updating all packages.

    ref: https://github.com/conda/conda-rattler-solver/issues/88
    """
    tmp_channel = tmp_path / "channel"
    repo = Path(__file__).parent / "data/mamba_repo"
    shutil.copytree(repo, tmp_channel)
    with tmp_env("test-package", "--channel", tmp_channel) as prefix:
        _, err, rc = conda_cli(
            "update",
            "--all",
            f"--prefix={prefix}",
        )
        assert rc == 0, err


@pytest.mark.benchmark
@pytest.mark.parametrize(
    "channel_still_present", [True, False], ids=["channel-present", "channel-missing"]
)
def test_installed_packages_included_in_solver_benchmark(
    benchmark: BenchmarkFixture,
    tmp_env: TmpEnvFixture,
    tmp_path: Path,
    channel_still_present: bool,
) -> None:
    """
    Benchmark of the same scenario covered by ``test_installed_packages_included_in_solver``,
    but calling ``RattlerSolver.solve_final_state()`` directly (instead of going through
    ``conda_cli``) so we can measure the solver's own performance.

    The ``channel-missing`` case reproduces the original bug report: the channel an installed
    package came from is no longer part of the configured channels, so the solver has to fall
    back to its "missing installed" handling to avoid dropping the package. The
    ``channel-present`` case is the same setup without that fallback, to compare its overhead.

    ref: https://github.com/conda/conda-rattler-solver/issues/88
    """
    tmp_channel = tmp_path / "channel"
    repo = Path(__file__).parent / "data/mamba_repo"
    shutil.copytree(repo, tmp_channel)

    empty_channel = tmp_path / "empty_channel"
    (empty_channel / "noarch").mkdir(parents=True)
    (empty_channel / "noarch" / "repodata.json").write_text(
        json.dumps({"info": {"subdir": "noarch"}, "packages": {}, "packages.conda": {}})
    )

    with tmp_env("test-package", "--channel", tmp_channel) as prefix:
        solver = Solver(
            prefix=prefix,
            channels=[str(tmp_channel if channel_still_present else empty_channel)],
            command="update",
        )

        def run():
            return solver.solve_final_state(update_modifier=UpdateModifier.UPDATE_ALL)

        solution = benchmark(run)
        assert "test-package" in {record.name for record in solution}


@pytest.mark.parametrize(
    "channel_priority,expected_foo",
    [
        ("strict", "1.0"),
        ("flexible", "1.0"),
        ("disabled", "2.0"),
    ],
)
def test_channel_priority_version_against_channel_order(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
    channel_priority: str,
    expected_foo: str,
) -> None:
    """
    The higher-priority channel carries only ``foo 1.0``, while the
    lower-priority channel carries ``foo 2.0``. Strict and flexible priority
    should resolve ``foo`` from the higher-priority channel. However, only
    disabled priority should trade the channel order for the newer version.
    """
    monkeypatch.setenv("CONDA_CHANNEL_PRIORITY", channel_priority)
    reset_context()

    channel_a = tmp_path / "channel-a"
    _make_noarch_package(channel_a, "foo", "1.0")
    channel_b = tmp_path / "channel-b"
    _make_noarch_package(channel_b, "foo", "2.0")

    solver = Solver(
        prefix=str(tmp_path / "prefix"),
        channels=[Channel(str(channel_a)), Channel(str(channel_b))],
        subdirs=("noarch",),
        specs_to_add=("foo",),
    )
    solution = solver.solve_final_state()
    packages = {record.name: record.version for record in solution}
    assert packages == {"foo": expected_foo}


@pytest.mark.parametrize("command", ["install", "update"])
@pytest.mark.parametrize(
    "channel_priority",
    ["strict", "flexible", "disabled"],
)
def test_channel_priority_version_tie_against_channel_order(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
    channel_priority: str,
    command: str,
) -> None:
    """
    Both channels carry ``foo 1.0``, and the lower-priority channel has the
    higher build number. Every channel priority should resolve the tie from
    the higher-priority channel. Disabled priority trades the channel order
    for a newer version, but not for a newer build of the same version.
    """
    monkeypatch.setenv("CONDA_CHANNEL_PRIORITY", channel_priority)
    reset_context()

    channel_a = tmp_path / "channel-a"
    _make_noarch_package(channel_a, "foo", "1.0", build="0")
    channel_b = tmp_path / "channel-b"
    _make_noarch_package(channel_b, "foo", "1.0", build="3", build_number=3)

    solver = Solver(
        prefix=str(tmp_path / "prefix"),
        channels=[Channel(str(channel_a)), Channel(str(channel_b))],
        subdirs=("noarch",),
        specs_to_add=("foo",),
        command=command,
    )
    solution = solver.solve_final_state()
    packages = {record.name: (record.version, record.build_number) for record in solution}
    assert packages == {"foo": ("1.0", 0)}


@pytest.mark.parametrize(
    "channel_priority",
    ["strict", "flexible", "disabled"],
)
@pytest.mark.usefixtures("solver_rattler")
def test_explicit_update_keeps_installed_package_whose_channel_is_gone(
    tmp_path: Path,
    tmp_env: TmpEnvFixture,
    conda_cli: CondaCLIFixture,
    monkeypatch: MonkeyPatch,
    channel_priority: str,
) -> None:
    """
    ``bar`` (installed) depends on ``foo>=2``. ``foo`` was installed at 2.0 from a channel that
    is no longer configured; the only active channel now offers ``foo`` at 1.0. Explicitly
    requesting an update of ``foo`` should keep the installed 2.0 (the only version that keeps
    ``bar`` satisfiable) instead of failing outright.

    Test that ``conda update`` will not change the installed packages, and that ``conda install``
    will raise ``RattlerUnsatisfiableError``.
    """
    monkeypatch.setenv("CONDA_CHANNEL_PRIORITY", channel_priority)
    reset_context()

    channel_b = tmp_path / "channel-b"
    _make_noarch_package(channel_b, "foo", "2.0")
    _make_noarch_package(channel_b, "bar", "1.0", depends=("foo>=2",))

    channel_a = tmp_path / "channel-a"
    _make_noarch_package(channel_a, "foo", "1.0")

    with tmp_env("--override-channels", f"--channel={channel_b}", "foo", "bar") as prefix:
        out, err, rc = conda_cli(
            "update",
            f"--prefix={prefix}",
            "--override-channels",
            f"--channel={channel_a}",
            "--dry-run",
            "--json",
            "foo",
        )
        assert rc == 0, err
        assert json.loads(out).get("message") == "All requested packages already installed."

        with pytest.raises(RattlerUnsatisfiableError):
            conda_cli(
                "install",
                f"--prefix={prefix}",
                "--override-channels",
                f"--channel={channel_a}",
                "--dry-run",
                "--json",
                "foo==1",
            )


@pytest.mark.parametrize(
    "channel_priority",
    ["strict", "flexible", "disabled"],
)
def test_channel_priority_keeps_installed_dependency_from_removed_channel(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
    channel_priority: str,
    tmp_env: TmpEnvFixture,
) -> None:
    """
    An active channel that happens to also publish an older `foo` must not
    take precedence over the already-installed, newer `foo` if it is a
    dependency of another package (bar).
    """
    monkeypatch.setenv("CONDA_CHANNEL_PRIORITY", channel_priority)
    reset_context()

    # "bar" and its dependency "foo=2.0" were originally installed from "chan-b",
    # which is no longer part of the active channel list below.
    channel_b = tmp_path / "channel-b"
    _make_noarch_package(channel_b, "foo", "2.0")
    _make_noarch_package(channel_b, "bar", "1.0", depends=("foo>=2",))

    # The only active channel, "chan-a", happens to also publish "foo", but only 1.0.
    chan_a = tmp_path / "chan-a"
    (chan_a / "noarch").mkdir(parents=True)
    (chan_a / "noarch" / "repodata.json").write_text(
        json.dumps(
            {
                "info": {"subdir": "noarch"},
                "packages": {
                    "foo-1.0-0.tar.bz2": {
                        "build": "0",
                        "build_number": 0,
                        "depends": [],
                        "constrains": [],
                        "md5": "0" * 32,
                        "name": "foo",
                        "noarch": "generic",
                        "sha256": "0" * 64,
                        "size": 1,
                        "subdir": "noarch",
                        "timestamp": 0,
                        "version": "1.0",
                    },
                },
                "packages.conda": {},
                "removed": [],
                "repodata_version": 1,
            }
        )
    )

    with tmp_env("--override-channels", f"--channel={channel_b}", "foo", "bar") as prefix:
        solver = Solver(
            prefix=prefix,
            channels=[Channel(str(chan_a))],
            subdirs=("noarch",),
        )
        solution = solver.solve_final_state(
            update_modifier=UpdateModifier.UPDATE_ALL, should_retry_solve=True
        )
        packages = {pkg.name: pkg.version for pkg in solution}
        assert "foo" in packages
        assert packages["foo"] == "2.0"
        assert "bar" in packages
        assert packages["bar"] == "1.0"


@pytest.mark.parametrize(
    "channel_priority",
    ["strict", "flexible", "disabled"],
)
def test_channel_priority_updates_installed_dependency(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
    channel_priority: str,
    tmp_env: TmpEnvFixture,
) -> None:
    """
    An active channel publishes a newer `foo` must take precedence
    over the already-installed, `foo`.
    """
    monkeypatch.setenv("CONDA_CHANNEL_PRIORITY", channel_priority)
    reset_context()

    # "bar" and its dependency "foo=2.0" were originally installed from "chan-b",
    # which is no longer part of the active channel list below.
    channel_b = tmp_path / "channel-b"
    _make_noarch_package(channel_b, "foo", "2.0")
    _make_noarch_package(channel_b, "bar", "1.0", depends=("foo>=2",))

    # The only active channel, "chan-a", happens to also publish "foo", but only 1.0.
    chan_a = tmp_path / "chan-a"
    (chan_a / "noarch").mkdir(parents=True)
    (chan_a / "noarch" / "repodata.json").write_text(
        json.dumps(
            {
                "info": {"subdir": "noarch"},
                "packages": {
                    "foo-1.0-0.tar.bz2": {
                        "build": "0",
                        "build_number": 0,
                        "depends": [],
                        "constrains": [],
                        "md5": "0" * 32,
                        "name": "foo",
                        "noarch": "generic",
                        "sha256": "0" * 64,
                        "size": 1,
                        "subdir": "noarch",
                        "timestamp": 0,
                        "version": "1.0",
                    },
                    "foo-3.0-0.tar.bz2": {
                        "build": "0",
                        "build_number": 0,
                        "depends": [],
                        "constrains": [],
                        "md5": "0" * 32,
                        "name": "foo",
                        "noarch": "generic",
                        "sha256": "0" * 64,
                        "size": 1,
                        "subdir": "noarch",
                        "timestamp": 0,
                        "version": "3.0",
                    },
                },
                "packages.conda": {},
                "removed": [],
                "repodata_version": 1,
            }
        )
    )

    with tmp_env("--override-channels", f"--channel={channel_b}", "foo", "bar") as prefix:
        solver = Solver(
            prefix=prefix,
            channels=[Channel(str(chan_a))],
            subdirs=("noarch",),
        )
        solution = solver.solve_final_state(update_modifier=UpdateModifier.UPDATE_ALL)
        packages = {pkg.name: pkg.version for pkg in solution}

        assert "foo" in packages
        assert packages["foo"] == "3.0"
        assert "bar" in packages
        assert packages["bar"] == "1.0"


def test_channel_priority_updates_installed_dependency_two(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
    tmp_env: TmpEnvFixture,
) -> None:
    """
    An active channel that publishes a newer `foo` must take precedence
    over the already-installed, `foo`. But should also try to minimize the
    change.
    """
    monkeypatch.setenv("CONDA_CHANNEL_PRIORITY", "strict")
    reset_context()

    # "bar" and its dependency "foo=2.0" were originally installed from "chan-b",
    # which is no longer part of the active channel list below.
    channel_b = tmp_path / "channel-b"
    _make_noarch_package(channel_b, "foo", "2.0")
    _make_noarch_package(channel_b, "bar", "1.0", depends=("foo>=2",))

    # The only active channel, "chan-a", happens to also publish "foo", but only 1.0.
    chan_a = tmp_path / "chan-a"
    (chan_a / "noarch").mkdir(parents=True)
    (chan_a / "noarch" / "repodata.json").write_text(
        json.dumps(
            {
                "info": {"subdir": "noarch"},
                "packages": {
                    "foo-1.0-0.tar.bz2": {
                        "build": "0",
                        "build_number": 0,
                        "depends": [],
                        "constrains": [],
                        "md5": "0" * 32,
                        "name": "foo",
                        "noarch": "generic",
                        "sha256": "0" * 64,
                        "size": 1,
                        "subdir": "noarch",
                        "timestamp": 0,
                        "version": "1.0",
                    },
                    "bar-3.0-0.tar.bz2": {
                        "build": "0",
                        "build_number": 0,
                        "depends": ["foo>=1"],
                        "constrains": [],
                        "md5": "0" * 32,
                        "name": "bar",
                        "noarch": "generic",
                        "sha256": "0" * 64,
                        "size": 1,
                        "subdir": "noarch",
                        "timestamp": 0,
                        "version": "3.0",
                    },
                },
                "packages.conda": {},
                "removed": [],
                "repodata_version": 1,
            }
        )
    )

    with tmp_env("--override-channels", f"--channel={channel_b}", "foo", "bar") as prefix:
        solver = Solver(
            prefix=prefix,
            channels=[Channel(str(chan_a))],
            subdirs=("noarch",),
        )
        solution = solver.solve_final_state(update_modifier=UpdateModifier.UPDATE_ALL)
        packages = {pkg.name: pkg.version for pkg in solution}

        # Should keep the package foo==2 from chan_b, since it satisfies the requirements
        # of the updated package bar.
        assert "foo" in packages
        assert packages["foo"] == "2.0"
        assert "bar" in packages
        assert packages["bar"] == "3.0"


@pytest.mark.parametrize("command", ["install", "update"])
def test_explicit_channel_excludes_installed_candidate(tmp_path, tmp_env, monkeypatch, command):
    monkeypatch.setenv("CONDA_CHANNEL_PRIORITY", "strict")
    monkeypatch.setenv("CONDA_AGGRESSIVE_UPDATE_PACKAGES", "")
    monkeypatch.setenv("CONDA_PINNED_PACKAGES", "")
    reset_context()

    channel_a = tmp_path / "channel-a"
    channel_b = tmp_path / "channel-b"
    _make_noarch_package(channel_a, "foo", "2.0")
    _make_noarch_package(channel_b, "foo", "1.0")

    with tmp_env(
        "foo", "--override-channels", "--channel", str(channel_a), "--solver=rattler"
    ) as prefix:
        requested = MatchSpec(name="foo", channel=Channel(str(channel_b)).canonical_name)
        solver = Solver(
            prefix=prefix,
            channels=(Channel(str(channel_b)),),
            subdirs=("noarch",),
            specs_to_add=(requested,),
            command=command,
        )
        result = {record.name: record for record in solver.solve_final_state()}
        assert result["foo"].version == "1.0"
        assert requested.match(result["foo"])


@pytest.mark.parametrize("solver_fixture", ("solver_rattler", "solver_libmamba"))
@pytest.mark.parametrize("openssl_build_number", (0, 2))
def test_can_update_env_with_python(
    tmp_path: Path,
    tmp_env: TmpEnvFixture,
    conda_cli: CondaCLIFixture,
    openssl_build_number: int,
    solver_fixture: str,
    request: FixtureRequest,
) -> None:
    """
    Ensure that we can run an update when python is in the environment and the
    channel changes, even if the new channel does not publish versions that are at
    least as new as the installed ones (e.g. moving from defaults to conda-forge).

    xref: https://github.com/conda/conda-rattler-solver/issues/135
    """
    request.getfixturevalue(solver_fixture)

    # Original environment, standing in for "defaults": python -> openssl=3.5, zlib.
    # pip is needed because conda adds it as a python dependency by default.
    channel_b = tmp_path / "channel-b"
    _make_noarch_package(channel_b, "pip", "25.0", depends=("python",))
    _make_noarch_package(
        channel_b,
        "openssl",
        "3.5.0",
        build=str(openssl_build_number),
        build_number=openssl_build_number,
    )
    _make_noarch_package(channel_b, "zlib", "1.3.2")
    _make_noarch_package(channel_b, "python", "3.13.1", depends=("openssl >=3", "zlib"))

    # The new channel, standing in for "conda-forge", has the same python and zlib
    # versions (zlib with a higher build number), but only an older openssl than
    # the one installed.
    chan_a = tmp_path / "chan-a"
    _make_noarch_package(chan_a, "pip", "25.0", depends=("python",))
    _make_noarch_package(chan_a, "openssl", "3.4.0")
    _make_noarch_package(chan_a, "zlib", "1.3.2", build="1", build_number=1)
    _make_noarch_package(chan_a, "python", "3.13.1", depends=("openssl >=3", "zlib"))

    with tmp_env("--override-channels", f"--channel={channel_b}", "python") as prefix:
        out, err, exc = conda_cli(
            "update",
            f"--prefix={prefix}",
            "--override-channels",
            f"--channel={chan_a}",
            "--all",
            "--dry-run",
            "--json",
            raises=DryRunExit,
        )
        data = json.loads(out)
        assert data["success"] is True, err

        # The version of openssl is unchanged
        linked = {pkg["name"]: pkg for pkg in data["actions"].get("LINK", ())}

        # zlib keeps its version but moves to the new channel's build
        assert linked["zlib"]["version"] == "1.3.2"
        assert linked["zlib"]["build_number"] == 1
        assert linked["zlib"]["channel"].endswith("chan-a")

        # python keeps its installed version
        assert linked.get("python", {"version": "3.13.1"})["version"] == "3.13.1"


@pytest.mark.skipif(
    "root_extras" not in inspect.signature(build_repodata_subset).parameters
    or Version(rattler.__version__) < Version("0.27.0"),
    reason="root_extras requires conda>=26.10 and py-rattler>=0.27",
)
@pytest.mark.usefixtures("solver_rattler")
def test_root_extras_reach_solution(
    http_test_server: HttpTestServerFixture, tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    """
    Extras on a requested spec are fetched from sharded repodata and solved, but only
    for the root package: pkg-b's own `more` extra (pkg-d) is never pulled in.

    https://github.com/conda/conda-rattler-solver/issues/155
    """
    import hashlib

    import msgpack
    from conda._private.zstd import compress  # same zstd backend conda uses

    # Create tiny sharded test channel
    noarch = http_test_server.directory / "noarch"
    noarch.mkdir()
    index = {
        "info": {"subdir": "noarch", "base_url": "", "shards_base_url": ""},
        "version": 1,
        "shards": {},
    }
    for name, extra_depends in {
        "pkg-a": {"cli": ["pkg-b"]},
        "pkg-b": {"more": ["pkg-d"]},
        "pkg-d": {},
    }.items():
        record = {
            "name": name,
            "version": "1.0",
            "build": "0",
            "build_number": 0,
            "extra_depends": extra_depends,
        }
        shard = compress(msgpack.packb({"packages.conda": {f"{name}-1.0-0.conda": record}}))
        digest = hashlib.sha256(shard).hexdigest()
        (noarch / f"{digest}.msgpack.zst").write_bytes(shard)
        index["shards"][name] = bytes.fromhex(digest)
    (noarch / "repodata_shards.msgpack.zst").write_bytes(compress(msgpack.packb(index)))
    monkeypatch.setattr(context, "repodata_use_shards", True)

    # Test that root extras are fetched from sharded repodata
    for spec, expected in (("pkg-a", {"pkg-a"}), ("pkg-a[extras=cli]", {"pkg-a", "pkg-b"})):
        solver = Solver(
            prefix=tmp_path / "env",
            channels=[Channel(http_test_server.url)],
            subdirs=("noarch",),
            specs_to_add=[spec],
            build_repodata_subset=build_repodata_subset,
        )
        assert {record.name for record in solver.solve_final_state()} == expected


@pytest.mark.parametrize("build", ["0", "x86_64_v3", "plugin-build"])
def test_virtual_package_build_is_preserved(build: str) -> None:
    record = PrefixRecord(name="__plugin", version="1.0", build=build, build_number=0)
    in_state = SimpleNamespace(virtual={record.name: record})

    (result,) = Solver._rattler_virtual_packages(None, in_state)

    assert result.name.normalized == record.name
    assert str(result.version) == record.version
    assert str(result.build_string) == build

# Copyright (C) 2022 Anaconda, Inc
# Copyright (C) 2023 conda
# SPDX-License-Identifier: BSD-3-Clause
from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
import time
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING

import msgpack
import pytest
import rattler
from conda._private.shards import ShardLike
from conda._private.zstd import compress
from conda.base.context import context, reset_context
from conda.common.url import path_to_url
from conda.core.exclude_newer import ExcludeNewerPolicy
from conda.core.subdir_data import SubdirData
from conda.gateways.logging import initialize_logging
from conda.gateways.shards import build_repodata_subset
from conda.models.channel import Channel, MultiChannel
from conda.models.match_spec import MatchSpec

from conda_rattler_solver.index import (
    RattlerIndexHelper,
    _ChannelRepoInfo,
    _is_sharded_repodata_enabled,
    _root_extras,
)
from conda_rattler_solver.solver import RattlerSolver
from conda_rattler_solver.state import SolverInputState, SolverOutputState
from conda_rattler_solver.utils import rattler_record_to_conda_record

if TYPE_CHECKING:
    from os import PathLike

    from conda.testing.fixtures import HttpTestServerFixture, TmpEnvFixture
    from pytest_benchmark.fixture import BenchmarkFixture


initialize_logging()
DATA = Path(__file__).parent / "data"
NOW = 1_700_000_000.0
DAY = 86400

CONDA_FORGE_WITH_SHARDS = "conda-forge"


def _make_cache_record(cache: Path, name: str, subdir: str, version: str = "1.0") -> Path:
    filename = f"{name}-{version}-0.conda"
    extracted = cache / f"{name}-{version}-0"
    info = extracted / "info"
    info.mkdir(parents=True)
    record = {
        "name": name,
        "version": version,
        "build": "0",
        "build_number": 0,
        "subdir": subdir,
        "depends": [],
    }
    if subdir == "noarch":
        record["noarch"] = "generic"
    (info / "index.json").write_text(json.dumps(record))
    (info / "repodata_record.json").write_text(
        json.dumps(
            {
                **record,
                "fn": filename,
                "channel": "https://example.invalid/channel",
                "url": f"https://example.invalid/channel/{subdir}/{filename}",
            }
        )
    )
    return extracted


@pytest.mark.parametrize("sparse", [True, False], ids=["sparse", "gateway"])
@pytest.mark.parametrize(
    "subdirs,cached,requested,expected_subdirs",
    [
        pytest.param(
            ("linux-64", "noarch"),
            (("native", "linux-64"), ("portable", "noarch")),
            ("native", "portable"),
            ("noarch", "linux-64"),
            id="mixed",
        ),
        pytest.param(
            ("linux-64", "noarch"),
            (("portable", "noarch"),),
            ("portable",),
            ("noarch",),
            id="only-noarch-cached",
        ),
        pytest.param(
            ("noarch",),
            (("portable", "noarch"),),
            ("portable",),
            ("noarch",),
            id="noarch-only-subdirs",
        ),
        pytest.param(
            ("linux-64", "osx-64", "noarch"),
            (("native-linux", "linux-64"), ("native-osx", "osx-64"), ("portable", "noarch")),
            ("native-linux", "native-osx", "portable"),
            ("noarch", "linux-64", "osx-64"),
            id="multiple-native-subdirs",
        ),
        pytest.param(
            ("linux-64",),
            (("native", "linux-64"),),
            ("native",),
            ("linux-64",),
            id="native-only-subdirs",
        ),
        pytest.param(("linux-64", "noarch"), (), (), (), id="empty-cache"),
        pytest.param(
            ("linux-64", "noarch"),
            (("other-platform", "osx-64"),),
            (),
            (),
            id="irrelevant-subdir",
        ),
    ],
)
def test_package_cache_sources(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sparse: bool,
    subdirs,
    cached,
    requested,
    expected_subdirs,
):
    cache = tmp_path / "pkgs"
    cache.mkdir()
    for name, subdir in cached:
        _make_cache_record(cache, name, subdir)
    index = RattlerIndexHelper(channels=(), subdirs=subdirs, pkgs_dirs=(str(cache),))
    lookups = []
    get_info = index.get_info

    def track_get_info(key, subdir=None):
        info = get_info(key) if subdir is None else get_info(key, subdir=subdir)
        lookups.append((subdir, info.repo.subdir))
        return info

    monkeypatch.setattr(index, "get_info", track_get_info)

    assert tuple(info.repo.subdir for info in index.solve_sources()) == expected_subdirs
    assert len(index._unlink_on_del) == len(expected_subdirs)
    assert index.n_packages() == len(requested)

    sources = index.solve_sources(sparse=sparse)
    if sparse:
        solved = asyncio.run(
            rattler.solve_with_sparse_repodata(specs=requested, sparse_repodata=sources)
        )
    else:
        solved = asyncio.run(rattler.solve(specs=requested, sources=sources, platforms=subdirs))
    assert {record.name.normalized for record in solved} == set(requested)
    for record in solved:
        lookups.clear()
        exported = rattler_record_to_conda_record(record, index=index)
        assert lookups == [(record.subdir, record.subdir)]
        assert exported.url == f"{cache.as_uri()}/{record.file_name}"
        assert exported.channel == Channel(str(cache))
        info = index.get_info(record.url.rsplit("/", 1)[0], subdir=record.subdir)
        assert info.repo.subdir == record.subdir
        assert info.channel == Channel(str(cache))


def test_package_cache_sources_skip_empty_digests(tmp_path: Path) -> None:
    cache = tmp_path / "pkgs"
    cache.mkdir()
    extracted = _make_cache_record(cache, "cached", "noarch")
    record_path = extracted / "info" / "repodata_record.json"
    record = json.loads(record_path.read_text())
    record["md5"] = ""
    record["sha256"] = ""
    record_path.write_text(json.dumps(record))

    index = RattlerIndexHelper(channels=(), subdirs=("noarch",), pkgs_dirs=(str(cache),))
    solved = asyncio.run(
        rattler.solve_with_sparse_repodata(
            specs=("cached",), sparse_repodata=index.solve_sources(sparse=True)
        )
    )
    assert [record.name.normalized for record in solved] == ["cached"]


@pytest.mark.parametrize(
    "subdirs,cached,missing_subdir,fallback_subdir",
    [
        pytest.param(
            ("linux-64", "noarch"),
            (("native", "linux-64"), ("portable", "noarch")),
            "osx-64",
            "linux-64",
            id="native-first",
        ),
        pytest.param(
            ("noarch", "linux-64"),
            (("native", "linux-64"), ("portable", "noarch")),
            "osx-64",
            "noarch",
            id="noarch-first",
        ),
        pytest.param(
            ("linux-64", "noarch"),
            (("portable", "noarch"),),
            "linux-64",
            "noarch",
            id="native-not-cached",
        ),
    ],
)
def test_package_cache_lookup_requires_requested_subdir(
    tmp_path: Path, subdirs, cached, missing_subdir, fallback_subdir
):
    cache = tmp_path / "pkgs"
    for name, subdir in cached:
        _make_cache_record(cache, name, subdir)
    index = RattlerIndexHelper(channels=(), subdirs=subdirs, pkgs_dirs=(str(cache),))

    assert index.get_info(cache.as_uri()).repo.subdir == fallback_subdir
    assert index.get_info(cache.as_uri(), subdir=None).repo.subdir == fallback_subdir
    with pytest.raises(KeyError):
        index.get_info(cache.as_uri(), subdir=missing_subdir)


@pytest.mark.parametrize("sparse", [True, False], ids=["sparse", "gateway"])
def test_package_cache_directory_priority(tmp_path: Path, sparse: bool):
    first, second = tmp_path / "first", tmp_path / "second"
    for cache, version in ((first, "1.0"), (second, "2.0")):
        _make_cache_record(cache, "portable", "noarch", version)
        _make_cache_record(cache, "native", "linux-64", version)
    subdirs = ("linux-64", "noarch")
    index = RattlerIndexHelper(channels=(), subdirs=subdirs, pkgs_dirs=(str(first), str(second)))

    assert [(info.full_url, info.repo.subdir) for info in index.solve_sources()] == [
        (first.as_uri(), "noarch"),
        (first.as_uri(), "linux-64"),
        (second.as_uri(), "noarch"),
        (second.as_uri(), "linux-64"),
    ]
    kwargs = {
        "specs": ("portable", "native"),
        "channel_priority": rattler.ChannelPriority.Strict,
    }
    if sparse:
        solved = asyncio.run(
            rattler.solve_with_sparse_repodata(
                **kwargs, sparse_repodata=index.solve_sources(sparse=True)
            )
        )
    else:
        solved = asyncio.run(
            rattler.solve(**kwargs, sources=index.solve_sources(), platforms=subdirs)
        )
    assert {record.name.normalized: str(record.version) for record in solved} == {
        "portable": "1.0",
        "native": "1.0",
    }
    for record in solved:
        exported = rattler_record_to_conda_record(record, index=index)
        assert exported.url == f"{first.as_uri()}/{record.file_name}"
        assert exported.channel == Channel(str(first))


@pytest.mark.parametrize("mixed_channels", [False, True])
@pytest.mark.parametrize("command", ["create", "update"])
def test_sharded_solve_without_temporary_repodata(
    tmp_path: Path, http_test_server, monkeypatch, mixed_channels, command
):
    noarch = http_test_server.directory / "noarch"
    noarch.mkdir()
    shard_index = {
        "info": {"subdir": "noarch", "base_url": "", "shards_base_url": ""},
        "version": 1,
        "shards": {},
    }
    for name, depends in (("foo", ["bar"]), ("bar", [])):
        record = {
            "name": name,
            "version": "1.0",
            "build": "0",
            "build_number": 0,
            "depends": depends,
        }
        shard = compress(msgpack.packb({"packages.conda": {f"{name}-1.0-0.conda": record}}))
        digest = hashlib.sha256(shard).digest()
        (noarch / f"{digest.hex()}.msgpack.zst").write_bytes(shard)
        shard_index["shards"][name] = digest
    (noarch / "repodata_shards.msgpack.zst").write_bytes(compress(msgpack.packb(shard_index)))

    def reject_temporary_repodata(*args, **kwargs):
        pytest.fail("Shard records must not be written to temporary repodata JSON")

    monkeypatch.setattr("conda_rattler_solver.index.NamedTemporaryFile", reject_temporary_repodata)
    monkeypatch.setattr(context, "repodata_use_shards", True)
    channels = [Channel(http_test_server.url)]
    requested = ["foo"]
    expected = {"foo", "bar"}
    if mixed_channels:
        channels.append(Channel(str(DATA / "mamba_repo")))
        requested.append("test-package")
        expected.add("test-package")
    prefix = tmp_path / "env"
    in_state = SolverInputState(prefix, requested=requested, command=command)
    index = RattlerIndexHelper(
        channels=channels,
        subdirs=("noarch",),
        in_state=in_state,
        build_repodata_subset=build_repodata_subset,
    )
    solver = RattlerSolver(prefix, channels=channels, subdirs=("noarch",), specs_to_add=requested)

    for _ in range(2):
        result = solver._solve_attempt(
            in_state, SolverOutputState(solver_input_state=in_state), index
        )
        assert isinstance(result, list), str(result)
        assert {record.name.normalized for record in result} == expected
        assert index.n_packages() == len(expected)
        assert {record.name for record in index.search("bar")} == {"bar"}
        index.reload_channel(channels[0])


def test_given_channels(monkeypatch: pytest.MonkeyPatch, tmp_path: PathLike):
    monkeypatch.setenv("CONDA_PKGS_DIRS", str(tmp_path))
    reset_context()
    rattler_index = RattlerIndexHelper.from_platform_aware_channel(
        channel=Channel("conda-test/noarch")
    )
    assert len(rattler_index._index) == 1

    conda_index = SubdirData(Channel("conda-test/noarch"))
    conda_index.load()

    assert rattler_index.n_packages() == len(tuple(conda_index.iter_records()))


@pytest.mark.parametrize(
    "only_tar_bz2",
    (
        pytest.param("1", id="CONDA_USE_ONLY_TAR_BZ2=true"),
        pytest.param("", id="CONDA_USE_ONLY_TAR_BZ2=false"),
    ),
)
def test_defaults_use_only_tar_bz2(monkeypatch: pytest.MonkeyPatch, only_tar_bz2: str):
    """
    Defaults is particular in the sense that it offers both .tar.bz2 and .conda for LOTS
    of packages. SubdirData ignores .tar.bz2 entries if they have a .conda counterpart.
    So if we count all the packages in each implementation, rattler's has way more.
    To remain accurate, we test this with `use_only_tar_bz2`:
        - When true, we only count .tar.bz2
        - When false, we only count .conda
    """
    monkeypatch.setenv("CONDA_USE_ONLY_TAR_BZ2", only_tar_bz2)
    reset_context()
    main_noarch_channel = Channel.from_url("https://repo.anaconda.com/pkgs/main/noarch")
    rattler_index = RattlerIndexHelper.from_platform_aware_channel(main_noarch_channel)
    assert len(rattler_index._index) == 1

    rattler_dot_conda_total = rattler_index.n_packages(
        filter_=lambda pkg: pkg.url.endswith(".conda")
    )
    rattler_tar_bz2_total = rattler_index.n_packages(
        filter_=lambda pkg: pkg.url.endswith(".tar.bz2")
    )

    conda_dot_conda_total = 0
    conda_tar_bz2_total = 0
    for channel_url in main_noarch_channel.urls(subdirs=("noarch",)):
        conda_index = SubdirData(Channel(channel_url))
        conda_index.load()
        for pkg in conda_index.iter_records():
            if pkg["url"].endswith(".conda"):
                conda_dot_conda_total += 1
            elif pkg["url"].endswith(".tar.bz2"):
                conda_tar_bz2_total += 1
            else:
                raise RuntimeError(f"Unrecognized package URL: {pkg['url']}")

    if only_tar_bz2:
        assert conda_tar_bz2_total == rattler_tar_bz2_total
        assert rattler_dot_conda_total == conda_dot_conda_total == 0
    else:
        assert conda_dot_conda_total == rattler_dot_conda_total
        assert conda_tar_bz2_total == rattler_tar_bz2_total


def test_reload_channels(tmp_path: Path):
    (tmp_path / "noarch").mkdir(parents=True, exist_ok=True)
    shutil.copy(DATA / "mamba_repo" / "noarch" / "repodata.json", tmp_path / "noarch")
    initial_repodata = (tmp_path / "noarch" / "repodata.json").read_text()
    index = RattlerIndexHelper(channels=[Channel(str(tmp_path))])
    initial_count = index.n_packages()
    SubdirData._cache_.clear()

    data = json.loads(initial_repodata)
    package = data["packages"]["test-package-0.1-0.tar.bz2"]
    data["packages"]["test-package-copy-0.1-0.tar.bz2"] = {**package, "name": "test-package-copy"}
    modified_repodata = json.dumps(data)
    (tmp_path / "noarch" / "repodata.json").write_text(modified_repodata)

    assert initial_repodata != modified_repodata
    # TODO: Remove this sleep after addressing
    # https://github.com/conda/conda/issues/13783
    time.sleep(1)
    index.reload_channel(Channel(str(tmp_path)))
    assert index.n_packages() == initial_count + 1


@pytest.mark.parametrize("subdirs", [("noarch",), ("linux-64", "noarch")])
def test_solve_sources_multichannel_grouping(tmp_path: Path, subdirs: tuple[str, ...]):
    """
    Each member of a multichannel (e.g. conda's 'defaults' or condarc's
    'custom_multichannels') becomes its own 'rattler.MultiSource' named after
    the multichannel, so specs naming the multichannel match any member while the members
    keep the priority order of the channel list. Standalone channels are
    passed through as-is.
    """
    repo_a, repo_b, standalone = tmp_path / "repo_a", tmp_path / "repo_b", tmp_path / "standalone"
    for repo in (repo_a, repo_b, standalone):
        shutil.copytree(DATA / "mamba_repo", repo)
        for subdir in subdirs:
            repodata = repo / subdir / "repodata.json"
            if not repodata.exists():
                repodata.parent.mkdir(parents=True, exist_ok=True)
                repodata.write_text(json.dumps({"info": {"subdir": subdir}, "packages": {}}))
    multichannel = MultiChannel("mygroup", (Channel(str(repo_a)), Channel(str(repo_b))))

    index = RattlerIndexHelper(channels=(multichannel, Channel(str(standalone))), subdirs=subdirs)

    sources = index.solve_sources()
    assert len(sources) == 2 + len(subdirs)
    for source, repo in ((sources[0], repo_a), (sources[1], repo_b)):
        assert isinstance(source, rattler.MultiSource)
        assert source.name == "mygroup"
        for member, subdir in zip(source.sources, subdirs, strict=True):
            assert isinstance(member, _ChannelRepoInfo)
            assert member.noauth_url == f"{path_to_url(str(repo))}/{subdir}"
    assert all(isinstance(source, _ChannelRepoInfo) for source in sources[2:])

    sparse = index.solve_sources(sparse=True)
    assert len(sparse) == 2 + len(subdirs)
    for source in sparse[:2]:
        assert isinstance(source, rattler.MultiSource)
        assert source.name == "mygroup"
        assert len(source.sources) == len(subdirs)
        assert all(isinstance(member, rattler.SparseRepoData) for member in source.sources)
    assert all(isinstance(source, rattler.SparseRepoData) for source in sparse[2:])


def test_solve_sources_empty_multichannel(tmp_path: Path):
    "Multichannels without members (e.g. 'local' without conda-build paths) are ignored."
    standalone = tmp_path / "standalone"
    shutil.copytree(DATA / "mamba_repo", standalone)

    index = RattlerIndexHelper(
        channels=(MultiChannel("empty-group", ()), Channel(str(standalone))), subdirs=("noarch",)
    )

    sources = index.solve_sources()
    assert len(sources) == 1
    assert isinstance(sources[0], _ChannelRepoInfo)
    assert index.solve_sources(sparse=True) == [sources[0].repo]


def test_solve_sources_multichannel_run_separation(tmp_path: Path):
    """
    A multichannel whose members are separated by other channels forms a
    separate group at each run, so the repodata order follows the channel list
    instead of pulling the whole multichannel to the first member's position.
    """
    repo_x, repo_y, standalone = tmp_path / "repo_x", tmp_path / "repo_y", tmp_path / "standalone"
    for repo in (repo_x, repo_y, standalone):
        shutil.copytree(DATA / "mamba_repo", repo)

    index = RattlerIndexHelper(
        channels=(
            MultiChannel("mygroup", (Channel(str(repo_x)),)),
            Channel(str(standalone)),
            MultiChannel("mygroup", (Channel(str(repo_y)),)),
        ),
        subdirs=("noarch",),
    )

    sources = index.solve_sources(sparse=True)
    assert len(sources) == 3
    first, middle, last = sources
    assert isinstance(first, rattler.MultiSource)
    assert first.name == "mygroup"
    assert len(first.sources) == 1
    assert isinstance(middle, rattler.SparseRepoData)
    assert isinstance(last, rattler.MultiSource)
    assert last.name == "mygroup"
    assert len(last.sources) == 1
    # each run holds its own member's repodata
    (first_record,) = first.sources[0].load_all_records()
    (last_record,) = last.sources[0].load_all_records()
    assert str(first_record.channel).rstrip("/") == path_to_url(str(repo_x))
    assert str(last_record.channel).rstrip("/") == path_to_url(str(repo_y))


def test_channel_plan_first_listing_wins(tmp_path: Path):
    "The first listing of a channel provides its URLs; later re-listings are skipped."
    repo = tmp_path / "repo"
    shutil.copytree(DATA / "mamba_repo", repo)
    index = RattlerIndexHelper(channels=[str(repo)], subdirs=("noarch",))
    plan = index._plan_channels(
        channels=(
            Channel("https://example.com/conda"),
            Channel("conda-forge"),
            Channel("https://example.com/t/some-token/conda"),
            Channel("https://user:pass@example.com/conda"),
        )
    )
    assert [(name, list(member_urls)) for name, member_urls in plan] == [
        (None, ["https://example.com/conda/noarch"]),
        (None, ["https://conda.anaconda.org/conda-forge/noarch"]),
    ]
    fetch_urls = [fetch_url for _, member_urls in plan for fetch_url in member_urls.values()]
    assert fetch_urls == [
        "https://example.com/conda/noarch",
        "https://conda.anaconda.org/conda-forge/noarch",
    ]


def test_channel_plan_authenticated_first(tmp_path: Path):
    "The first listing provides the credentials when it has any; re-listings are skipped."
    repo = tmp_path / "repo"
    shutil.copytree(DATA / "mamba_repo", repo)
    index = RattlerIndexHelper(channels=[str(repo)], subdirs=("noarch",))
    plan = index._plan_channels(
        channels=(
            Channel("https://example.com/t/some-token/conda"),
            Channel("https://example.com/conda"),
        )
    )
    fetch_urls = [fetch_url for _, member_urls in plan for fetch_url in member_urls.values()]
    assert fetch_urls == ["https://example.com/conda/t/some-token/noarch"]


@pytest.mark.parametrize("use_cdn", [False, True], ids=["channel-download", "cdn-download"])
def test_expanded_search_preserves_authenticated_downloads(http_test_server, monkeypatch, use_cdn):
    noarch = http_test_server.directory / "noarch"
    noarch.mkdir()
    info = {"subdir": "noarch"}
    if use_cdn:
        info["base_url"] = "https://cdn.example.test/packages/noarch/"
    filename = "demo-1.0-0.tar.bz2"
    (noarch / "repodata.json").write_text(
        json.dumps(
            {
                "info": info,
                "repodata_version": 2,
                "packages": {
                    filename: {
                        "name": "demo",
                        "version": "1.0",
                        "build": "0",
                        "build_number": 0,
                        "depends": [],
                        "subdir": "noarch",
                    }
                },
                "packages.conda": {},
            }
        )
    )
    authenticated = http_test_server.url.replace("http://", "http://user:password@")
    index = RattlerIndexHelper(channels=[Channel(authenticated)], subdirs=("noarch",))
    expanded = index._index
    monkeypatch.setattr(index, "_index", {})
    monkeypatch.setattr(index, "_get_root_package_from_shard", lambda names: expanded)

    (record,) = index.search("demo", search_expanded_index=True)

    assert record.channel.url(with_credentials=True) == f"{authenticated}/noarch"
    download_base = info["base_url"] if use_cdn else f"{authenticated}/noarch/"
    assert record.url == f"{download_base}{filename}"


def test_exclude_newer_prefers_indexed_timestamp(tmp_path: Path):
    noarch = tmp_path / "noarch"
    noarch.mkdir()

    def record(version: str, timestamp: float, indexed_timestamp: float | None) -> dict:
        return {
            "name": "foo",
            "version": version,
            "build": "0",
            "build_number": 0,
            "depends": [],
            "timestamp": int(timestamp),
            **({"indexed_timestamp": int(indexed_timestamp)} if indexed_timestamp else {}),
        }

    repodata = {
        "info": {"subdir": "noarch"},
        "packages": {
            "foo-1.0-0.tar.bz2": record("1.0", NOW - 3 * DAY, NOW - 2 * DAY),
            "foo-2.0-0.tar.bz2": record("2.0", NOW - 2 * DAY, NOW),
            "foo-3.0-0.tar.bz2": record("3.0", NOW - 2 * DAY, None),
        },
        "packages.conda": {},
    }
    (noarch / "repodata.json").write_text(json.dumps(repodata))

    index = RattlerIndexHelper(
        channels=(Channel(str(tmp_path)),),
        subdirs=("noarch",),
        # A package override keeps filtering in Python; a lone global cutoff goes to rattler.
        exclude_newer_policy=ExcludeNewerPolicy.from_values("", {"foo": "1d"}, now=NOW),
    )

    assert {record.version for record in index.search("foo")} == {"1.0", "3.0"}


def test_inactive_policy_preserves_indexed_timestamp(tmp_path: Path):
    noarch = tmp_path / "noarch"
    noarch.mkdir()
    (noarch / "repodata.json").write_text(
        json.dumps(
            {
                "info": {"subdir": "noarch"},
                "packages": {
                    "foo-1.0-0.tar.bz2": {
                        "name": "foo",
                        "version": "1.0",
                        "build": "0",
                        "build_number": 0,
                        "depends": [],
                        "timestamp": int((NOW - 3 * DAY) * 1000),
                        "indexed_timestamp": int((NOW - 2 * DAY) * 1000),
                    }
                },
                "packages.conda": {},
            }
        )
    )
    index = RattlerIndexHelper(channels=(Channel(str(tmp_path)),), subdirs=("noarch",))

    assert next(index.search("foo")).get("indexed_timestamp") == NOW - 2 * DAY


@pytest.mark.parametrize(
    ("name", "channel_url", "timestamp", "expected"),
    [
        ("openssl", "https://example.test/conda/linux-64", NOW - 60, True),
        ("numpy", "https://example.test/conda/linux-64", NOW - 2 * DAY, True),
        ("scipy", "https://example.test/conda/linux-64", NOW - 2 * DAY, False),
        ("scipy", "https://other.example.test/conda/linux-64", NOW - 2 * DAY, True),
        ("scipy", "https://unrestricted.example.test/conda/linux-64", NOW - 60, True),
    ],
)
def test_exclude_newer_record_filter_honors_package_and_channel_overrides(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    channel_url: str,
    timestamp: float,
    expected: bool,
):
    policy = ExcludeNewerPolicy.from_values(
        "1d",
        {"openssl": "false", "numpy": "1d"},
        channel_settings=(
            {"channel": "https://example.test/conda", "exclude_newer": "3d"},
            {"channel": "https://unrestricted.example.test/conda", "exclude_newer": False},
        ),
        now=NOW,
    )
    filename = f"{name}-1.0-0.tar.bz2"
    json_path = tmp_path / "repodata.json"
    json_path.write_text(
        json.dumps(
            {
                "info": {"subdir": "linux-64"},
                "packages": {
                    filename: {
                        "name": name,
                        "version": "1.0",
                        "build": "0",
                        "build_number": 0,
                        "depends": [],
                        "timestamp": int(timestamp * 1000),
                    }
                },
                "packages.conda": {},
            }
        )
    )
    monkeypatch.setattr(RattlerIndexHelper, "_fetch_channel", lambda self, url: (url, json_path))
    index = RattlerIndexHelper(
        channels=(channel_url.rsplit("/", 1)[0],),
        subdirs=("linux-64",),
        exclude_newer_policy=policy,
    )

    assert bool(list(index.search(name))) is expected


@pytest.mark.parametrize(
    ("package_group", "extension"),
    [
        ("packages", "tar.bz2"),
        ("packages.conda", "conda"),
        ("v3.tar.bz2", "tar.bz2"),
        ("v3.conda", "conda"),
        ("v3.whl", "whl"),
    ],
)
def test_exclude_newer_filters_all_repodata_groups(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    package_group: str,
    extension: str,
):
    policy = ExcludeNewerPolicy.from_values(
        "",
        {},
        channel_settings=({"channel": "https://example.test/conda", "exclude_newer": "1d"},),
        now=NOW,
    )
    channel_url = "https://example.test/conda/linux-64"
    repodata = {
        "info": {"subdir": "linux-64"},
        "packages": {},
        "packages.conda": {},
        "v3": {"tar.bz2": {}, "conda": {}, "whl": {}},
    }
    group = (
        repodata["v3"][package_group[3:]]
        if package_group.startswith("v3.")
        else repodata[package_group]
    )
    for name, timestamp in (("old", NOW - 2 * DAY), ("new", NOW - 60)):
        key = f"{name}-1.0-0" if package_group.startswith("v3.") else f"{name}-1.0-0.{extension}"
        group[key] = {
            "name": name,
            "version": "1.0",
            "build": "0",
            "build_number": 0,
            "depends": [],
            "fn": f"{name}-1.0-0.{extension}",
            "url": f"{channel_url}/{name}-1.0-0.{extension}",
            "timestamp": int(timestamp * 1000),
        }
    unknown_key = (
        "unknown-1.0-0" if package_group.startswith("v3.") else f"unknown-1.0-0.{extension}"
    )
    group[unknown_key] = {
        "name": "unknown",
        "version": "1.0",
        "build": "0",
        "build_number": 0,
        "depends": [],
        "fn": f"unknown-1.0-0.{extension}",
        "url": f"{channel_url}/unknown-1.0-0.{extension}",
    }

    json_path = tmp_path / "repodata.json"
    json_path.write_text(json.dumps(repodata))
    monkeypatch.setattr(RattlerIndexHelper, "_fetch_channel", lambda self, url: (url, json_path))
    index = RattlerIndexHelper(
        channels=("https://example.test/conda",),
        subdirs=("linux-64",),
        exclude_newer_policy=policy,
    )
    records = index.get_info(channel_url).repo.load_all_records(rattler.PackageFormatSelection.ALL)

    assert {record.file_name for record in records} == {
        f"old-1.0-0.{extension}",
        f"unknown-1.0-0.{extension}",
    }


@pytest.mark.parametrize(
    ("selector", "kept"),
    [
        ("https://example.test/conda/*/numpy-*", {"scipy", "wheel"}),
        ("https://files.example.test/packages", {"numpy", "scipy"}),
        ("https://example.test/conda", set()),
    ],
)
def test_exclude_newer_channel_selectors_match_package_urls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    selector: str,
    kept: set[str],
):
    """URL globs and a package's own download URL select single packages."""

    def record(name: str) -> dict:
        return {
            "name": name,
            "version": "1.0",
            "build": "0",
            "build_number": 0,
            "depends": [],
            "timestamp": int((NOW - 60) * 1000),
        }

    wheel_url = "https://files.example.test/packages/wheel-1.0-py3-none-any.whl"
    repodata = {
        "info": {"subdir": "linux-64"},
        "packages": {f"{name}-1.0-0.tar.bz2": record(name) for name in ("numpy", "scipy")},
        "packages.conda": {},
        "v3": {"whl": {"wheel-1.0-0": {**record("wheel"), "url": wheel_url}}},
    }
    json_path = tmp_path / "repodata.json"
    json_path.write_text(json.dumps(repodata))
    monkeypatch.setattr(RattlerIndexHelper, "_fetch_channel", lambda self, url: (url, json_path))
    policy = ExcludeNewerPolicy.from_values(
        "", {}, channel_settings=({"channel": selector, "exclude_newer": "1d"},), now=NOW
    )
    index = RattlerIndexHelper(
        channels=("https://example.test/conda",),
        subdirs=("linux-64",),
        exclude_newer_policy=policy,
    )
    records = index.get_info("https://example.test/conda/linux-64").repo.load_all_records(
        rattler.PackageFormatSelection.ALL
    )

    assert {record.name.source for record in records} == kept


@pytest.mark.benchmark
@pytest.mark.parametrize(
    ("policy", "kept"),
    [
        pytest.param(ExcludeNewerPolicy(), 20_000, id="none"),
        # rattler applies a global cutoff during the solve, so loading keeps every record.
        pytest.param(ExcludeNewerPolicy.from_values("1d", {}, now=NOW), 20_000, id="global"),
        pytest.param(
            ExcludeNewerPolicy.from_values(
                "",
                {},
                channel_settings=(
                    {"channel": "https://example.test/conda", "exclude_newer": "1d"},
                ),
                now=NOW,
            ),
            10_000,
            id="channel",
        ),
        pytest.param(
            ExcludeNewerPolicy.from_values(
                "",
                {},
                channel_settings=(
                    {"channel": "https://example.test/conda/*/pkg-1*", "exclude_newer": "1d"},
                ),
                now=NOW,
            ),
            15_000,
            id="url-glob",
        ),
    ],
)
def test_exclude_newer_repodata_load_benchmark(
    benchmark: BenchmarkFixture,
    tmp_path: Path,
    policy: ExcludeNewerPolicy,
    kept: int,
):
    """Load 20,000 records, every other one newer than the cutoff, under each policy shape."""
    repodata = {
        "info": {"subdir": "linux-64"},
        "packages": {
            f"pkg-{i:05}-1.0-0.tar.bz2": {
                "name": f"pkg-{i:05}",
                "version": "1.0",
                "build": "0",
                "build_number": 0,
                "depends": [],
                "timestamp": int((NOW - (60 if i % 2 else 2 * DAY)) * 1000),
            }
            for i in range(20_000)
        },
        "packages.conda": {},
    }
    json_path = tmp_path / "repodata.json"
    json_path.write_text(json.dumps(repodata))
    index = RattlerIndexHelper(channels=(), subdirs=("linux-64",), exclude_newer_policy=policy)

    info = benchmark(index._json_to_repo_info, "https://example.test/conda/linux-64", json_path)

    assert info.repo.record_count(rattler.PackageFormatSelection.ALL) == kept


def test_exclude_newer_filters_offline_cache_by_original_channel(tmp_path: Path):
    packages_dir = tmp_path / "pkgs"
    packages_dir.mkdir()
    channel_url = f"https://example.test/conda/{context.subdir}"
    for version, timestamp in (("1.0", NOW - 2 * DAY), ("2.0", NOW - 60)):
        filename = f"foo-{version}-0.conda"
        info_dir = packages_dir / f"foo-{version}-0" / "info"
        info_dir.mkdir(parents=True)
        record = {
            "name": "foo",
            "version": version,
            "build": "0",
            "build_number": 0,
            "depends": [],
            "subdir": context.subdir,
            "fn": filename,
            "channel": channel_url,
            "url": f"{channel_url}/{filename}",
            "timestamp": timestamp,
        }
        (info_dir / "index.json").write_text(json.dumps(record))
        (info_dir / "repodata_record.json").write_text(json.dumps(record))

    policy = ExcludeNewerPolicy.from_values(
        "",
        {},
        channel_settings=({"channel": "https://example.test/conda", "exclude_newer": "1d"},),
        now=NOW,
    )
    index = RattlerIndexHelper(
        channels=(),
        subdirs=(context.subdir, "noarch"),
        pkgs_dirs=(str(packages_dir),),
        exclude_newer_policy=policy,
    )

    assert {record.version for record in index.search("foo")} == {"1.0"}


def test_cache_keeps_indexed_timestamp_for_each_requested_subdir(tmp_path: Path):
    other_subdir = "linux-64" if context.subdir != "linux-64" else "osx-arm64"
    packages_dir = tmp_path / "pkgs"
    info_dir = packages_dir / "foo-1.0-0" / "info"
    info_dir.mkdir(parents=True)
    filename = "foo-1.0-0.conda"
    record = {
        "name": "foo",
        "version": "1.0",
        "build": "0",
        "build_number": 0,
        "depends": [],
        "subdir": other_subdir,
        "fn": filename,
        "channel": f"https://example.test/conda/{other_subdir}",
        "url": f"https://example.test/conda/{other_subdir}/{filename}",
        "timestamp": int(NOW * 1000),
        "indexed_timestamp": int(NOW * 1000),
    }
    for filename in ("index.json", "repodata_record.json"):
        (info_dir / filename).write_text(json.dumps(record))

    index = RattlerIndexHelper(
        channels=(),
        subdirs=(context.subdir, other_subdir, "noarch"),
        pkgs_dirs=(str(packages_dir),),
    )

    (found,) = index.search("foo")
    assert found.subdir == other_subdir
    assert found.get("indexed_timestamp") == NOW


def test_exclude_newer_filters_sharded_v3_records():
    url = "https://example.test/conda/noarch"
    repodata = {"info": {"subdir": "noarch", "base_url": url}, "v3": {}}
    for group, extension in (("tar.bz2", "tar.bz2"), ("conda", "conda"), ("whl", "whl")):
        repodata["v3"][group] = {
            f"foo-{version}-0": {
                "name": "foo",
                "version": version,
                "build": "0",
                "build_number": 0,
                "depends": [],
                "fn": f"foo-{version}-1.{extension}",
                "url": f"{url}/foo-{version}-1.{extension}",
                "timestamp": int(timestamp),
                "indexed_timestamp": int(timestamp * 1000),
            }
            for version, timestamp in (
                ("1.0", NOW - 2 * DAY),
                ("2.0", NOW - 60),
            )
        }
    shards = ShardLike(repodata, url)
    shards.visit_package("foo")
    index = RattlerIndexHelper(
        channels=(),
        subdirs=("noarch",),
        exclude_newer_policy=ExcludeNewerPolicy.from_values("", {"foo": "1d"}, now=NOW),
    )

    info = next(iter(index._load_repo_info_from_shards({url: shards}).values()))
    records = info.repo.load_all_records(rattler.PackageFormatSelection.ALL)

    assert {record.file_name for record in records} == {
        "foo-1.0-0.tar.bz2",
        "foo-1.0-0.conda",
        "foo-1.0-0.whl",
    }


def test_shard_lookup_preserves_metadata_from_loaded_repository(monkeypatch: pytest.MonkeyPatch):
    url = "https://example.test/conda/noarch"
    index = RattlerIndexHelper(
        channels=(),
        subdirs=("noarch",),
        exclude_newer_policy=ExcludeNewerPolicy(global_cutoff=NOW - DAY),
    )

    def load(name: str):
        filename = f"{name}-1.0-0.tar.bz2"
        record = {
            "name": name,
            "version": "1.0",
            "build": "0",
            "build_number": 0,
            "depends": [],
            "timestamp": int((NOW - 3 * DAY) * 1000),
            "indexed_timestamp": int((NOW - 2 * DAY) * 1000),
        }
        shards = ShardLike({"info": {"subdir": "noarch"}, "packages": {filename: record}}, url)
        shards.visit_package(name)
        return next(iter(index._load_repo_info_from_shards({url: shards}).values()))

    index._index[url] = load("foo")
    extra_info = load("bar")
    monkeypatch.setattr(index, "_get_root_package_from_shard", lambda names: {url: extra_info})

    assert next(index.search("foo")).get("indexed_timestamp") == NOW - 2 * DAY
    assert next(index.search("bar", search_expanded_index=True)).get("indexed_timestamp") == (
        NOW - 2 * DAY
    )


@pytest.mark.parametrize(
    "load_type,requested",
    [
        ("shard", ("python",)),
        ("shard", ("django", "celery")),
        ("shard", ("vaex",)),
        ("repodata", ("vaex",)),
        ("main", ()),
    ],
    ids=["shard-small", "shard-medium", "shard-large", "noshard", "main"],
)
def test_load_channel_repo_info_shards(
    load_type: str,
    requested: tuple[str, ...],
    tmp_env: TmpEnvFixture,
    monkeypatch: pytest.MonkeyPatch,
):
    """Exercise sharded vs classic repodata loading (networked).

    Shard cases must return a non-empty index with fewer packages than the full
    repodata.json for the same channel, confirming the subset path was taken.
    The noshard and main cases use full repodata.json and serve as the baseline.
    """
    load_channel = "defaults" if load_type == "main" else CONDA_FORGE_WITH_SHARDS

    monkeypatch.setattr(context, "repodata_use_shards", load_type == "shard")
    assert _is_sharded_repodata_enabled() == (load_type == "shard")

    if load_type == "shard":
        _build_repodata_subset = build_repodata_subset
    else:
        _build_repodata_subset = None

    with tmp_env("xz", "--solver=rattler") as prefix:
        in_state = SolverInputState(prefix, requested=requested)
        index_helper = RattlerIndexHelper(
            channels=[Channel(f"{load_channel}/{context.subdir}")],
            subdirs=(
                "noarch",
                context.subdir,
            ),
            in_state=in_state,
            build_repodata_subset=_build_repodata_subset,
        )

        assert len(index_helper._index) > 0

        if load_type == "shard":
            # Shards deliver a dependency-closure subset — must be smaller than full repodata.
            # Build the full-repodata baseline for the same channel to compare against.
            full_index = RattlerIndexHelper(
                channels=[Channel(f"{load_channel}/{context.subdir}")],
                subdirs=("noarch", context.subdir),
                in_state=in_state,
                build_repodata_subset=None,
            )
            shard_package_count = index_helper.n_packages()
            full_package_count = full_index.n_packages()
            assert shard_package_count > 0, "Shard index must contain at least one package"
            assert shard_package_count < full_package_count, (
                f"Shard index ({shard_package_count} packages) should be a strict subset of "
                f"full repodata ({full_package_count} packages)"
            )


def test_search_non_sharded_channels(tmp_path: Path):
    (tmp_path / "noarch").mkdir(parents=True, exist_ok=True)
    shutil.copy(DATA / "mamba_repo" / "noarch" / "repodata.json", tmp_path / "noarch")
    index = RattlerIndexHelper(channels=[Channel(str(tmp_path))])
    results = list(index.search("test-package"))
    assert len(results) == 1
    assert results[0].name == "test-package"


@pytest.mark.parametrize(
    "http_test_server",
    [DATA / "sharded_repo"],
    indirect=True,
)
def test_search_sharded_channels(tmp_path: Path, http_test_server: HttpTestServerFixture):
    """
    This test ensures that searching the index works for a sharded channel. When
    `search_expanded_index` is True, the search should be sure to build the
    repodata subset of the requested package to include it in the search results.
    Further, the search should not effect the internal index state.
    """
    url = http_test_server.url
    index = RattlerIndexHelper(
        channels=[Channel(url)],
        build_repodata_subset=build_repodata_subset,
        in_state=SolverInputState(tmp_path),
    )

    results = list(index.search("foo", search_expanded_index=True))
    assert len(results) == 1
    assert results[0].name == "foo"

    results = list(index.search("foo", search_expanded_index=False))
    assert len(results) == 0

    results = list(index.search("bar", search_expanded_index=True))
    assert len(results) == 1
    assert results[0].name == "bar"

    results = list(index.search("idontexist", search_expanded_index=True))
    assert len(results) == 0

    results = list(result for result in index.search("bar>2", search_expanded_index=True))
    assert len(results) == 0

    results = list(index.search("bar==1", search_expanded_index=True))
    assert len(results) == 1
    assert results[0].name == "bar"


@pytest.mark.parametrize(
    "http_test_server",
    [DATA / "sharded_repo"],
    indirect=True,
)
def test_search_sharded_channels_with_requested_packages(
    tmp_path: Path, http_test_server: HttpTestServerFixture
):
    """
    This test ensures that if a package is in the set of requested packages,
    it should not require loading the expanded index to find it.
    """
    url = http_test_server.url
    index = RattlerIndexHelper(
        channels=[Channel(url)],
        build_repodata_subset=build_repodata_subset,
        in_state=SolverInputState(tmp_path, requested=["foo"]),
    )

    results = list(index.search("foo", search_expanded_index=False))
    assert len(results) == 1
    assert results[0].name == "foo"

    results = list(index.search("bar", search_expanded_index=False))
    assert len(results) == 1
    assert results[0].name == "bar"

    results = list(index.search("idontexist", search_expanded_index=False))
    assert len(results) == 0

    results = list(index.search("idontexist", search_expanded_index=True))
    assert len(results) == 0


@pytest.mark.parametrize(
    "http_test_server",
    [DATA / "sharded_repo"],
    indirect=True,
)
def test_search_combo_sharded_channels(tmp_path: Path, http_test_server: HttpTestServerFixture):
    """
    This test ensures that searching the index works for a combination of sharded
    and non-sharded channels.
    """
    url = http_test_server.url
    (tmp_path / "noarch").mkdir(parents=True, exist_ok=True)
    shutil.copy(DATA / "mamba_repo" / "noarch" / "repodata.json", tmp_path / "noarch")

    index = RattlerIndexHelper(
        channels=[Channel(url), Channel(str(tmp_path))],
        build_repodata_subset=build_repodata_subset,
        in_state=SolverInputState(tmp_path),
    )

    results = list(index.search("foo", search_expanded_index=True))
    assert len(results) == 1
    assert results[0].name == "foo"

    results = list(index.search("foo", search_expanded_index=False))
    assert len(results) == 0

    results = list(index.search("bar", search_expanded_index=True))
    assert len(results) == 1
    assert results[0].name == "bar"

    results = list(index.search("test-package", search_expanded_index=True))
    assert len(results) == 1
    assert results[0].name == "test-package"


@pytest.mark.benchmark
@pytest.mark.parametrize("query", ["foo", "bar", "bar>2", "idontexist"])
@pytest.mark.parametrize("expand_search", [True, False])
@pytest.mark.parametrize(
    "http_test_server",
    [DATA / "sharded_repo"],
    indirect=True,
)
def test_query_search_benchmark(
    benchmark: BenchmarkFixture,
    tmp_path: Path,
    query: str,
    expand_search: bool,
    http_test_server: HttpTestServerFixture,
):
    """
    Benchmark searching for a package that does not exist in the loaded part of the index.

    Should observe that setting `search_expanded_index` to `True` will be much slower
    than when it is set to `False`. From the related unit tests, we can confirm that
    without using the `search_expanded_index` option, these searches will not find the
    requested package.
    """
    url = http_test_server.url
    index = RattlerIndexHelper(
        channels=[Channel(url)],
        build_repodata_subset=build_repodata_subset,
        in_state=SolverInputState(tmp_path),
    )

    def run():
        list(index.search(query, search_expanded_index=expand_search))

    benchmark(run)


@pytest.mark.benchmark
@pytest.mark.parametrize("query", ["foo", "bar", "bar>2", "idontexist"])
@pytest.mark.parametrize("expand_search", [True, False])
@pytest.mark.parametrize(
    "http_test_server",
    [DATA / "sharded_repo"],
    indirect=True,
)
def test_query_search_requested_packages_benchmark(
    benchmark: BenchmarkFixture,
    tmp_path: Path,
    query: str,
    expand_search: bool,
    http_test_server: HttpTestServerFixture,
):
    """
    Benchmark searching for packages with the context of a package already being requested.

    Should observe that searching the index for a package that has been requested as
    part of the input state should be about the same speed for searching with the
    `search_expanded_index` set to `True` or `False`.
    """
    url = http_test_server.url
    index = RattlerIndexHelper(
        channels=[Channel(url)],
        build_repodata_subset=build_repodata_subset,
        in_state=SolverInputState(tmp_path, requested=["foo"]),
    )

    def run():
        list(index.search(query, search_expanded_index=expand_search))

    benchmark(run)


@pytest.mark.parametrize(
    "requested,history,prune,expected",
    [
        pytest.param(["httpx", "numpy"], [], False, {}, id="no-extras"),
        pytest.param(
            ["httpx[extras=cli]", "numpy"], [], False, {"httpx": ["cli"]}, id="requested"
        ),
        pytest.param(
            ['httpx[extras="cli,http2"]', "requests[extras=socks]"],
            [],
            False,
            {"httpx": ["cli", "http2"], "requests": ["socks"]},
            id="several-packages-and-extras",
        ),
        pytest.param([], ["httpx[extras=cli]"], False, {"httpx": ["cli"]}, id="history-only"),
        # the solver uses the requested spec instead of the history one, so it wins
        pytest.param(
            ["httpx[extras=http2]"],
            ["httpx[extras=cli]"],
            False,
            {"httpx": ["http2"]},
            id="requested-overrides-history",
        ),
        pytest.param(["httpx"], ["httpx[extras=cli]"], False, {}, id="requested-without-extras"),
        pytest.param(
            ["numpy"],
            ["httpx[extras=cli]"],
            False,
            {"httpx": ["cli"]},
            id="history-kept-for-other-packages",
        ),
        # pruning acts as if there were no history
        pytest.param(["numpy"], ["httpx[extras=cli]"], True, {}, id="prune-ignores-history"),
        pytest.param(
            ["httpx[extras=http2]"],
            ["httpx[extras=cli]", "requests[extras=socks]"],
            True,
            {"httpx": ["http2"]},
            id="prune-keeps-requested",
        ),
    ],
)
def test_root_extras(requested, history, prune, expected):
    # minimal stand-in for SolverInputState with only what `_root_extras` reads
    state = SimpleNamespace(
        requested={s.name: s for s in map(MatchSpec, requested)},
        history={s.name: s for s in map(MatchSpec, history)},
        prune=prune,
    )
    assert _root_extras(state) == expected

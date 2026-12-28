from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sys
from collections import defaultdict
from contextlib import nullcontext
from functools import cache
from inspect import stack
from itertools import chain
from typing import TYPE_CHECKING

import rattler
from conda.base.constants import REPODATA_FN, ChannelPriority
from conda.base.context import context
from conda.common.constants import NULL
from conda.common.io import time_recorder
from conda.core.solve import Solver
from conda.exceptions import PackagesNotFoundError
from conda.models.channel import Channel
from conda.models.match_spec import MatchSpec
from conda.reporters import get_spinner
from rattler import __version__ as rattler_version
from rattler.exceptions import SolverError as RattlerSolverError

from . import __version__
from .exceptions import RattlerUnsatisfiableError
from .index import RattlerIndexHelper
from .state import SolverInputState, SolverOutputState
from .utils import (
    conda_match_spec_to_rattler_match_spec,
    conda_record_to_rattler_record,
    fix_version_field_for_conda_build,
    matchspec_from_solver_diagnostic,
    maybe_ignore_current_repodata,
    notify_conda_outdated,
    rattler_build_string,
    rattler_record_to_conda_record,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping
    from contextlib import AbstractContextManager
    from typing import Literal

    from boltons.setutils import IndexedSet
    from conda.auxlib import _Null
    from conda.base.constants import (
        DepsModifier,
        UpdateModifier,
    )
    from conda.common.path import PathType
    from conda.gateways.shards import BuildRepodataSubset
    from conda.models.records import PackageRecord

log = logging.getLogger(f"conda.{__name__}")

# py-rattler 0.30 tags problem nodes with "(A)", "(B)", ... so later lines can
# refer back to them with "as reported above". They are not part of the spec.
_PROBLEM_LABEL_RE = re.compile(r"^\([A-Z]+\)\s+")

CHANNEL_PRIORITY_MAP = {
    ChannelPriority.STRICT: rattler.ChannelPriority.Strict,
    ChannelPriority.FLEXIBLE: rattler.ChannelPriority.Flexible,
    # A variant of rattler's `Disabled` channel priority that uses the
    # channel order to break ties between candidates with the same version
    # before comparing build numbers.
    ChannelPriority.DISABLED: rattler.ChannelPriority.VersionFirst,
}


class RattlerSolver(Solver):
    MAX_SOLVER_ATTEMPTS_CAP = 10
    _uses_ssc = False
    # Set on the solve that `--update-deps` runs inside the outer solve, which
    # already shows the progress and the outdated conda notice.
    _nested = False
    supports_exclude_newer_global = True
    supports_exclude_newer_channel = True
    supports_exclude_newer_package = True

    @staticmethod
    @cache
    def user_agent() -> str:
        """
        Expose this identifier to allow conda to extend its user agent if required
        """
        return f"conda-rattler-solver/{__version__} py-rattler/{rattler_version}"

    def __init__(
        self,
        prefix: PathType,
        channels: Iterable[Channel | str],
        subdirs: Iterable[str] = (),
        specs_to_add: Iterable[MatchSpec | str] = (),
        specs_to_remove: Iterable[MatchSpec | str] = (),
        repodata_fn: str = REPODATA_FN,
        command: str | _Null = NULL,
        build_repodata_subset: BuildRepodataSubset | None = None,
    ):
        if specs_to_add and specs_to_remove:
            raise ValueError(
                "Only one of `specs_to_add` and `specs_to_remove` can be set at a time"
            )
        if specs_to_remove and command is NULL:
            command = "remove"

        self._unmerged_specs_to_add = frozenset(MatchSpec(spec) for spec in specs_to_add)
        self._build_repodata_subset = build_repodata_subset
        super().__init__(
            os.fspath(prefix),
            channels,
            subdirs=subdirs,
            specs_to_add=specs_to_add,
            specs_to_remove=specs_to_remove,
            repodata_fn=repodata_fn,
            command=command,
        )
        if self.subdirs is NULL or not self.subdirs:
            self.subdirs = context.subdirs
        if "noarch" not in self.subdirs:
            # Problem: Conda build generates a custom index which happens to "forget" about
            # noarch on purpose when creating the build/host environments, since it merges
            # both as if they were all in the native subdir. This causes package-not-found
            # errors because we are not using the patched index.
            # Fix: just add noarch to subdirs because it should always be there anyway.
            self.subdirs = (*self.subdirs, "noarch")

        self._repodata_fn = maybe_ignore_current_repodata(self._repodata_fn)

    def solve_final_state(
        self,
        update_modifier: UpdateModifier | _Null = NULL,
        deps_modifier: DepsModifier | _Null = NULL,
        prune: bool | _Null = NULL,
        ignore_pinned: bool | _Null = NULL,
        force_remove: bool | _Null = NULL,
        should_retry_solve: bool = False,
    ) -> IndexedSet[PackageRecord]:
        in_state = SolverInputState(
            prefix=self.prefix,
            requested=self.specs_to_add or self.specs_to_remove,
            update_modifier=update_modifier,
            deps_modifier=deps_modifier,
            prune=prune,
            ignore_pinned=ignore_pinned,
            force_remove=force_remove,
            command=self._command,
        )

        out_state = SolverOutputState(solver_input_state=in_state)

        # These tasks do _not_ require a solver...
        # TODO: Abstract away in the base class?
        if (maybe_final_state := out_state.early_exit()) is not None:
            return maybe_final_state

        channels = self._collect_channel_list(in_state)
        conda_build_channels = self._collect_channels_subdirs_from_conda_build(seen=set(channels))
        with self._spinner(
            self._collect_all_metadata_spinner_message(channels, conda_build_channels),
        ):
            index = self._collect_all_metadata(
                channels=channels,
                conda_build_channels=conda_build_channels,
                subdirs=self.subdirs,
                in_state=in_state,
            )

        with self._spinner(self._solving_loop_spinner_message()):
            out_state.check_for_pin_conflicts(index)
            # This function will copy and mutate `out_state`
            # Make sure we get the latest copy to return the correct solution below
            try:
                out_state = self._solving_loop(in_state, out_state, index)
            except RattlerUnsatisfiableError:
                if not in_state.is_updating:
                    raise
                # Keep build floors throughout the normal conflict retries. Only
                # an otherwise unsatisfiable update may lower dependency builds.
                # The fallback reuses the input state, whose pins are already validated.
                out_state = self._solving_loop(
                    in_state,
                    SolverOutputState(solver_input_state=in_state),
                    index,
                    allow_build_downgrades=True,
                )
            self.neutered_specs = tuple(out_state.neutered.values())
            solution = out_state.current_solution

        # Check whether conda can be updated; this is normally done in .solve_for_diff()
        # but we are doing it now so we can reuse in_state and friends
        if not self._nested:
            self._notify_conda_outdated(None, self.prefix, index, solution)

        return solution

    # region Metadata collection

    def _collect_all_metadata_spinner_message(
        self,
        channels: Iterable[Channel],
        conda_build_channels: Iterable[Channel | str] = (),
    ) -> str:
        if self._called_from_conda_build():
            msg = "Reloading output folder"
            if conda_build_channels:
                names = list(
                    dict.fromkeys([Channel(c).canonical_name for c in conda_build_channels])
                )
                msg += f" ({', '.join(names)})"
            return msg

        canonical_names = list(dict.fromkeys([c.canonical_name for c in channels]))
        if len(canonical_names) > 1:
            canonical_names_dashed = "\n - ".join(canonical_names)
            channels_line = f"Channels:\n - {canonical_names_dashed}\n"
        else:
            channels_line = f"Channel: {''.join(canonical_names) or 'N/A'}\n"
        return (
            f"{channels_line}"
            f"Platform: {context.subdir}\n"
            f"Target prefix: {'<dry run>' if context.dry_run else self.prefix}\n"
            f"Collecting package metadata ({self._repodata_fn})"
        )

    def _collect_channel_list(self, in_state: SolverInputState) -> list[Channel]:
        # Aggregate channels and subdirs
        deduped_channels = {}
        for channel in chain(
            self.channels, in_state.channels_from_specs(), in_state.maybe_free_channel()
        ):
            if channel_platform := getattr(channel, "platform", None):
                if channel_platform not in self.subdirs:
                    log.info(
                        "Channel %s defines platform %s which is not part of subdirs=%s. "
                        "Ignoring platform attribute...",
                        channel,
                        channel_platform,
                        self.subdirs,
                    )
                # Remove 'Channel.platform' to avoid missing subdirs. Channel.urls() will ignore
                # our explicitly passed subdirs if .platform is defined!
                channel = Channel(**{k: v for k, v in channel.dump().items() if k != "platform"})
            deduped_channels[channel] = None
        return list(deduped_channels)

    def _collect_channels_subdirs_from_conda_build(
        self,
        seen: set[Channel] | None = None,
    ) -> list[Channel]:
        if self._called_from_conda_build():
            seen = seen or set()
            # We need to recover the local dirs (conda-build's local, output_folder, etc)
            # from the index. This is a bit of a hack, but it works.
            conda_build_channels = {}
            for record in self._index or {}:
                if record.channel.scheme == "file":
                    # Remove 'Channel.platform' to avoid missing subdirs. Channel.urls()
                    # will ignore our explicitly passed subdirs if .platform is defined!
                    channel = Channel(
                        **{k: v for k, v in record.channel.dump().items() if k != "platform"}
                    )
                    if channel not in seen:
                        conda_build_channels.setdefault(channel)
            return list(conda_build_channels)
        return []

    @time_recorder(module_name=__name__)
    def _collect_all_metadata(
        self,
        channels: Iterable[Channel],
        conda_build_channels: Iterable[Channel],
        subdirs: Iterable[str],
        in_state: SolverInputState,
    ) -> RattlerIndexHelper:
        index = RattlerIndexHelper(
            channels=[*conda_build_channels, *channels],
            subdirs=subdirs,
            repodata_fn=self._repodata_fn,
            pkgs_dirs=context.pkgs_dirs if context.offline else (),
            in_state=in_state,
            build_repodata_subset=self._build_repodata_subset,
            exclude_newer_policy=self.exclude_newer_policy,
        )
        for channel in conda_build_channels:
            index.reload_channel(channel)
        return index

    # endregion
    # region Solve

    def _spinner(self, message: str) -> AbstractContextManager:
        return nullcontext() if self._nested else get_spinner(message)

    def _solving_loop_spinner_message(self) -> str:
        """This shouldn't be our responsibility, but the CLI / app's..."""
        prefix_name = os.path.basename(self.prefix)
        if self._called_from_conda_build():
            if "_env" in prefix_name:
                env_name = "_".join(prefix_name.split("_")[:3])
                return f"Solving environment ({env_name})"
            else:
                # https://github.com/conda/conda-build/blob/e0884b626a/conda_build/environ.py#L1035-L1036
                return "Getting pinned dependencies"
        return "Solving environment"

    def _solving_loop(
        self,
        in_state: SolverInputState,
        out_state: SolverOutputState,
        index: RattlerIndexHelper,
        *,
        allow_build_downgrades: bool = False,
    ) -> SolverOutputState:
        solution = None
        if n_installed := len(in_state.installed):
            max_attempts = min(n_installed, self.MAX_SOLVER_ATTEMPTS_CAP)
        else:
            max_attempts = 1
        for attempt in range(1, max_attempts + 1):
            log.debug("Starting solver attempt %s", attempt)
            solution = self._solve_attempt(
                in_state,
                out_state,
                index,
                attempt=attempt,
                allow_build_downgrades=allow_build_downgrades,
            )
            if not isinstance(solution, Exception):  # Found a solution, stop trying
                break
            out_state = SolverOutputState(
                solver_input_state=in_state,
                records=dict(out_state.records),
                for_history=dict(out_state.for_history),
                neutered=dict(out_state.neutered),
                conflicts=dict(out_state.conflicts),
                pins=dict(out_state.pins),
            )
        else:
            # Didn't find a solution after all attempts, let's unfreeze everything
            out_state.conflicts.update(
                {
                    name: record.to_match_spec()
                    for name, record in in_state.installed.items()
                    if not record.is_unmanageable
                }
            )
            solution = self._solve_attempt(
                in_state,
                out_state,
                index,
                attempt=attempt + 1000,  # last attempt
                allow_build_downgrades=allow_build_downgrades,
            )
            if isinstance(solution, Exception) or solution is None:
                exc = RattlerUnsatisfiableError(solution or "Could not find solution")
                exc.allow_retry = False
                raise exc

        # We didn't fail? Nice, let's return the calculated state
        self._export_solved_records(solution, out_state, index)

        # Run post-solve tasks
        out_state.post_solve(solver=self)

        return out_state

    def _solve_attempt(
        self,
        in_state: SolverInputState,
        out_state: SolverOutputState,
        index: RattlerIndexHelper,
        attempt: int = 0,
        *,
        allow_build_downgrades: bool = False,
    ) -> RattlerSolverError | list[rattler.RepoDataRecord]:
        """
        The solver in rattler is declarative: you pass the things you want
        and it returns either a solution or an exception with the conflicts.
        There's no concept of 'remove'. Thus, we need to structure the requests
        a bit differently than in classic or libmamba.

        The solver API offers these categories:

        - specs: MatchSpecs to _install_.
        - constraints: Additional conditions (as MatchSpecs) to meet,
          _if_ the package mentioned ends up in the install list.
        - locked_packages: Preferred records (useful to minimize number of updates and respect
          the installed packages, history or lockfiles).
        - pinned_packages: Records that MUST be present if needed. It will not allow any other
          variant.
        - additional_packages: Records that should be included in the solve, but should not be
          preferred. Can be useful to represent packages that are already installed in the prefix.
        - virtual_packages: Details of the system.
        """
        solve_kwargs = {
            **self._collect_specs(in_state, out_state),
            "virtual_packages": self._rattler_virtual_packages(in_state),
            "channel_priority": CHANNEL_PRIORITY_MAP[context.channel_priority],
            "strategy": "highest",
            "add_pip_as_python_dependency": context.add_pip_as_python_dependency,
            # rattler filters every source by format, including the wrappers used for updates
            "package_format_selection": index._package_format,
        }
        if in_state.is_updating:
            # MatchSpec fields are combined with AND, so a build-number constraint
            # would also reject newer versions whose build numbers start over at zero.
            # Reject only lower builds of the installed version as records are loaded.
            solve = rattler.solve
            sources = index.solve_sources(allow_build_downgrades=allow_build_downgrades)
            solve_kwargs.update(sources=sources, platforms=index._subdirs)
        else:
            solve = rattler.solve_with_sparse_repodata
            solve_kwargs.update(sparse_repodata=index.solve_sources(sparse=True))
        cleared = {}
        if (cutoff := index.exclude_newer_cutoff) is not None:
            # Same rules as conda: indexed time, then build time; records without either stay.
            solve_kwargs.update(exclude_newer=cutoff, timestamp_policy="allow-missing")
            # rattler also drops installed records past the cutoff; conda only checks new links.
            for key in ("locked_packages", "pinned_packages", "additional_packages"):
                for record in solve_kwargs.get(key, ()):
                    if (timestamp := record.indexed_timestamp or record.timestamp) and (
                        timestamp > cutoff
                    ):
                        cleared[record.url] = (record.indexed_timestamp, record.timestamp)
                        record.indexed_timestamp = record.timestamp = None
        if log.isEnabledFor(logging.DEBUG):
            dumped = json.dumps(solve_kwargs, indent=2, default=str, sort_keys=True)
            log.debug("Solver input for attempt %s:\n%s", attempt, dumped)
        try:
            solution = asyncio.run(solve(**solve_kwargs))
        except RattlerSolverError as exc:
            self._maybe_raise_for_problems(str(exc), in_state, out_state)
            return exc
        else:
            out_state.conflicts.clear()
            # Exported records are linked as-is, so give kept installed ones their times back.
            for record in solution:
                if times := cleared.get(record.url):
                    record.indexed_timestamp, record.timestamp = times
            return solution

    def _collect_specs(
        self,
        in_state: SolverInputState,
        out_state: SolverOutputState,
    ) -> dict[str, list[rattler.MatchSpec] | list[rattler.PackageRecord]]:
        """
        The solve functions in rattler expect four types of input:

        - specs: The explicitly requested match specs to install
        - constraints: Additional constraints to be considered by the solver. They won't be
            necessarily installed, but if present, they have to comply with the constraint.
        - locked_packages: Prefer these records over alternatives. Useful to
            favour already installed packages instead of mindlessly upgrading. That said,
            if necessary for the solution, they will be changed.
        - pinned_packages: Like locked packages, but stronger. These are considered frozen!

        Note: This is confusing with the nomenclature followed in libmamba, where pinning and
        locking were swapped in meaning. Additionally, conda classic pins are actually better
        expressed as constraints in rattler.
        """
        if in_state.is_removing:
            return self._collect_specs_for_remove(in_state, out_state)
        elif self._called_from_conda_build():
            return self._collect_specs_for_conda_build(in_state)
        else:
            return self._collect_specs_main(in_state, out_state)

    def _collect_specs_main(
        self,
        in_state: SolverInputState,
        out_state: SolverOutputState,
    ) -> dict[str, list[rattler.MatchSpec] | list[rattler.PackageRecord]]:
        """
        See docstring for ._collect_specs() for more details about rattler.solve() API.
        """
        specs: list[rattler.MatchSpec] = []
        constraints: list[rattler.MatchSpec] = []
        locked_packages: list[rattler.PackageRecord] = []
        pinned_packages: list[rattler.PackageRecord] = []

        protected: set[str] = {
            # we do not include history on purpose (but history is "protected" too)
            *in_state.aggressive_updates,
            *in_state.pinned,
            *in_state.do_not_remove,
        }
        # When the Python version changes, this implies all packages depending on
        # python will be reinstalled too. This can mean that we'll have to try for every
        # installed package to result in a conflict before we get to actually solve everything
        # A workaround is to let all non-noarch python-depending specs to "float" by marking
        # them as a conflict preemptively.
        python_version_might_change = False
        installed_python = in_state.installed.get("python")
        to_be_installed_python = out_state.specs.get("python")
        if installed_python and to_be_installed_python:
            python_version_might_change = not to_be_installed_python.match(installed_python)

        # TODO: Make in_state.requested a dict[str, list[MatchSpec]]
        # This makes tests/core/test_solve.py::test_globstr_matchspec_compatible
        # and test_globstr_matchspec_non_compatible pass
        requested_specs = defaultdict(list)
        for spec in self._unmerged_specs_to_add:
            requested_specs[spec.name].append(spec)

        python_requested = requested_specs.get("python", ())
        keep_python_dependencies = (
            in_state.is_updating
            and installed_python is not None
            and bool(python_requested)
            and all(spec.is_name_only_spec for spec in python_requested)
        )

        for name in out_state.specs:
            if "*" in name:
                continue

            installed: PackageRecord = in_state.installed.get(name)
            requested: list[MatchSpec] = requested_specs.get(name)
            history: MatchSpec = in_state.history.get(name)
            pinned: MatchSpec = in_state.pinned.get(name)
            conflicting: MatchSpec = out_state.conflicts.get(name)
            depends_on_changing_python = False
            if python_version_might_change and installed and installed.noarch is None:
                for dep in installed.depends:
                    if MatchSpec(dep).name in ("python", "python_abi"):
                        depends_on_changing_python = True
                        break

            # Block A: Handle user- or conda-defined pins (constraints, in rattler's API)
            if pinned:
                if not pinned.is_name_only_spec:
                    if installed:
                        specs.append(name)
                    # conda-style pins (with version specs) are considered a constraint
                    # name-only pins are considered 'frozen' if also installed (see below)
                    constraints.append(pinned)
            elif name == "python" and installed and not requested:
                # Classic major.minor business rule: do not float python beyond X.Y.*
                # unless the user requested python explicitly. Compatible with
                # always_update / --update-all so patch releases can still be taken.
                pyver = ".".join(installed.version.split(".")[:2])
                constraints.append(f"python {pyver}.*")

            protect_conda = name == "conda" and in_state.is_conda_prefix and installed
            # A requested or pinned version that rejects the installed conda overrides the floor
            conda_floor = protect_conda and all(
                not spec.version or spec.version.match(installed.version)
                for spec in (*(requested or ()), pinned)
                if spec
            )
            if conda_floor:
                constraints.append(MatchSpec(name="conda", version=f">={installed.version}"))

            # Prevent downgrades during updates, unless a previous attempt reported this
            # package as conflicting (e.g. switching channels may require an older version)
            if (
                in_state.is_updating
                and installed
                and not installed.is_unmanageable
                and not conflicting
                and not protect_conda
            ):
                constraints.append(MatchSpec(name=name, version=f">={installed.version}"))

            # Block B: main logic for user requests and installed packages
            if requested:
                specs.extend(requested)
            elif name in in_state.always_update:
                if in_state.update_modifier.UPDATE_ALL and conflicting and not history:
                    # with --update-all, all packages will be requested, but sometimes
                    # an update needs to drop a dependency. If there are conflicts
                    # and the dep was not in history, we do NOT add it
                    if conda_floor:
                        specs.append(name)
                else:
                    specs.append(name)
            # These specs are "implicit"; the solver logic massages them for better UX
            # as long as they don't cause trouble
            elif in_state.prune:
                # If prune is enabled, conda will act as if there were no history
                # or installed packages freezing. Akin to creating an environment from scratch.
                continue
            elif (
                keep_python_dependencies
                and installed
                and name in in_state.do_not_remove
                and not conflicting
            ):
                # Retain the installed package and its actual dependency requirements.
                # A conflict releases this record on the next solve attempt.
                specs.append(history or name)
                pinned_packages.append(installed)
            elif history:
                if conflicting and history.strictness == 3:
                    # relax name-version-build (strictness=3) history specs that cause
                    # conflicts this is called neutering and makes
                    # test_neutering_of_historic_specs pass
                    version = str(history.version or "")
                    if version.startswith("=="):
                        spec_str = f"{name} {version[2:]}"
                    elif version.startswith(("!=", ">", "<")):
                        spec_str = f"{name} {version}"
                    elif version:
                        spec_str = f"{name} {version}.*"
                    else:  # should not happen
                        spec_str = name
                    specs.append(spec_str)
                else:
                    specs.append(history)
                    if (
                        in_state.update_modifier.FREEZE_INSTALLED
                        and not conflicting
                        and not depends_on_changing_python
                    ):
                        pinned_packages.append(installed)
                    else:
                        locked_packages.append(installed)
            elif installed:
                # rattler.solve() API is declarative. Anything not requested may get removed.
                # In this block we need to make sure that installed packages remain installed
                # unless they are conflicting. We also need to handle frozen pkgs and pins.
                # By default, conda tries to freeze everything else as installed,
                # but if one of those creates a conflict, we don't freeze it (pin it), we
                # just marked it as preferred (locked) and make sure their name is in the install
                # list so it doesn't get accidentally removed.

                action: Literal[
                    "freeze",  # cannot change, MUST be kept as is
                    "lock",  # should not change, but MAY change
                    None,
                ]
                # TODO: Study whether we want to keep all not conflicting installed packages around
                # This may prevent environments from dropping transitive deps they no longer need.
                keep: bool = not conflicting or (
                    keep_python_dependencies and name in in_state.do_not_remove
                )

                # Name-only user pins act as freezing pins (instead of a constraint)
                if pinned and pinned.is_name_only_spec:
                    action = "freeze"
                    keep = True  # always keep name-only pins, even if that causes a conflict
                elif depends_on_changing_python:
                    action = None
                elif name in protected:
                    action = "lock"
                elif in_state.update_modifier.FREEZE_INSTALLED and not conflicting:
                    # the value provided by the CLI option
                    action = "freeze"
                else:
                    action = "lock"

                if keep:
                    specs.append(installed.name)

                if action == "freeze":
                    pinned_packages.append(installed)
                elif action == "lock":
                    locked_packages.append(installed)

        if in_state.is_updating:
            for i, spec in enumerate(specs):
                spec = MatchSpec(spec)
                if spec.get_raw_value("url"):
                    # Gateway treats URL specs as download requests. Keep URL matching
                    # in constraints so queries use only conda's cached records.
                    constraints.append(spec)
                    specs[i] = MatchSpec(
                        {
                            field: value
                            for field in MatchSpec.FIELD_NAMES
                            if field != "url" and (value := spec.get_raw_value(field)) is not None
                        }
                    )

        return {
            "specs": [conda_match_spec_to_rattler_match_spec(spec) for spec in specs],
            "constraints": [conda_match_spec_to_rattler_match_spec(spec) for spec in constraints],
            "locked_packages": [
                conda_record_to_rattler_record(record) for record in locked_packages
            ],
            "pinned_packages": [
                conda_record_to_rattler_record(record) for record in pinned_packages
            ],
            "additional_packages": [
                conda_record_to_rattler_record(record)
                for record in in_state.installed.values()
                if all(
                    not (channel := spec.get_raw_value("channel"))
                    or MatchSpec(channel=channel).match(record)
                    for spec in requested_specs.get(record.name, ())
                )
            ],
        }

    def _collect_specs_for_remove(
        self,
        in_state: SolverInputState,
        out_state: SolverOutputState,
    ) -> dict[str, list[rattler.MatchSpec] | list[rattler.PackageRecord]]:
        """
        See docstring for ._collect_specs() for general details.

        The solve functions in rattler don't have a notion of 'removing' packages. They
        always assume you are expressing everything you want in the environment. With
        that mindset, 'removing' a package just means stop asking for it. This mostly
        translates into an impossible constraint (`package<0.0.0.dev0`) so that
        package is excluded. The unfreeze-if-conflicting loop takes care of the rest.
        """
        specs: list[rattler.MatchSpec] = []
        constraints: list[rattler.MatchSpec] = []
        locked_packages: list[rattler.PackageRecord] = []
        pinned_packages: list[rattler.PackageRecord] = []

        # conda remove allows globbed names; make sure we don't install those!
        remove = set()
        for requested_name, requested_spec in in_state.requested.items():
            if "*" in requested_name:
                for installed_name, installed_record in in_state.installed.items():
                    if requested_spec.match(installed_record):
                        remove.add(installed_name)
            else:
                remove.add(requested_name)

        for name in out_state.specs:
            if "*" in name:
                continue

            installed: PackageRecord = in_state.installed.get(name)
            history: MatchSpec = in_state.history.get(name)
            pinned: MatchSpec = in_state.pinned.get(name)
            conflicting: MatchSpec = out_state.conflicts.get(name)

            if name in remove:
                constraints.append(f"{name}<0.0.0dev0")
                continue
            if pinned:
                if pinned.is_name_only_spec and installed:
                    pinned_packages.append(installed)
                else:
                    constraints.append(pinned)
            if name == "conda" and installed and in_state.is_conda_prefix:
                # Keep the running conda installed; a pin that rejects its version may move it
                if pinned and pinned.version and not pinned.version.match(installed.version):
                    specs.append(name)
                else:
                    specs.append(MatchSpec(name="conda", version=f">={installed.version}"))
            if installed:
                if name in in_state.aggressive_updates:
                    specs.append(name)
                elif not conflicting:
                    # TODO: Do this even if not installed (e.g. force removed previously?)
                    if history or installed.subdir == "pypi":
                        specs.append(history or name)
                    locked_packages.append(installed)

        return {
            "specs": [conda_match_spec_to_rattler_match_spec(spec) for spec in specs],
            "constraints": [conda_match_spec_to_rattler_match_spec(spec) for spec in constraints],
            "locked_packages": [
                conda_record_to_rattler_record(record) for record in locked_packages
            ],
            "pinned_packages": [
                conda_record_to_rattler_record(record) for record in pinned_packages
            ],
            # Keep unlocked installed packages selectable even without channel repodata.
            "additional_packages": [
                conda_record_to_rattler_record(record)
                for name, record in in_state.installed.items()
                if name not in remove
            ],
        }

    # endregion

    # region Error reporting

    def _maybe_raise_for_problems(
        self, problems: str, in_state: SolverInputState, out_state: SolverOutputState
    ):
        """
        Parse `problems` for suitable MatchSpecs and then mutate out_state to add more
        context for an error report. Two exceptions may be raised:
        - PackagesNotFoundError: One or more packages are missing in the channel
        - RattlerUnsatisfiableError: A solver conflict was found

        When called from conda-build, the parsed specs are dispatched to
        `._maybe_raise_for_conda_build()`.

        TODO: This is temporary work around until we can receive more structured output from
              rattler solver that includes MatchSpec definitions.
              See: https://github.com/conda/rattler/issues/1961
        """
        unsatisfiable = {}
        not_found = {}
        for line in problems.splitlines():
            for char in "─│└├":
                line = line.replace(char, "")
            line = _PROBLEM_LABEL_RE.sub("", line.strip())
            if line.startswith("Cannot solve the request because of:"):
                line = line.split(":", 1)[1]
            words = line.split()
            if "is locked, but another version is required as reported above" in line:
                unsatisfiable[words[0]] = matchspec_from_solver_diagnostic(
                    f"{words[0]} {words[1]}"
                )
            elif "cannot be installed because there are no viable options" in line:
                spec = matchspec_from_solver_diagnostic(f"{words[0]} {words[1].rstrip(',')}")
                unsatisfiable[spec.name] = spec
            elif "the constraint" in line and "cannot be fulfilled" in line:
                unsatisfiable[words[2]] = matchspec_from_solver_diagnostic(" ".join(words[2:-3]))
            elif (
                "can be installed with any of the following options" in line
                and "which" not in line
            ):
                position = line.index(" can be installed with")
                unsatisfiable[words[0]] = matchspec_from_solver_diagnostic(line[:position])
            elif (
                "No candidates were found for" in line
                or "for which no candidates were found" in line
            ):
                if "No candidates were found for" in line:
                    position = line.index("No candidates were found for ")
                    position += len("No candidates were found for ")
                    spec = line[position:].rstrip(".")
                else:
                    # Nested reason, e.g. "foo >=2, for which no candidates were found."
                    spec = line.split(", for which no candidates were found", 1)[0].strip()
                spec = matchspec_from_solver_diagnostic(spec)
                installed = in_state.installed
                if name := spec.get_exact_value("name"):
                    record = installed.get(name)
                    matches_installed = record is not None and spec.match(record)
                else:
                    matches_installed = any(spec.match(record) for record in installed.values())
                # A matching installed package can outlive its channel's candidates.
                if matches_installed:
                    unsatisfiable[spec.name] = spec
                else:
                    not_found[spec.name] = spec

        # Raise the exception for conda-build if needed
        self._maybe_raise_for_conda_build(
            {**unsatisfiable, **not_found},
            message=problems,
        )

        if not unsatisfiable and not_found:
            log.debug(
                "Inferred PackagesNotFoundError %s from conflicts:\n%s",
                tuple(not_found.keys()),
                problems,
            )
            # This is not a conflict, but a missing package in the channel
            exc = PackagesNotFoundError(tuple(not_found.values()), tuple(self.channels))
            exc.allow_retry = False
            raise exc

        previous = out_state.conflicts or {}
        previous_set = set(previous.values())
        current_set = set(unsatisfiable.values())

        diff = current_set.difference(previous_set)
        if len(diff) > 1 and "python" in unsatisfiable:
            # Only report python as conflict if it's the only conflict reported
            # This helps us prioritize neutering for other dependencies first
            unsatisfiable.pop("python")

        if (previous and (previous_set == current_set)) or len(diff) >= 10:
            # We have same or more (up to 10) unsatisfiable now! Abort to avoid recursion
            exc = RattlerUnsatisfiableError(problems)
            # do not allow conda.cli.install to try more things
            exc.allow_retry = False
            raise exc

        log.debug(
            "Attempt failed with %s conflicts: %s. Problems:\n%s",
            len(unsatisfiable),
            unsatisfiable,
            problems,
        )
        out_state.conflicts.update(unsatisfiable)

    def _maybe_raise_for_conda_build(
        self,
        conflicting_specs: Mapping[str, MatchSpec],
        message: str = None,
    ) -> None:
        # TODO: Remove this hack for conda-build compatibility >_<
        # conda-build expects a slightly different exception format
        # good news is that we don't need to retry much, because all
        # conda-build envs are fresh - if we found a conflict, we report
        # right away to let conda build handle it
        if not self._called_from_conda_build():
            return
        if not conflicting_specs:
            return
        from ._conda_build_exceptions import ExplainedDependencyNeedsBuildingError

        # the patched index should contain the arch we are building this env for
        # if the index is empty, we default to whatever platform we are running on
        subdir = next((subdir for subdir in self.subdirs if subdir != "noarch"), context.subdir)
        exc = ExplainedDependencyNeedsBuildingError(
            packages=list(conflicting_specs.keys()),
            matchspecs=list(conflicting_specs.values()),
            subdir=subdir,
            explanation=message,
        )
        raise exc

    def _export_solved_records(self, records, out_state, index):
        installed_records = out_state.solver_input_state.installed
        out_state.records.clear()
        for rattler_record in records:
            name = rattler_record.name.normalized
            installed = installed_records.get(name)
            if installed is not None and installed.subdir == "pypi":
                original = conda_record_to_rattler_record(installed)
                if (rattler_record.url, rattler_record.file_name) == (
                    original.url,
                    original.file_name,
                ):
                    out_state.records[name] = installed
                    continue
            # Repository candidates are patched by py-rattler before solving. Do not
            # patch here because locked records must preserve their installed metadata.
            conda_record = rattler_record_to_conda_record(rattler_record, index=index)
            out_state.records[conda_record.name] = conda_record

    # endregion
    # region Converters & Checkers

    def _rattler_virtual_packages(
        self, in_state: SolverInputState
    ) -> list[rattler.GenericVirtualPackage]:
        return [
            rattler.GenericVirtualPackage(
                rattler.PackageName(pkg.name),
                rattler.Version(pkg.version),
                rattler_build_string(pkg.build),
            )
            for pkg in in_state.virtual.values()
        ]

    def _called_from_conda_build(self) -> bool:
        """
        conda build calls the solver via `conda.plan.install_actions`, which
        overrides Solver._index (populated in the classic solver, but empty for us)
        with a custom index. We can use this to detect whether conda build is in use
        and apply some compatibility fixes.
        """
        return (
            # conda_build.environ.get_install_actions will always pass a custom 'index'
            # which conda.plan.install_actions uses to override our null Solver._index
            getattr(self, "_index", None)
            # Is conda build in use? In that case, it should have been imported
            and "conda_build" in sys.modules
            # Confirm conda_build.environ's 'get_install_actions' and conda.plan's
            # 'install_actions' are in the call stack. We don't check order or
            # contiguousness, but what are the chances at this point...?
            # frame[3] contains the name of the function in that frame of the stack
            and {"install_actions", "get_install_actions"} <= {frame[3] for frame in stack()}
        )

    def _collect_specs_for_conda_build(
        self,
        in_state: SolverInputState,
    ) -> dict[str, list[rattler.MatchSpec] | list[rattler.PackageRecord]]:
        """
        See docstring for ._collect_specs() for more details about rattler.solve() API.
        """
        specs = []
        for name, spec in in_state.requested.items():
            if name.startswith("__"):
                continue
            spec = fix_version_field_for_conda_build(spec)
            specs.append(spec.conda_build_form())

        return {
            "specs": [conda_match_spec_to_rattler_match_spec(spec) for spec in specs],
            "constraints": [],
            "locked_packages": [],
            "pinned_packages": [],
        }

    def _notify_conda_outdated(self, link_precs, *args, **kwargs):
        notify_conda_outdated(*args, **kwargs)

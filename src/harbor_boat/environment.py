"""Harbor environment that runs each trial in one boat sandbox.

A boat sandbox is a root Ubuntu VM with Docker and Compose. The adapter uses it
as a Docker host, the same way Harbor's Daytona and Modal environments use
their Docker-in-Docker sandbox::

    harbor (your machine)
      └── boat sandbox (one per trial)
            └── docker compose project "harbor"
                  ├── main      ← built from the task Dockerfile, or docker_image
                  └── sidecars  ← from the task docker-compose.yaml

Harbor's own compose files and its ``DinDComposeOps`` do the Docker work. This
module adds only the boat part: sandbox lifecycle, commands, files, the network
policy and the saved-snapshot cache.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import shlex
import tarfile
import tempfile
import time
import uuid
from collections.abc import Awaitable
from pathlib import Path
from typing import Any, ClassVar, Literal, override

from pydantic import Field

from harbor.constants import MAIN_SERVICE_NAME
from harbor.environments.base import (
    BaseEnvironment,
    ExecResult,
    transfer_tar_filter,
)
from harbor.environments.capabilities import (
    EnvironmentCapabilities,
    EnvironmentResourceCapabilities,
)
from harbor.environments.compose_service_ops import (
    ComposeServiceOpsMixin,
    ComposeServiceTransport,
)
from harbor.environments.definition import (
    COMPOSE_FILE_NAME,
    require_agent_environment_definition,
    should_use_prebuilt_docker_image,
)
from harbor.environments.dind_compose import DinDComposeOps
from harbor.environments.docker import (
    COMPOSE_BUILD_PATH,
    COMPOSE_PREBUILT_PATH,
    ENV_COMPOSE_NAME,
    RESOURCES_COMPOSE_NAME,
    self_bind_mount,
    write_env_compose_file,
    write_mounts_compose_file,
    write_resources_compose_file,
)
from harbor.environments.docker.compose_env import (
    ComposeInfraEnvVars,
    legacy_log_mount_env_vars,
    merge_compose_env,
)
from harbor.environments.options import EnvironmentOptions
from harbor.models.task.config import NetworkMode, NetworkPolicy
from harbor.models.trial.config import ResourceMode

from harbor_boat.client import (
    DEFAULT_BASE_URL,
    BoatApiError,
    BoatClient,
    CommandTimeout,
)

API_KEY_ENV = "BOAT_API_KEY"
# The boat file API reads and writes only under /tmp and /home/user, so every
# file the adapter moves goes through /tmp. Snapshots do not save /tmp.
_ROOT = "/tmp/harbor"
_COMPOSE_DIR = f"{_ROOT}/compose"
_ENVIRONMENT_DIR = f"{_ROOT}/environment"
_DOCKER_CONFIG_DIR = f"{_ROOT}/docker"
_MOUNTS_COMPOSE_NAME = "docker-compose-mounts.json"
_PROJECT = "harbor"
_SESSION_LABEL = "harbor-session"
# Change it when a new adapter version must not reuse the old saved snapshots.
_CACHE_VERSION = "1"


class BoatOptions(EnvironmentOptions):
    """Options for ``--ek key=value``."""

    base_url: str = Field(default=DEFAULT_BASE_URL, description="boat API base URL.")
    ttl_seconds: int = Field(
        default=14400,
        ge=60,
        le=2592000,
        description="boat stops the sandbox this long after its start, "
        "also when Harbor dies. Set it above your longest trial.",
    )
    sandbox_type: Literal["small", "default", "large", "xlarge"] | None = Field(
        default=None, description="boat machine size."
    )
    snapshot_cache: bool = Field(
        default=False,
        description="Save the built images in a boat saved snapshot. The next "
        "trials of the same environment start from it and do not build.",
    )
    docker_config: str | None = Field(
        default=None,
        description="Path of a Docker config.json with the 'auths' of your "
        "private registries. The sandbox uses it to build and pull.",
    )


class _Compose(DinDComposeOps):
    """Harbor's Docker-in-Docker operations, with a boat sandbox as the host."""

    _SELF_BIND_LOG_DIRS: ClassVar[bool] = True

    def __init__(self, env: BoatEnvironment) -> None:
        self._env = env
        self.use_prebuilt = False

    @property
    def _volumes(self) -> list[Any]:
        # A bind source on Harbor's machine does not exist in the sandbox:
        # bind the same path on both sides.
        return [
            self_bind_mount(m) if m.get("type") == "bind" else m
            for m in self._env._mounts
        ]

    @property
    def bind_sources(self) -> list[str]:
        return [v["source"] for v in self._volumes if v.get("type") == "bind"]

    def compose_env(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        """Variables for one docker compose call. Harbor's own names win."""
        env = self._env
        infra = ComposeInfraEnvVars(
            main_image_name=f"{_PROJECT}-{MAIN_SERVICE_NAME}",
            context_dir=_ENVIRONMENT_DIR,
            prebuilt_image_name=(
                env.task_env_config.docker_image if self.use_prebuilt else None
            ),
            cpus=env._effective_cpus,
            memory=f"{mb}M" if (mb := env._effective_memory_mb) else None,
        ).to_env_dict()
        infra.update(legacy_log_mount_env_vars(self._volumes, host_value="target"))
        infra["DOCKER_CONFIG"] = _DOCKER_CONFIG_DIR
        return merge_compose_env(
            user_env={**env._startup_env(), **(extra or {})},
            infra_env=infra,
            logger=env.logger,
        )

    def compose_cmd(self, subcommand: list[str]) -> str:
        env = self._env
        files = [
            f"{_COMPOSE_DIR}/{RESOURCES_COMPOSE_NAME}",
            f"{_COMPOSE_DIR}/"
            + (COMPOSE_PREBUILT_PATH if self.use_prebuilt else COMPOSE_BUILD_PATH).name,
            f"{_COMPOSE_DIR}/{_MOUNTS_COMPOSE_NAME}",
        ]
        if (env.environment_dir / COMPOSE_FILE_NAME).exists():
            files.append(f"{_ENVIRONMENT_DIR}/{COMPOSE_FILE_NAME}")
        files += [
            f"{_COMPOSE_DIR}/extra-{i}.yaml"
            for i in range(len(env.extra_docker_compose_paths))
        ]
        files.append(f"{_COMPOSE_DIR}/{ENV_COMPOSE_NAME}")
        flags = [part for file in files for part in ("-f", file)]
        return shlex.join(
            ["docker", "compose", "-p", _PROJECT]
            + ["--project-directory", _ENVIRONMENT_DIR, *flags, *subcommand]
        )

    def write_stage(self, stage: Path) -> None:
        """Write everything the sandbox needs to build and start the task."""
        env = self._env
        compose = stage / "compose"
        compose.mkdir(parents=True)
        for path in (COMPOSE_BUILD_PATH, COMPOSE_PREBUILT_PATH):
            (compose / path.name).write_bytes(path.read_bytes())
        for index, path in enumerate(env.extra_docker_compose_paths):
            (compose / f"extra-{index}.yaml").write_bytes(path.read_bytes())
        limit = {"auto_mode": ResourceMode.LIMIT}
        write_resources_compose_file(
            compose / RESOURCES_COMPOSE_NAME,
            cpu_request=env._resource_request_value("cpu", **limit),
            cpu_limit=env._resource_limit_value("cpu", **limit),
            memory_request_mb=env._resource_request_value("memory", **limit),
            memory_limit_mb=env._resource_limit_value("memory", **limit),
        )
        write_env_compose_file(compose / ENV_COMPOSE_NAME, env._startup_env())
        write_mounts_compose_file(compose / _MOUNTS_COMPOSE_NAME, self._volumes)
        docker = stage / "docker"
        docker.mkdir()
        if env.options.docker_config:
            config = Path(env.options.docker_config).expanduser().read_bytes()
            (docker / "config.json").write_bytes(config)

    # ── DinDComposeOps primitives ────────────────────────────────────────

    @override
    async def _host_exec(
        self, command: str, timeout_sec: int | None = None
    ) -> ExecResult:
        return await self._env._vm_exec(command, timeout_sec=timeout_sec)

    @override
    async def _compose_exec(
        self,
        subcommand: list[str],
        timeout_sec: int | None = None,
        env: dict[str, str] | None = None,
    ) -> ExecResult:
        return await self._env._vm_exec(
            self.compose_cmd(subcommand),
            env=self.compose_env(env),
            timeout_sec=timeout_sec,
        )

    async def upload_tar(self, members: dict[str, Path], host_dir: str) -> None:
        """Copy local paths into ``host_dir`` on the sandbox, in one upload."""
        env = self._env
        remote = f"/tmp/harbor_{uuid.uuid4().hex}.tgz"
        with tempfile.TemporaryDirectory() as temp:
            archive = Path(temp) / "dir.tgz"
            await asyncio.to_thread(_pack, members, archive)
            await env._client.upload(env._id, archive, remote)
        target = shlex.quote(host_dir)
        await env._vm_check(
            f"mkdir -p {target} && tar xzf {remote} --no-same-owner -C {target}; "
            f"code=$?; rm -f {remote}; exit $code",
            timeout_sec=300,
        )

    @override
    async def exec(
        self,
        command: str,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        timeout_sec: int | None = None,
        user: str | int | None = None,
        *,
        service: str | None = None,
    ) -> ExecResult:
        """Same as the parent, with two changes. The values of ``env`` stay off
        the command line: boat keeps command lines in its history, not their
        variables. The shell is not a login shell, as on local Docker, so the
        PATH that the image sets stays."""
        service = service or MAIN_SERVICE_NAME
        parts = ["exec", "-T"]
        if cwd:
            parts += ["-w", cwd]
        for name in env or {}:
            parts += ["-e", name]
        if user is not None:
            parts += ["-u", str(user)]
        shell = ["bash", "-c"] if service == MAIN_SERVICE_NAME else ["sh", "-c"]
        parts += [service, *shell, command]
        return await self._compose_exec(parts, timeout_sec=timeout_sec, env=env)

    @override
    async def _stage_file_to_host(self, source_path: Path | str, host_path: str):
        await self._env._client.upload(self._env._id, Path(source_path), host_path)

    @override
    async def _stage_dir_to_host(self, source_dir: Path | str, host_dir: str):
        await self.upload_tar({".": Path(source_dir)}, host_dir)

    @override
    async def _fetch_file_from_host(self, host_path: str, target_path: Path | str):
        env = self._env
        remote = f"/tmp/harbor_{uuid.uuid4().hex}"
        await env._vm_check(
            f"cp {shlex.quote(host_path)} {remote} && chmod a+r {remote}",
            timeout_sec=120,
        )
        try:
            await env._client.download(env._id, remote, Path(target_path))
        finally:
            await self._remove_host_path(remote, directory=False)

    @override
    async def _fetch_dir_from_host(self, host_dir: str, target_dir: Path | str):
        env = self._env
        remote = f"/tmp/harbor_{uuid.uuid4().hex}.tgz"
        await env._vm_check(
            f"tar czf {remote} -C {shlex.quote(host_dir)} . && chmod a+r {remote}",
            timeout_sec=600,
        )
        try:
            with tempfile.TemporaryDirectory() as temp:
                archive = Path(temp) / "dir.tgz"
                await env._client.download(env._id, remote, archive)
                await asyncio.to_thread(_unpack, archive, Path(target_dir))
        finally:
            await self._remove_host_path(remote, directory=False)


class BoatEnvironment(ComposeServiceOpsMixin, BaseEnvironment):
    """Run a Harbor trial in a boat sandbox: ``-e harbor_boat:BoatEnvironment``."""

    options_model = BoatOptions
    options: BoatOptions

    # One lock per saved snapshot name: with -n 4, one trial builds and saves,
    # the others wait and start from the save.
    _cache_locks: ClassVar[dict[str, asyncio.Lock]] = {}

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self._id: str = ""
        self._created = False
        # A new sandbox has an open network.
        self._network: tuple[str, list[str]] = ("open", [])
        self._client_instance: BoatClient | None = None
        self._compose = _Compose(self)
        super().__init__(*args, **kwargs)

    @classmethod
    @override
    def preflight(cls, kwargs: dict[str, Any] | None = None) -> None:
        super().preflight(kwargs)
        if not os.environ.get(API_KEY_ENV):
            raise SystemExit(
                f"boat needs {API_KEY_ENV}. Create a key with "
                "`boat api-key create harbor --preset ci` and export it."
            )

    @staticmethod
    @override
    def type() -> str:
        return "boat"

    @classmethod
    @override
    def resource_capabilities(cls) -> EnvironmentResourceCapabilities:
        return EnvironmentResourceCapabilities(
            cpu_limit=True, memory_limit=True, fractional_cpus=True
        )

    @property
    @override
    def capabilities(self) -> EnvironmentCapabilities:
        return EnvironmentCapabilities(
            disable_internet=True,
            network_allowlist=True,
            network_allowlist_hostnames=True,
            network_allowlist_wildcard_hostnames=True,
            network_allowlist_ipv4_addresses=True,
            network_allowlist_ipv4_cidrs=True,
            dynamic_network_policy=True,
            docker_compose=True,
        )

    @property
    @override
    def _uses_compose(self) -> bool:
        return (self.environment_dir / COMPOSE_FILE_NAME).exists() or bool(
            self.extra_docker_compose_paths
        )

    @override
    def _validate_definition(self) -> None:
        require_agent_environment_definition(
            self.environment_dir,
            docker_image=self.task_env_config.docker_image,
            extra_docker_compose_paths=self.extra_docker_compose_paths,
        )

    @property
    def _client(self) -> BoatClient:
        if self._client_instance is None:
            key = os.environ.get(API_KEY_ENV)
            if not key:
                raise RuntimeError(f"{API_KEY_ENV} is not set")
            self._client_instance = BoatClient(key, self.options.base_url)
        return self._client_instance

    # ── Sandbox commands ─────────────────────────────────────────────────

    async def _vm_exec(
        self,
        command: str,
        *,
        env: dict[str, str] | None = None,
        timeout_sec: int | None = None,
    ) -> ExecResult:
        """Run a command as root on the sandbox (not in a container)."""
        try:
            code, stdout, stderr = await self._client.run(
                self._id, command, env=env, timeout_sec=timeout_sec
            )
        except CommandTimeout as error:
            # The same error as Harbor's local Docker environment.
            raise RuntimeError(str(error)) from None
        return ExecResult(stdout=stdout, stderr=stderr, return_code=code)

    async def _vm_check(self, command: str, **kwargs: Any) -> ExecResult:
        result = await self._vm_exec(command, **kwargs)
        if result.return_code != 0:
            raise RuntimeError(
                f"Sandbox command failed with code {result.return_code}: {command}\n"
                f"{result.stdout}\n{result.stderr}"
            )
        return result

    async def _compose_check(self, subcommand: list[str], timeout_sec: int) -> None:
        result = await self._compose._compose_exec(subcommand, timeout_sec=timeout_sec)
        if result.return_code != 0:
            raise RuntimeError(
                f"docker compose {subcommand[0]} failed: "
                f"{result.stdout} {result.stderr}"
            )

    # ── Lifecycle ────────────────────────────────────────────────────────

    def _snapshot_name(self) -> str:
        """Name of the saved snapshot that holds the images of this environment."""
        digest = hashlib.sha256()
        for part in (
            _CACHE_VERSION,
            self.environment_id,
            self.task_env_config.docker_image or "",
            *(path.read_text() for path in self.extra_docker_compose_paths),
        ):
            digest.update(part.encode() + b"\0")
        return f"harbor-{digest.hexdigest()[:20]}"

    async def _create_sandbox(self, snapshot: str | None) -> None:
        body: dict[str, Any] = {
            "name": f"harbor-{self.session_id}"[:120],
            "ttlSeconds": self.options.ttl_seconds,
            # The trial gets none of the secrets of the boat account.
            "noEnv": True,
            "labels": {_SESSION_LABEL: self.session_id[:256]},
        }
        if self.options.sandbox_type:
            body["type"] = self.options.sandbox_type
        if snapshot:
            body["from"] = snapshot
        self._created = True
        self._id = (await self._client.create_sandbox(body))["id"]
        self.logger.info(f"boat sandbox {self._id} for {self.session_id}")
        await self._client.wait_ready(self._id)

    async def _stage(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            stage = Path(temp)
            self._compose.write_stage(stage)
            await self._compose.upload_tar(
                {".": stage, "environment": self.environment_dir}, _ROOT
            )
        binds = " ".join(shlex.quote(s) for s in self._compose.bind_sources)
        if binds:
            await self._vm_check(f"mkdir -p {binds} && chmod 777 {binds}")

    async def _build(self) -> None:
        timeout = round(self.task_env_config.build_timeout_sec)
        await self._compose_check(["build"], timeout)
        await self._compose_check(["pull", "--ignore-buildable", "--quiet"], timeout)

    async def _images_restored(self) -> bool:
        """Wait for the images of a saved snapshot. boat loads them in the
        background, a few seconds after the sandbox is ready."""
        images = self._compose.compose_cmd(["config", "--images"])
        result = await self._vm_exec(
            f"images=$({images}) || exit 2; "
            "for i in $(seq 60); do missing=0; "
            'for image in $images; do docker image inspect "$image" '
            ">/dev/null 2>&1 || missing=1; done; "
            '[ "$missing" = 0 ] && exit 0; sleep 2; done; exit 1',
            env=self._compose.compose_env(),
            timeout_sec=180,
        )
        return result.return_code == 0

    async def _up(self) -> None:
        await self._compose_check(["up", "-d", "--no-build"], 300)
        main = self._compose.compose_cmd(["exec", "-T", MAIN_SERVICE_NAME, "true"])
        await self._vm_check(
            f"for i in $(seq 60); do {main} && exit 0; sleep 2; done; exit 1",
            env=self._compose.compose_env(),
            timeout_sec=180,
        )

    @override
    async def start(self, force_build: bool) -> None:
        self._compose.use_prebuilt = should_use_prebuilt_docker_image(
            self.environment_dir,
            docker_image=self.task_env_config.docker_image,
            force_build=force_build,
        )
        step = self._step
        if not self.options.snapshot_cache:
            await self._boot(None)
            await step("build", self._build())
        else:
            snapshot = self._snapshot_name()
            lock = self._cache_locks.setdefault(snapshot, asyncio.Lock())
            async with lock:
                saved = (
                    not force_build
                    and await self._client.saved_snapshot_status(snapshot) == "ready"
                )
                if not saved:
                    await self._boot(None)
                    await step("build", self._build())
                    await step("save snapshot", self._save(snapshot))
            if saved:
                await self._boot(snapshot)
                if not await step("restore images", self._images_restored()):
                    self.logger.warning(f"{snapshot} has no images. Building.")
                    await step("build", self._build())

        await step("up", self._up())
        await step("network", self._apply_network_policy(self._network_policy))
        await self._upload_environment_dir_after_start()

    async def _step[T](self, name: str, work: Awaitable[T]) -> T:
        """Await ``work`` and log how long it took."""
        started = time.monotonic()
        try:
            return await work
        finally:
            self.logger.debug(f"boat {name}: {time.monotonic() - started:.1f} s")

    async def _boot(self, snapshot: str | None) -> None:
        await self._step("create sandbox", self._create_sandbox(snapshot))
        await self._step("stage files", self._stage())

    async def _save(self, snapshot: str) -> None:
        """Save the built sandbox. A failed save costs time, never the trial."""
        try:
            await self._client.save_snapshot(self._id, snapshot)
        except Exception as error:  # noqa: BLE001
            self.logger.warning(f"Could not save snapshot {snapshot}: {error}")

    @override
    async def stop(self, delete: bool) -> None:
        if not self._created:
            return
        client = self._client
        try:
            # A create that was cancelled before its answer left no id: find
            # the sandbox by its label.
            ids = (
                [self._id]
                if self._id
                else await client.list_sandbox_ids(
                    f"{_SESSION_LABEL}={self.session_id[:256]}"
                )
            )
            for sandbox_id in ids:
                if delete:
                    await client.delete_sandbox(sandbox_id)
                else:
                    await client.stop_sandbox(sandbox_id)
        finally:
            self._id = ""
            self._created = False
            self._client_instance = None
            await client.aclose()

    # ── Network policy ───────────────────────────────────────────────────

    @override
    async def _apply_network_policy(self, network_policy: NetworkPolicy) -> None:
        """Set the policy on the sandbox. The boat host enforces it for every
        container, outside the reach of code in the sandbox."""
        mode, allow = "open", []
        if network_policy.network_mode == NetworkMode.NO_NETWORK:
            mode = "deny"
        elif network_policy.network_mode == NetworkMode.ALLOWLIST:
            # Harbor: an empty allow-list denies everything. boat: use deny.
            allow = list(network_policy.allowed_hosts)
            mode = "allow" if allow else "deny"
        if (mode, allow) == self._network:
            return
        try:
            await self._client.set_network(self._id, mode, allow)
            self._network = (mode, allow)
        except BoatApiError as error:
            if error.code == "api_key_action_forbidden":
                raise RuntimeError(
                    "The boat API key cannot change a network policy. Create a "
                    "key that holds the network.write action. See the README."
                ) from error
            raise

    # ── Commands and files in the main container ─────────────────────────

    @override
    async def exec(
        self,
        command: str,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        timeout_sec: int | None = None,
        user: str | int | None = None,
    ) -> ExecResult:
        return await self._compose.exec(
            command,
            cwd=cwd or self.task_env_config.workdir,
            env=self._merge_env(env),
            timeout_sec=timeout_sec,
            user=self._resolve_user(user),
        )

    @override
    async def upload_file(self, source_path: Path | str, target_path: str) -> None:
        await self._compose.upload_file(source_path, target_path)

    @override
    async def upload_dir(self, source_dir: Path | str, target_dir: str) -> None:
        await self._compose.upload_dir(source_dir, target_dir)

    @override
    async def download_file(self, source_path: str, target_path: Path | str) -> None:
        await self._compose.download_file(source_path, target_path)

    @override
    async def download_dir(self, source_dir: str, target_dir: Path | str) -> None:
        await self._compose.download_dir(source_dir, target_dir)

    @override
    def _compose_service_transport(
        self, service: str | None
    ) -> ComposeServiceTransport:
        return self._compose


def _pack(members: dict[str, Path], archive: Path) -> None:
    with tarfile.open(archive, "w:gz") as tar:
        for name, source in members.items():
            tar.add(source, arcname=name)


def _unpack(archive: Path, target: Path) -> None:
    target.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive, "r:gz") as tar:
        tar.extractall(path=target, filter=transfer_tar_filter)

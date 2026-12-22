import logging
import os
import re
import shlex

import paramiko

from app.config import settings
from app.models.lab import ClabConfig, LabCredentials
from app.models.session import LabSessionStatus
from app.services.clab_identity import (
    ClabIdentity,
    expand_topology_name,
    lab_name_prefix,
    parse_topology_name,
    pick_topology_file,
)
from app.services.clab_inspect import flatten_inspect_containers, nodes_from_inspect, parse_inspect_json

logger = logging.getLogger(__name__)

_USER_ID_RE = re.compile(r"[^a-zA-Z0-9_-]+")


def sanitize_user_id(user_id: str) -> str:
    cleaned = _USER_ID_RE.sub("", user_id).strip("-_")
    return cleaned[:32] or "user"


def resolve_clab_name(base_name: str, user_id: str | None) -> str:
    if not user_id:
        return base_name
    return f"{base_name}-{sanitize_user_id(user_id)}"


class ClabManager:
    """Deploys and destroys containerlab topologies on a remote host via SSH."""

    def _connect(self) -> paramiko.SSHClient:
        if not settings.clab_remote_password:
            raise RuntimeError("CLAB_REMOTE_PASSWORD is not configured")

        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        client.connect(
            hostname=settings.clab_remote_host,
            port=settings.clab_remote_port,
            username=settings.clab_remote_username,
            password=settings.clab_remote_password,
            timeout=30,
            banner_timeout=30,
            auth_timeout=30,
        )
        return client

    def _run(
        self,
        client: paramiko.SSHClient,
        command: str,
        timeout: int = 120,
    ) -> tuple[int, str, str]:
        stdin, stdout, stderr = client.exec_command(command, timeout=timeout)
        exit_code = stdout.channel.recv_exit_status()
        out = stdout.read().decode()
        err = stderr.read().decode()
        return exit_code, out, err

    def read_text_file(self, remote_path: str, max_bytes: int = 512_000) -> str | None:
        """Read a UTF-8 file from the lab host. Returns None if it does not exist."""
        if (
            not remote_path
            or not remote_path.startswith("/")
            or ".." in remote_path.split("/")
        ):
            raise ValueError("invalid remote path")

        if os.path.isfile(remote_path):
            with open(remote_path, encoding="utf-8") as handle:
                data = handle.read(max_bytes + 1)
            if len(data.encode("utf-8")) > max_bytes:
                raise ValueError("file too large")
            return data

        if settings.mock_containers:
            return None

        client = self._connect()
        try:
            sftp = client.open_sftp()
            try:
                try:
                    info = sftp.stat(remote_path)
                except OSError:
                    return None
                if info.st_size is not None and info.st_size > max_bytes:
                    raise ValueError("file too large")
                with sftp.open(remote_path, "rb") as handle:
                    raw = handle.read(max_bytes + 1)
            finally:
                sftp.close()
        finally:
            client.close()

        if not isinstance(raw, (bytes, bytearray)):
            return str(raw)
        if len(raw) > max_bytes:
            raise ValueError("file too large")
        return raw.decode("utf-8")

    def _env_prefix(self, user_id: str, ttl_seconds: int) -> str:
        return f"USER_ID={shlex.quote(user_id)} TTL={int(ttl_seconds)}"

    def _safe_workdir(self, workdir: str) -> str:
        path = (workdir or "").rstrip("/")
        if not path.startswith("/") or ".." in path.split("/"):
            raise ValueError("invalid lab path")
        return path

    def _listdir(self, client: paramiko.SSHClient | None, workdir: str) -> list[str]:
        if os.path.isdir(workdir):
            return os.listdir(workdir)
        if client is None:
            return []
        sftp = client.open_sftp()
        try:
            return list(sftp.listdir(workdir))
        except OSError:
            return []
        finally:
            sftp.close()

    def _read_remote_text(
        self,
        client: paramiko.SSHClient | None,
        remote_path: str,
        max_bytes: int = 512_000,
    ) -> str | None:
        if os.path.isfile(remote_path):
            with open(remote_path, encoding="utf-8") as handle:
                return handle.read(max_bytes)
        if client is None:
            return None
        sftp = client.open_sftp()
        try:
            try:
                info = sftp.stat(remote_path)
            except OSError:
                return None
            if info.st_size is not None and info.st_size > max_bytes:
                raise ValueError("file too large")
            with sftp.open(remote_path, "rb") as handle:
                raw = handle.read(max_bytes + 1)
        finally:
            sftp.close()
        if not isinstance(raw, (bytes, bytearray)):
            return str(raw)
        return raw.decode("utf-8")

    def resolve_identity(
        self,
        clab: ClabConfig,
        *,
        user_id: str,
        workdir: str,
        client: paramiko.SSHClient | None = None,
    ) -> ClabIdentity:
        """Return the topology file and runtime name containerlab actually uses."""
        directory = self._safe_workdir(workdir or clab.path)
        owns_client = False
        if client is None and not os.path.isdir(directory) and not settings.mock_containers:
            client = self._connect()
            owns_client = True
        try:
            topology_file = pick_topology_file(
                self._listdir(client, directory),
                preferred=clab.topology_file,
            ) or (clab.topology_file or "").strip()
            runtime_name = ""
            prefix = (clab.lab_name or "").strip()
            if topology_file:
                text = self._read_remote_text(
                    client, f"{directory}/{topology_file}"
                )
                template = parse_topology_name(text or "")
                if template:
                    runtime_name = expand_topology_name(template, user_id)
                    prefix = lab_name_prefix(runtime_name, user_id)
            if not runtime_name:
                runtime_name = resolve_clab_name(prefix or "lab", user_id)
            return ClabIdentity(
                topology_file=topology_file,
                lab_name=prefix or runtime_name,
                clab_name=runtime_name,
            )
        finally:
            if owns_client and client is not None:
                client.close()

    def _inspect_lab_name(self, inspect: object | None, fallback: str) -> str:
        if isinstance(inspect, dict) and inspect:
            for container in flatten_inspect_containers(inspect):
                name = str(container.get("lab_name") or "").strip()
                if name:
                    return name
            first_key = next(iter(inspect), "")
            if isinstance(first_key, str) and first_key.strip():
                return first_key.strip()
        return fallback

    def _container_hostname(self, clab_name: str, node: str) -> str:
        return f"clab-{clab_name}-{node}"

    def inspect(
        self,
        clab: ClabConfig,
        *,
        user_id: str,
        ttl_seconds: int,
        clab_name: str,
        workdir: str,
    ) -> object | None:
        if settings.mock_containers:
            return self._mock_inspect(clab_name)

        client = self._connect()
        try:
            return self._inspect(client, clab, user_id, ttl_seconds, clab_name, workdir)
        finally:
            client.close()

    def _inspect(
        self,
        client: paramiko.SSHClient,
        clab: ClabConfig,
        user_id: str,
        ttl_seconds: int,
        clab_name: str,
        workdir: str,
    ) -> object | None:
        identity = self.resolve_identity(
            clab, user_id=user_id, workdir=workdir, client=client
        )
        env = self._env_prefix(user_id, ttl_seconds)
        quoted_dir = shlex.quote(workdir)
        quoted_topo = shlex.quote(identity.topology_file)
        names = []
        for name in (identity.clab_name, clab_name):
            if name and name not in names:
                names.append(name)
        commands = [
            f"cd {quoted_dir} && {env} containerlab inspect --name {shlex.quote(name)} -f json 2>/dev/null"
            for name in names
        ]
        if identity.topology_file:
            commands.append(
                f"cd {quoted_dir} && {env} containerlab inspect -t {quoted_topo} -f json 2>/dev/null"
            )
        for command in commands:
            exit_code, out, err = self._run(client, command, timeout=60)
            parsed = parse_inspect_json(out)
            if parsed:
                return parsed
            if exit_code != 0:
                logger.debug("containerlab inspect failed: %s", err or out[-500:])
        return None

    def is_lab_running(
        self,
        clab: ClabConfig,
        *,
        user_id: str,
        ttl_seconds: int,
        clab_name: str,
        workdir: str,
    ) -> bool:
        if settings.mock_containers:
            return False
        client = self._connect()
        try:
            inspect = self._inspect(
                client, clab, user_id, ttl_seconds, clab_name, workdir
            )
            nodes = nodes_from_inspect(inspect, clab_name)
            return any((node.state or "").lower() == "running" for node in nodes)
        finally:
            client.close()

    def provision(
        self,
        session: LabSessionStatus,
        clab: ClabConfig,
        *,
        user_id: str,
        ttl_seconds: int,
        clab_name: str,
        workdir: str,
    ) -> object | None:
        if settings.mock_containers:
            self._provision_mock(session, clab, clab_name)
            return self._mock_inspect(clab_name)

        client = self._connect()
        try:
            identity = self.resolve_identity(
                clab, user_id=user_id, workdir=workdir, client=client
            )
            if not identity.topology_file:
                raise RuntimeError(
                    f"No containerlab topology file found in {workdir}"
                )
            runtime_name = identity.clab_name or clab_name
            env = self._env_prefix(user_id, ttl_seconds)
            quoted_dir = shlex.quote(workdir)
            quoted_topo = shlex.quote(identity.topology_file)

            running = False
            inspect = self._inspect(
                client, clab, user_id, ttl_seconds, runtime_name, workdir
            )
            if nodes_from_inspect(inspect, runtime_name):
                running = True

            if not running:
                logger.info(
                    "Deploying containerlab %s in %s (USER_ID=%s TTL=%s)",
                    runtime_name,
                    workdir,
                    user_id,
                    ttl_seconds,
                )
                deploy_cmd = (
                    f"cd {quoted_dir} && {env} containerlab deploy "
                    f"-t {quoted_topo} 2>&1"
                )
                exit_code, out, err = self._run(client, deploy_cmd, timeout=300)
                if exit_code != 0:
                    raise RuntimeError(
                        f"containerlab deploy failed: {err or out[-2000:]}"
                    )
                logger.info("Containerlab deploy output: %s", out[-500:])
                inspect = self._inspect(
                    client, clab, user_id, ttl_seconds, runtime_name, workdir
                )

            runtime_name = self._inspect_lab_name(inspect, runtime_name)
            entry_host = self._container_hostname(runtime_name, clab.entry_node)
            session.status = "running"
            session.endpoint = settings.clab_remote_host
            session.port = settings.clab_remote_port
            session.protocol = "ssh"
            session.credentials = LabCredentials(
                username=settings.clab_remote_username,
                password=settings.clab_remote_password,
            )
            session.container_id = runtime_name
            session.message = (
                f"Containerlab '{runtime_name}' is running. "
                f"Node access via inspect IPs (entry: {entry_host})."
            )
            return inspect
        finally:
            client.close()

    def destroy(
        self,
        clab: ClabConfig,
        *,
        user_id: str,
        ttl_seconds: int,
        clab_name: str,
        workdir: str,
    ) -> bool:
        if settings.mock_containers:
            return True

        client = self._connect()
        try:
            identity = self.resolve_identity(
                clab, user_id=user_id, workdir=workdir, client=client
            )
            env = self._env_prefix(user_id, ttl_seconds)
            quoted_dir = shlex.quote(workdir)
            names: list[str] = []
            for name in (identity.clab_name, clab_name):
                if name and name not in names:
                    names.append(name)
            commands = [
                f"cd {quoted_dir} && {env} containerlab destroy --name {shlex.quote(name)} --cleanup 2>&1"
                for name in names
            ]
            if identity.topology_file:
                commands.append(
                    f"cd {quoted_dir} && {env} containerlab destroy "
                    f"-t {shlex.quote(identity.topology_file)} --cleanup 2>&1"
                )

            last_output = ""
            for destroy_cmd in commands:
                exit_code, out, err = self._run(client, destroy_cmd, timeout=180)
                last_output = err or out[-1000:]
                if exit_code != 0:
                    logger.warning(
                        "containerlab destroy returned %s: %s",
                        exit_code,
                        last_output,
                    )
                if not self._lab_has_containers(
                    client, clab, user_id, ttl_seconds, identity.clab_name, workdir
                ):
                    return True

            if self._destroy_by_labels(
                client,
                user_id=user_id,
                workdir=workdir,
                topology_file=identity.topology_file,
            ) and not self._lab_has_containers(
                client, clab, user_id, ttl_seconds, identity.clab_name, workdir
            ):
                return True

            logger.warning(
                "containerlab %s still present after destroy attempts: %s",
                identity.clab_name,
                last_output,
            )
            return False
        finally:
            client.close()

    def _lab_has_containers(
        self,
        client: paramiko.SSHClient,
        clab: ClabConfig,
        user_id: str,
        ttl_seconds: int,
        clab_name: str,
        workdir: str,
    ) -> bool:
        inspect = self._inspect(
            client, clab, user_id, ttl_seconds, clab_name, workdir
        )
        nodes = nodes_from_inspect(inspect, clab_name)
        return any(nodes)

    def _destroy_by_labels(
        self,
        client: paramiko.SSHClient,
        *,
        user_id: str,
        workdir: str,
        topology_file: str,
    ) -> bool:
        """Destroy leftover containers that still carry this user/lab labels."""
        directory = self._safe_workdir(workdir)
        filters = [f"label=ipv6beready.user_id={user_id}"]
        if topology_file:
            filters.append(f"label=clab-topo-file={directory}/{topology_file}")
        filter_args = " ".join(f"--filter {shlex.quote(item)}" for item in filters)
        label_format = shlex.quote('{{.Label "containerlab"}}')
        list_cmd = f"docker ps -a {filter_args} --format {label_format}"
        exit_code, out, err = self._run(client, list_cmd, timeout=30)
        if exit_code != 0:
            logger.warning("docker label lookup failed: %s", err or out)
            return False
        names = sorted({line.strip() for line in out.splitlines() if line.strip()})
        if not names:
            return True
        destroyed_any = False
        for name in names:
            destroy_cmd = (
                f"containerlab destroy --name {shlex.quote(name)} --cleanup 2>&1"
            )
            code, destroy_out, destroy_err = self._run(
                client, destroy_cmd, timeout=180
            )
            if code == 0:
                destroyed_any = True
            else:
                logger.warning(
                    "label destroy for %s returned %s: %s",
                    name,
                    code,
                    destroy_err or destroy_out[-500:],
                )
        return destroyed_any

    def _mock_inspect(self, clab_name: str) -> dict:
        nodes = ["r1", "r2", "r3", "pc1", "pc2", "pc3"]
        containers = []
        for index, node in enumerate(nodes, start=2):
            containers.append(
                {
                    "lab_name": clab_name,
                    "name": f"clab-{clab_name}-{node}",
                    "container_id": f"mock-{node}",
                    "kind": "linux",
                    "state": "running",
                    "ipv4_address": f"172.20.20.{index}/24",
                    "ipv6_address": f"3fff:172:20:20::{index}/64",
                }
            )
        return {clab_name: containers}

    def _provision_mock(
        self, session: LabSessionStatus, clab: ClabConfig, clab_name: str
    ) -> None:
        entry_host = self._container_hostname(clab_name, clab.entry_node)
        session.status = "running"
        session.endpoint = settings.clab_remote_host
        session.port = settings.clab_remote_port
        session.protocol = "ssh"
        session.credentials = LabCredentials(
            username=settings.clab_remote_username,
            password=settings.clab_remote_password or "mock-password",
        )
        session.container_id = f"mock-{clab_name}"
        session.message = (
            f"Mock containerlab '{clab_name}' (MOCK_CONTAINERS=true). "
            f"Node access: ssh {entry_host} "
            f"(password: {clab.node_credentials.password})"
        )


clab_manager = ClabManager()

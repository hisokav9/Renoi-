"""Faux routeur RouterOS en mémoire (développement et tests ; adaptateur par défaut).

Il reproduit les règles RouterOS dont dépend MikroZone : noms uniques par routeur, profil
obligatoire et existant, comptes désactivés ou épuisés refusés à la connexion, nombre
d'appareils simultanés (``shared-users``), répertoire du portail qui doit exister avant d'être
servi, fichier téléchargé vérifié par empreinte. Il permet aussi de simuler une panne réseau.
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime

from pydantic import SecretStr

from mikrozone.mikrotik.types import (
    MAX_USERS_PER_CALL,
    MikhmonArtifacts,
    RosActiveSession,
    RosFile,
    RosHotspotProfile,
    RosUser,
    RosUserProfile,
    RosUserProfileSpec,
    RosUserSpec,
    RosWalledGardenEntry,
    RouterError,
    RouterTarget,
    RouterUnreachableError,
    SystemInfo,
    VersionedScript,
)


@dataclass
class _StoredUser:
    user: RosUser
    password: SecretStr


@dataclass
class FakeRouterState:
    identity: str = "MikroTik"
    board_name: str = "hAP ac lite"
    routeros_version: str = "7.16.2"
    architecture: str = "mipsbe"
    free_storage: int = 12_000_000
    online: bool = True
    profiles: dict[str, RosUserProfile] = field(default_factory=dict)
    users: dict[str, _StoredUser] = field(default_factory=dict)
    active: dict[str, RosActiveSession] = field(default_factory=dict)
    files: dict[str, bytes] = field(default_factory=dict)
    hotspot_profiles: dict[str, RosHotspotProfile] = field(
        default_factory=lambda: {
            "hsprof1": RosHotspotProfile("hsprof1", "hotspot", ("http-chap", "cookie"))
        }
    )
    walled_garden: list[RosWalledGardenEntry] = field(default_factory=list)
    scripts: dict[str, VersionedScript] = field(default_factory=dict)
    schedulers: dict[str, str | None] = field(default_factory=dict)
    system_scripts: dict[str, str | None] = field(default_factory=dict)
    next_id: int = 1

    def new_id(self) -> str:
        value = f"*{self.next_id:X}"
        self.next_id += 1
        return value


class FakeRouterGateway:
    def __init__(self) -> None:
        self._routers: dict[uuid.UUID, FakeRouterState] = {}
        self._served: dict[str, bytes] = {}  # URL -> contenu, pour fetch_file

    # --------------------------------------------------------------- aides de test
    def state(self, router_id: uuid.UUID) -> FakeRouterState:
        return self._routers.setdefault(router_id, FakeRouterState())

    def serve(self, url: str, content: bytes) -> None:
        self._served[url] = content

    def simulate_login(
        self,
        router_id: uuid.UUID,
        name: str,
        password: str,
        *,
        mac: str,
        address: str,
        server: str = "hotspot1",
    ) -> RosActiveSession:
        """Ce que fait RouterOS quand un client saisit un code sur le portail."""
        state = self.state(router_id)
        stored = state.users.get(name)
        if stored is None or stored.password.get_secret_value() != password:
            raise RouterError("invalid username or password")
        user = stored.user
        if user.disabled:
            raise RouterError("user is disabled")
        if user.limit_uptime_s is not None and user.uptime_used_s >= user.limit_uptime_s:
            raise RouterError("uptime limit reached")
        profile = state.profiles[user.profile].spec
        sessions = [s for s in state.active.values() if s.user == name]
        if len(sessions) >= profile.shared_users:
            raise RouterError("no more sessions are allowed for user")
        session = RosActiveSession(
            ros_id=state.new_id(),
            user=name,
            server=server,
            address=address,
            mac_address=mac,
            uptime_s=0,
            bytes_in=0,
            bytes_out=0,
        )
        state.active[session.ros_id] = session
        return session

    def simulate_usage(
        self, router_id: uuid.UUID, name: str, *, seconds: int, bytes_in: int
    ) -> None:
        state = self.state(router_id)
        stored = state.users[name]
        stored.user = replace(
            stored.user,
            uptime_used_s=stored.user.uptime_used_s + seconds,
            bytes_in=stored.user.bytes_in + bytes_in,
        )

    # --------------------------------------------------------------- passerelle
    def _router(self, target: RouterTarget) -> FakeRouterState:
        state = self.state(target.router_id)
        if not state.online:
            raise RouterUnreachableError("routeur injoignable (simulation)")
        return state

    async def system_info(self, target: RouterTarget) -> SystemInfo:
        state = self._router(target)
        return SystemInfo(
            identity=state.identity,
            board_name=state.board_name,
            routeros_version=state.routeros_version,
            architecture=state.architecture,
            uptime_s=3600,
            cpu_load_pct=3,
            free_memory=20_000_000,
            free_storage=state.free_storage,
            clock_utc=datetime.now(UTC),
        )

    async def list_user_profiles(self, target: RouterTarget) -> list[RosUserProfile]:
        return list(self._router(target).profiles.values())

    async def upsert_user_profile(
        self, target: RouterTarget, spec: RosUserProfileSpec
    ) -> RosUserProfile:
        state = self._router(target)
        existing = state.profiles.get(spec.name)
        profile = RosUserProfile(existing.ros_id if existing else state.new_id(), spec)
        state.profiles[spec.name] = profile
        return profile

    async def list_users(
        self, target: RouterTarget, *, comment_prefix: str | None = None
    ) -> list[RosUser]:
        users = [s.user for s in self._router(target).users.values()]
        if comment_prefix is not None:
            users = [u for u in users if (u.comment or "").startswith(comment_prefix)]
        return users

    async def upsert_users(
        self, target: RouterTarget, users: Sequence[RosUserSpec]
    ) -> list[RosUser]:
        if len(users) > MAX_USERS_PER_CALL:
            raise ValueError(f"Au plus {MAX_USERS_PER_CALL} comptes par appel")
        state = self._router(target)
        for spec in users:  # RouterOS refuse un profil inconnu : on vérifie tout avant d'écrire
            if spec.profile not in state.profiles:
                raise RouterError(f"input does not match any value of profile: {spec.profile}")
        result = []
        for spec in users:
            existing = state.users.get(spec.name)
            user = RosUser(
                ros_id=existing.user.ros_id if existing else state.new_id(),
                name=spec.name,
                profile=spec.profile,
                server=spec.server,
                limit_uptime_s=spec.limit_uptime_s,
                limit_bytes_total=spec.limit_bytes_total,
                comment=spec.comment,
                disabled=spec.disabled,
                uptime_used_s=existing.user.uptime_used_s if existing else 0,
                bytes_in=existing.user.bytes_in if existing else 0,
                bytes_out=existing.user.bytes_out if existing else 0,
            )
            state.users[spec.name] = _StoredUser(user, spec.password)
            result.append(user)
        return result

    async def set_users_disabled(
        self, target: RouterTarget, names: Sequence[str], disabled: bool
    ) -> None:
        state = self._router(target)
        missing = [n for n in names if n not in state.users]
        if missing:
            raise RouterError(f"no such item: {missing[0]}")
        for name in names:
            stored = state.users[name]
            stored.user = replace(stored.user, disabled=disabled)

    async def remove_users(self, target: RouterTarget, names: Sequence[str]) -> None:
        state = self._router(target)
        missing = [n for n in names if n not in state.users]
        if missing:
            raise RouterError(f"no such item: {missing[0]}")
        for name in names:
            del state.users[name]

    async def list_active(self, target: RouterTarget) -> list[RosActiveSession]:
        return list(self._router(target).active.values())

    async def kick(self, target: RouterTarget, session_ids: Sequence[str]) -> None:
        state = self._router(target)
        for session_id in session_ids:
            state.active.pop(session_id, None)

    async def walled_garden(self, target: RouterTarget) -> list[RosWalledGardenEntry]:
        return list(self._router(target).walled_garden)

    async def replace_walled_garden(
        self, target: RouterTarget, entries: Sequence[RosWalledGardenEntry]
    ) -> None:
        self._router(target).walled_garden = list(entries)

    async def fetch_file(
        self, target: RouterTarget, url: str, dst_path: str, *, sha256: str
    ) -> RosFile:
        state = self._router(target)
        content = self._served.get(url)
        if content is None:
            raise RouterError("failure: 404 Not Found")
        digest = hashlib.sha256(content).hexdigest()
        if digest != sha256:
            raise RouterError("empreinte du fichier téléchargé différente de l'attendue")
        if len(content) > state.free_storage:
            raise RouterError("not enough space")
        state.files[dst_path] = content
        state.free_storage -= len(content)
        return RosFile(dst_path, len(content), digest)

    async def list_files(self, target: RouterTarget, prefix: str) -> list[RosFile]:
        state = self._router(target)
        return [
            RosFile(name, len(data), hashlib.sha256(data).hexdigest())
            for name, data in sorted(state.files.items())
            if name.startswith(prefix)
        ]

    async def hotspot_profile(self, target: RouterTarget, name: str) -> RosHotspotProfile:
        state = self._router(target)
        if name not in state.hotspot_profiles:
            raise RouterError(f"no such item: {name}")
        return state.hotspot_profiles[name]

    async def set_html_directory(self, target: RouterTarget, profile: str, directory: str) -> None:
        state = self._router(target)
        if profile not in state.hotspot_profiles:
            raise RouterError(f"no such item: {profile}")
        if directory != "hotspot" and not any(n.startswith(f"{directory}/") for n in state.files):
            raise RouterError(f"répertoire absent : {directory}")
        state.hotspot_profiles[profile] = replace(
            state.hotspot_profiles[profile], html_directory=directory
        )

    async def backup(self, target: RouterTarget, name: str, password: SecretStr) -> RosFile:
        state = self._router(target)
        content = f"backup:{state.identity}:{len(password.get_secret_value())}".encode()
        state.files[f"{name}.backup"] = content
        return RosFile(f"{name}.backup", len(content), hashlib.sha256(content).hexdigest())

    async def export(self, target: RouterTarget, name: str) -> RosFile:
        state = self._router(target)
        content = f"# export {state.identity}\n/ip hotspot user profile\n".encode()
        state.files[f"{name}.rsc"] = content
        return RosFile(f"{name}.rsc", len(content), hashlib.sha256(content).hexdigest())

    async def install_script(self, target: RouterTarget, script: VersionedScript) -> None:
        if hashlib.sha256(script.source.encode()).hexdigest() != script.sha256:
            raise ValueError("Empreinte du script incohérente")
        self._router(target).scripts[script.name] = script

    async def read_mikhmon_artifacts(self, target: RouterTarget) -> MikhmonArtifacts:
        state = self._router(target)
        return MikhmonArtifacts(
            profile_on_login={},
            system_scripts=dict(state.system_scripts),
            schedulers=dict(state.schedulers),
        )

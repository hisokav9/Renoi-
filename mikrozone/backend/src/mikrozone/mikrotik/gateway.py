"""Contrat unique de la passerelle RouterOS (docs/v2/05-interfaces-modules.md §1.3).

Implémenté par le faux routeur (développement, tests ; par défaut) et, au lot 4, par
l'adaptateur API-SSL. Aucune méthode n'accepte de commande brute : chaque opération est typée.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

from pydantic import SecretStr

from mikrozone.mikrotik.types import (
    MikhmonArtifacts,
    RosActiveSession,
    RosFile,
    RosHotspotProfile,
    RosUser,
    RosUserProfile,
    RosUserProfileSpec,
    RosUserSpec,
    RosWalledGardenEntry,
    RouterTarget,
    SystemInfo,
    VersionedScript,
)


class RouterGateway(Protocol):
    async def system_info(self, target: RouterTarget) -> SystemInfo: ...

    async def list_user_profiles(self, target: RouterTarget) -> list[RosUserProfile]: ...

    async def upsert_user_profile(
        self, target: RouterTarget, spec: RosUserProfileSpec
    ) -> RosUserProfile: ...

    async def list_users(
        self, target: RouterTarget, *, comment_prefix: str | None = None
    ) -> list[RosUser]: ...

    async def upsert_users(
        self, target: RouterTarget, users: Sequence[RosUserSpec]
    ) -> list[RosUser]: ...

    async def set_users_disabled(
        self, target: RouterTarget, names: Sequence[str], disabled: bool
    ) -> None: ...

    async def remove_users(self, target: RouterTarget, names: Sequence[str]) -> None: ...

    async def list_active(self, target: RouterTarget) -> list[RosActiveSession]: ...

    async def kick(self, target: RouterTarget, session_ids: Sequence[str]) -> None: ...

    async def walled_garden(self, target: RouterTarget) -> list[RosWalledGardenEntry]: ...

    async def replace_walled_garden(
        self, target: RouterTarget, entries: Sequence[RosWalledGardenEntry]
    ) -> None: ...

    async def fetch_file(
        self, target: RouterTarget, url: str, dst_path: str, *, sha256: str
    ) -> RosFile: ...

    async def list_files(self, target: RouterTarget, prefix: str) -> list[RosFile]: ...

    async def hotspot_profile(self, target: RouterTarget, name: str) -> RosHotspotProfile: ...

    async def set_html_directory(
        self, target: RouterTarget, profile: str, directory: str
    ) -> None: ...

    async def backup(self, target: RouterTarget, name: str, password: SecretStr) -> RosFile: ...

    async def export(self, target: RouterTarget, name: str) -> RosFile: ...

    async def install_script(self, target: RouterTarget, script: VersionedScript) -> None: ...

    async def read_mikhmon_artifacts(self, target: RouterTarget) -> MikhmonArtifacts: ...

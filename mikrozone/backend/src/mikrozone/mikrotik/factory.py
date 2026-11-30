"""Choix de l'adaptateur et garde-fous de connexion (« ne pas connecter un routeur réel sans
validation préalable »).

Trois verrous, tous nécessaires pour joindre un vrai routeur :

1. ``MZ_ROUTER_GATEWAY=api_ssl`` (par défaut : ``fake``) ;
2. ``MZ_ROUTER_NETWORK_ENABLED=true`` (par défaut : ``false``) ;
3. routeur ``active`` dont la connexion a été validée par le propriétaire (contrainte en base).
"""

from __future__ import annotations

from mikrozone.core.errors import RouterNetworkDisabledError, RouterNotApprovedError
from mikrozone.mikrotik.fake import FakeRouterGateway
from mikrozone.mikrotik.gateway import RouterGateway
from mikrozone.mikrotik.types import RouterTarget
from mikrozone.settings import Settings


class GatewayFactory:
    def __init__(self, settings: Settings, fake: FakeRouterGateway | None = None) -> None:
        self._settings = settings
        self.fake = fake or FakeRouterGateway()

    def for_target(self, target: RouterTarget) -> RouterGateway:
        if self._settings.router_gateway == "fake":
            return self.fake
        if not self._settings.router_network_enabled:
            raise RouterNetworkDisabledError(
                "MZ_ROUTER_NETWORK_ENABLED est désactivé : aucun routeur réel ne sera contacté"
            )
        if not (target.active and target.connection_approved):
            raise RouterNotApprovedError()
        if target.address is None:
            raise RouterNotApprovedError("Routeur non enrôlé (aucune adresse de tunnel)")
        raise NotImplementedError("Adaptateur API-SSL : livré au lot 4, après validation")

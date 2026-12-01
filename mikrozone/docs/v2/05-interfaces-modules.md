# 05 — Spécification des interfaces entre modules

Règles communes :

- Un module n'expose que son **service** (paquet `modules/<module>/service.py`) et ses types
  publics (`modules/<module>/types.py`). Ses modèles SQLAlchemy et ses tables restent privés.
- Toute méthode prend un `ActorContext` en premier argument et **vérifie elle-même** les
  permissions. Les adaptateurs d'entrée (bot, API, worker) ne font aucune vérification métier
  qu'un service ne referait pas.
- Les services ne valident pas la transaction : l'appelant (adaptateur d'entrée ou orchestrateur)
  ouvre une unité de travail, appelle un ou plusieurs services, puis valide. Les effets de bord
  passent par l'outbox, publiée après validation.
- Les signatures ci-dessous sont des contrats ; les noms définitifs seront fixés à l'implémentation.

## 1. Contrats communs et ports

### 1.1 Contexte, argent, erreurs

```python
@dataclass(frozen=True, slots=True)
class ActorContext:
    organization_id: UUID
    actor_type: Literal["member", "platform_staff", "system"]
    member_id: UUID | None
    role: Role | None
    permissions: frozenset[Permission]
    hotspot_scope: frozenset[UUID] | None   # None = toutes les zones
    reseller_id: UUID | None                # renseigné si l'acteur est revendeur
    channel: Literal["telegram", "api", "worker", "webhook", "cli"]
    request_id: str

    def require(self, permission: Permission, *, hotspot_id: UUID | None = None) -> None: ...

    @classmethod
    def system(cls, organization_id: UUID, *, task: str, request_id: str) -> "ActorContext": ...


@dataclass(frozen=True, slots=True)
class Money:
    amount_minor: int          # jamais de float
    currency: str              # "XOF"


class DomainError(Exception):          # → application/problem+json (RFC 9457)
    code: str                          # stable, ex. "wallet.insufficient_funds"
    http_status: int
# Sous-classes : NotFound (404, y compris ressource d'un autre tenant), Forbidden (403),
# Conflict (409), InsufficientFunds (409), LimitExceeded (422), ConfirmationRequired (428),
# RouterUnavailable (503), ProviderUnavailable (503).
```

### 1.2 Ports d'infrastructure

```python
class UnitOfWork(Protocol):            # session SQLAlchemy ouverte pour un tenant (RLS positionnée)
    async def __aenter__(self) -> "UnitOfWork": ...
    async def commit(self) -> None: ...

class SecretVault(Protocol):
    async def put(self, ctx: ActorContext, purpose: SecretPurpose, plaintext: bytes) -> UUID: ...
    async def get(self, ctx: ActorContext, secret_id: UUID, purpose: SecretPurpose) -> bytes: ...
    def hmac(self, organization_id: UUID, domain: str, value: str) -> bytes: ...  # codes, numéros, MAC

class EventOutbox(Protocol):
    def add(self, ctx: ActorContext, topic: str, aggregate: tuple[str, UUID], payload: BaseModel) -> None: ...

class AuditLog(Protocol):
    def record(self, ctx: ActorContext, action: str, resource: tuple[str, str], **metadata: JsonValue) -> None: ...

class ObjectStorage(Protocol):         # S3 compatible, chiffrement côté serveur imposé
    async def put(self, key: str, data: bytes, *, content_type: str, expires_at: datetime | None) -> None: ...
    async def signed_url(self, key: str, ttl: timedelta, *, single_use: bool) -> str: ...

class Clock(Protocol):
    def now(self) -> datetime: ...
```

### 1.3 Passerelle RouterOS

Contrat unique pour le faux routeur, l'API-SSL et, plus tard, l'API REST. Aucune méthode
n'accepte de commande brute.

```python
class RouterGateway(Protocol):
    async def system_info(self, target: RouterTarget) -> SystemInfo: ...      # modèle, version, ressources, horloge
    async def list_user_profiles(self, target: RouterTarget) -> list[RosUserProfile]: ...
    async def upsert_user_profile(self, target: RouterTarget, profile: RosUserProfileSpec) -> RosUserProfile: ...
    async def list_users(self, target: RouterTarget, *, comment_prefix: str | None = None) -> list[RosUser]: ...
    async def upsert_users(self, target: RouterTarget, users: Sequence[RosUserSpec]) -> list[RosUser]: ...  # ≤ 200
    async def set_users_disabled(self, target: RouterTarget, names: Sequence[str], disabled: bool) -> None: ...
    async def remove_users(self, target: RouterTarget, names: Sequence[str]) -> None: ...
    async def list_active(self, target: RouterTarget) -> list[RosActiveSession]: ...
    async def kick(self, target: RouterTarget, session_ids: Sequence[str]) -> None: ...
    async def walled_garden(self, target: RouterTarget) -> list[RosWalledGardenEntry]: ...
    async def replace_walled_garden(self, target: RouterTarget, entries: Sequence[RosWalledGardenSpec]) -> None: ...
    async def fetch_file(self, target: RouterTarget, url: str, dst_path: str, *, sha256: str) -> RosFile: ...
    async def list_files(self, target: RouterTarget, prefix: str) -> list[RosFile]: ...
    async def hotspot_profile(self, target: RouterTarget, name: str) -> RosHotspotProfile: ...
    async def set_html_directory(self, target: RouterTarget, profile: str, directory: str) -> None: ...
    async def backup(self, target: RouterTarget, name: str, password: SecretStr) -> RosFile: ...
    async def export(self, target: RouterTarget, name: str) -> RosFile: ...
    async def install_script(self, target: RouterTarget, script: VersionedScript) -> None: ...
    async def read_mikhmon_artifacts(self, target: RouterTarget) -> MikhmonArtifacts: ...  # lecture seule

@dataclass(frozen=True)
class RouterTarget:                    # construit par network à partir de la base, jamais par l'appelant
    router_id: UUID
    tunnel_ip: IPv4Address
    api_port: int
    username: str
    password: SecretStr
    tls_cert_sha256: bytes | None
    routeros_version: Version | None
```

Les adaptateurs refusent tout appel si `MZ_ROUTER_NETWORK_ENABLED` est faux ou si le routeur n'est
pas `active` (sauf lectures d'enrôlement), et appliquent un délai maximal par appel.

### 1.4 Actions et opérations routeur

```python
class RouterAction(Protocol[P]):
    name: ClassVar[str]                     # ex. "hotspot.user.upsert_many"
    version: ClassVar[int]
    mutating: ClassVar[bool]
    requires_confirmation: ClassVar[bool]
    requires_backup: ClassVar[bool]
    supported_routeros: ClassVar[SpecifierSet]
    params_model: ClassVar[type[P]]         # Pydantic, champs bornés, aucun secret

    async def preconditions(self, gw: RouterGateway, t: RouterTarget, p: P) -> None: ...
    async def plan(self, gw: RouterGateway, t: RouterTarget, p: P) -> ActionPlan: ...     # différence lisible
    async def apply(self, gw: RouterGateway, t: RouterTarget, p: P) -> JsonDict: ...
    async def verify(self, gw: RouterGateway, t: RouterTarget, p: P, applied: JsonDict) -> None: ...
    async def compensate(self, gw: RouterGateway, t: RouterTarget, p: P, applied: JsonDict) -> None: ...


class RouterOperationService:
    async def submit(self, ctx: ActorContext, router_id: UUID, action: str, params: JsonDict, *,
                     idempotency_key: str, priority: Priority = Priority.NORMAL) -> OperationRef: ...
        # → pending_confirmation (avec ActionPlan pour le récapitulatif) ou queued
    async def confirm(self, ctx: ActorContext, operation_id: UUID, confirmation_id: UUID) -> OperationRef: ...
    async def get(self, ctx: ActorContext, operation_id: UUID) -> OperationView: ...
    # Exécution (worker router uniquement) :
    async def run(self, operation_id: UUID, *, lease_owner: str) -> None: ...
```

### 1.5 Prestataire de paiement

```python
class ProviderCapabilities(BaseModel):
    push_ussd: bool
    hosted_page: bool
    webhooks: bool
    status_query: bool                     # obligatoire pour l'activation automatique
    refund: Literal["none", "full", "partial"]
    statement_api: bool                    # relevés pour le rapprochement

class PaymentProvider(Protocol):
    code: ClassVar[str]
    capabilities: ClassVar[ProviderCapabilities]

    async def initiate(self, account: ProviderAccount, intent: IntentView) -> Initiation: ...
        # référence prestataire, éventuelle URL/hôte à autoriser dans le walled garden
    async def query_status(self, account: ProviderAccount, provider_reference: str) -> ProviderStatus: ...
    def parse_webhook(self, account: ProviderAccount, headers: Mapping[str, str], body: bytes) -> WebhookEvent: ...
        # vérifie la signature (temps constant) ; lève InvalidSignature ; renvoie dedup_key et référence
    async def refund(self, account: ProviderAccount, payment: IntentView, amount: Money, key: str) -> RefundResult: ...
    async def statement(self, account: ProviderAccount, period: DateRange) -> list[StatementLine]: ...
```

Un webhook ne fait **jamais** passer une intention à `succeeded` : `PaymentService` appelle
toujours `query_status` et n'accepte que ce statut. Un prestataire sans `status_query` n'est
utilisable qu'en mode manuel.

## 2. Services par module

| Module | Service et opérations principales |
|---|---|
| organizations | `Authorization.require(ctx, perm, hotspot_id=)` · `Members.invite / accept_invitation / suspend / set_permissions / transfer_ownership` · `Confirmations.create(ctx, action, payload) → ConfirmationView` / `consume(ctx, id, payload)` · `Approvals.request / decide` |
| audit | `AuditLog.record` (port §1.2) |
| billing | `Entitlements.check(ctx, feature, quantity=1)` → `LimitExceeded` · `Subscriptions.current / change_plan / mark_paid` |
| network | `Routers.register(ctx, name) → EnrollmentScript` · `complete_enrollment(token, public_key) ` · `approve_connection(ctx, router_id, confirmation_id)` · `target(ctx, router_id) → RouterTarget` (réservé aux workers) · `Hotspots.create / update / list` |
| mikrotik | `RouterOperationService` (§1.4) · `Backups.create / list` |
| hotspot | `Offers.create / update / archive / list_public(hotspot)` · `Profiles.sync(ctx, router_id)` · `Users.reconcile(ctx, router_id)` · `Sessions.ingest(ctx, router_id, snapshot)` → émet `voucher.activated` · `Expirations.enforce(ctx, router_id)` |
| ledger | `Ledger.open_account(ctx, kind, owner, currency, floor)` · `Ledger.post(ctx, Posting(type, entries, idempotency_key, reference, memo))` → transaction existante si la clé est rejouée · `Ledger.reverse(ctx, tx_id, reason, key)` · `Ledger.balance(ctx, account_id)` |
| vouchers | `Batches.create(ctx, BatchRequest) → BatchView` · `Batches.mark_synced / mark_failed` · `Vouchers.assign(ctx, batch_id, reseller_id)` · `mark_sold(ctx, voucher_id, sale_id)` · `mark_activated(ctx, voucher_id, at)` · `revoke(ctx, voucher_id, reason)` · `reveal_code(ctx, voucher_id)` (audité) · `Print.request(ctx, batch_id, format)` |
| sales | `Sales.record(ctx, SaleRequest)` → vente + écriture + `sale.confirmed` · `Sales.cancel(ctx, sale_id, reason)` → écriture inverse + `sale.cancelled` |
| resellers | `Resellers.create / activate / suspend / reactivate / close / set_limits / set_hotspots` · `Wallets.view(ctx, reseller_id)` · `Topups.request / approve / reject` · `Lots.buy(ctx, reseller_id, offer_id, quantity, key)` (saga §9.2 de l'architecture) · `Commissions.on_sale_confirmed / on_voucher_activated / on_sale_cancelled` · `Commissions.rules_*` · `Payouts.*` |
| payments | `Payments.create_intent(ctx, IntentRequest)` · `Payments.ingest_webhook(provider, public_id, headers, body)` → reçu enregistré · `Payments.process_receipt(receipt_id)` · `Payments.verify(ctx, intent_id)` · `Payments.refund(ctx, intent_id, amount, reason)` · `Reconciliation.run(ctx, account_id, period)` |
| checkout | `Checkout.start(zone_public_id, offer_code, msisdn, client_mac, key) → token` · `Checkout.poll(token, client_mac) → status [+ code une seule fois]` · réagit à `payment.succeeded` (purpose `voucher_purchase`) |
| captive_portal | `Themes.create / new_version / freeze` · `Builds.build(ctx, hotspot_id, theme_version_id) → BuildView` (rendu, validation, aperçus) · `Deployments.publish(ctx, build_id) → confirmation` · `Deployments.rollback(ctx, hotspot_id)` |
| mikhmon_compat | `Mikhmon.detect(ctx, router_id)` · `Imports.plan(ctx, router_id) → ImportPlan` · `Imports.apply(ctx, job_id, confirmation_id)` · `Exports.vouchers_csv / sales_csv` |
| reports | `Reports.organization(ctx, period, hotspot_id=)` · `Reports.reseller(ctx, reseller_id, period)` · `Reports.funnel(ctx, period)` — toujours créés / attribués / vendus / activés séparément |

### Résolution de la règle de commission

Parmi les règles actives à la date de l'événement et dont le `trigger_event` correspond :
priorité à la plus spécifique, dans l'ordre (revendeur, forfait, zone) → (revendeur, forfait) →
(revendeur, zone) → (revendeur) → (forfait, zone) → (forfait) → (zone) → générale. La contrainte
d'exclusion garantit qu'il n'existe qu'une règle par niveau. Montant : fixe, ou
`floor(montant encaissé × points de base / 10 000)`.

## 3. Événements

Publiés par l'outbox après validation ; livraison au moins une fois ; consommateurs idempotents.

| Sujet | Émetteur | Contenu | Consommateurs |
|---|---|---|---|
| `router.enrolled` | network | routeur, version | network (lecture d'inventaire), bot (notification) |
| `router.health_changed` | network | état, cause | bot (alerte au propriétaire) |
| `router.operation.finished` | mikrotik | opération, action, état, résultat | module demandeur (vouchers, captive_portal, mikhmon_compat) |
| `voucher.batch.ready` / `voucher.batch.failed` | vouchers | lot, nombre synchronisé | resellers (capture ou libération), bot |
| `voucher.activated` | hotspot | ticket, date | vouchers (état), resellers (commission « activation »), reports |
| `voucher.expired` / `voucher.revoked` | hotspot / vouchers | ticket, motif | reports, hotspot (retrait du compte) |
| `sale.confirmed` | sales | vente, canal, montant | vouchers (état), resellers (commission « vente »), reports |
| `sale.cancelled` | sales | vente, motif | resellers (reprise de commission), vouchers (révocation) |
| `payment.succeeded` | payments | intention, objet, montant | checkout (ticket), resellers (rechargement Mobile Money), billing (facture payée) |
| `payment.failed` / `payment.expired` | payments | intention | checkout, bot |
| `payment.refunded` | payments | intention, montant | sales (annulation), vouchers (révocation) |
| `reseller.suspended` | resellers | revendeur | bot (fermeture des parcours en cours) |
| `portal.deployed` / `portal.rolled_back` | captive_portal | zone, paquet | bot |
| `subscription.status_changed` | billing | état | organizations (lecture seule si suspendu), bot |

## 4. API interne

Préfixe `/v1`. Authentification : jeton d'accès court (interface web privée future) ou appel
interne du bot. Toutes les routes : autorisation limitée au tenant, validation stricte (champs
inconnus refusés), `Idempotency-Key` sur les créations, audit des actions sensibles.

| Méthode et chemin | Usage | Permission |
|---|---|---|
| `POST /organizations/{org_id}/resellers` | créer un revendeur | `resellers.manage` |
| `GET /organizations/{org_id}/resellers` | lister, rechercher | `resellers.manage` |
| `POST /resellers/{id}/suspend` · `/reactivate` · `/close` | cycle de vie | `resellers.manage` + confirmation |
| `GET /resellers/{id}/wallet` | portefeuille | `resellers.wallet.read_any` ou soi-même |
| `POST /resellers/{id}/topups` · `POST /topups/{id}/approve` | rechargement manuel | `resellers.topup.approve` |
| `POST /resellers/{id}/voucher-batches` | achat de lot | `resellers.buy_lot` (soi-même) |
| `GET /resellers/{id}/reports` | statistiques | `reports.org` ou soi-même |
| `POST /hotspots/{id}/vouchers/batches` | lot de stock | `vouchers.generate` |
| `POST /vouchers/{id}/revoke` | révocation | `vouchers.revoke` + confirmation |
| `POST /sales` · `POST /sales/{id}/cancel` | vente au comptoir, annulation | `sales.record_counter` |
| `POST /routers` · `POST /routers/{id}/approve` | enrôlement, validation | `network.approve` |
| `POST /routers/{id}/operations` · `POST /operations/{id}/confirm` | action du catalogue | `network.operate` |
| `POST /hotspots/{id}/portal/build` | construire un paquet | `portal.edit` |
| `POST /hotspots/{id}/portal/publish` · `/rollback` | publier, revenir | `portal.publish` + confirmation |
| `POST /routers/{id}/mikhmon/scan` · `/imports` · `/imports/{id}/apply` | compatibilité Mikhmon | `mikhmon.import` |
| `POST /payments/refunds` | remboursement | `payments.refund` (+ double validation) |

Surfaces publiques (sans session, chacune limitée en débit et en taille) :

| Méthode et chemin | Appelant | Protection |
|---|---|---|
| `POST /telegram/webhook/{chemin}` | Telegram | jeton secret d'en-tête, déduplication |
| `POST /v1/payments/webhooks/{provider}/{public_id}` | prestataire | signature, boîte de réception, vérification par interrogation |
| `POST /v1/checkout/{zone_public_id}/intents` · `GET /v1/checkout/intents/{token}` | portail local | identifiant de zone public, jeton de suivi, empreinte MAC, débit limité, code remis une fois |
| `POST /v1/routers/enroll` | routeur | jeton à usage unique (30 min), empreinte stockée seulement |

## 5. Commandes Telegram

| Commande | Rôles | Permission | Confirmation |
|---|---|---|---|
| `/start [jeton]` | tous | — (rattachement par invitation) | — |
| `/org` | membre de plusieurs organisations | — | — |
| `/resellers` | owner, manager | `resellers.manage` | — |
| `/reseller_add` | owner, manager | `resellers.manage` | ✔ |
| `/reseller_suspend` | owner, manager | `resellers.manage` | ✔ |
| `/reseller_wallet` | owner, manager | `resellers.wallet.read_any` | — |
| `/reseller_topup` | owner, manager | `resellers.topup.approve` | ✔ (+ double validation au-delà du seuil) |
| `/reseller_report` | owner, manager | `reports.org` | — |
| `/commission_rules` | owner, manager | `commissions.manage` | ✔ pour toute modification |
| `/balance` | reseller | soi-même | — |
| `/packages` | reseller | soi-même (zones autorisées) | — |
| `/buy_lot` | reseller | `resellers.buy_lot` | ✔ |
| `/my_vouchers` | reseller | soi-même | — (codes en document protégé) |
| `/my_sales` | reseller | soi-même | ✔ pour déclarer une vente |
| `/my_report` | reseller | soi-même | — |
| `/routers`, `/router_add` | owner (ajout), owner/manager/support (lecture) | `network.read` / `network.approve` | ✔ pour l'autorisation de connexion |
| `/hotspots`, `/offers` | owner, manager | `offers.manage` | ✔ pour prix et suppression |
| `/vouchers` (générer, imprimer, révoquer) | owner, manager | `vouchers.*` | ✔ pour révoquer |
| `/sell` | owner, manager, seller | `sales.record_counter` | ✔ |
| `/sessions` (voir, couper) | owner, manager, support | `network.read` / `network.operate` | ✔ pour couper |
| `/portal` (modèle, réglages, aperçu, publier, revenir) | owner, manager, support | `portal.edit` / `portal.publish` | ✔ pour publier et revenir |
| `/payments` (comptes, remboursements) | owner | `payments.*` | ✔ |
| `/mikhmon` (analyser, importer) | owner | `mikhmon.import` | ✔ pour appliquer |
| `/plan` | owner | `org.manage` | ✔ pour changer d'offre |
| `/help` | tous | — | — |

Un revendeur suspendu ou fermé ne peut plus acheter ni générer : la vérification a lieu dans
`Lots.buy` (pas seulement dans le menu), et l'événement `reseller.suspended` interrompt ses
conversations en cours.

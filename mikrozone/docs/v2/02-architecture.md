# 02 — Architecture technique V2

Statut : **proposition soumise à validation**. Les décisions structurantes sont justifiées dans
[06-decisions.md](06-decisions.md) (référencées DT-xx) ; les risques dans [07-risques.md](07-risques.md)
(R-xx).

## 1. Principes directeurs

Ils traduisent les contraintes du cahier des charges en règles vérifiables.

| Contrainte | Règle d'architecture | Où elle est garantie |
|---|---|---|
| Ne jamais activer un accès Internet avant confirmation du paiement | Un compte Hotspot n'est créé sur le routeur qu'après un paiement **vérifié côté serveur** (statut interrogé chez le prestataire) ; le *walled garden* n'ouvre que deux hôtes précis | Base : `payment_intents` refuse `succeeded` sans `verified_by` et un ticket sans paiement confirmé ; code : `checkout` |
| Ne jamais considérer un ticket généré comme une vente | Une vente est une ligne de `sales`, jamais un état de ticket ; les rapports comptent séparément créés / attribués / vendus / activés | Base : `uq_sales_voucher_confirmed` ; rapports |
| Ne pas connecter un routeur réel sans validation préalable | Interrupteur global `MZ_ROUTER_NETWORK_ENABLED=false` par défaut + validation par routeur (`connection_approved_at`) + adaptateur factice pour le développement | Base : `routers_check` ; code : `mikrotik/gateway` |
| Ne pas publier les interfaces d'administration RouterOS sur Internet | Le routeur ouvre lui-même le tunnel WireGuard vers la plateforme ; aucun port n'est ouvert côté WAN ; l'API n'écoute que sur l'adresse du tunnel | Script d'enrôlement ; vérification de santé |
| Isolation stricte multi-tenant | Trois barrières : contexte d'organisation obligatoire dans les services, clés étrangères composites, Row-Level Security PostgreSQL | Base (testé) ; tests d'accès croisés |
| Monolithe modulaire, modules testables séparément | Modules à dépendances acycliques vérifiées en CI ; chaque module n'accède qu'à ses tables ; communication par services et événements | `import-linter` en CI |
| Pas de commande RouterOS libre (y compris par l'IA) | Catalogue fermé d'actions typées, validées, avec préconditions, sauvegarde, vérification et retour arrière | `mikrotik/actions` |

## 2. Vue d'ensemble

```mermaid
flowchart LR
    subgraph Utilisateurs
      ADM[Propriétaire, manager,<br/>vendeur, support]
      RES[Revendeur]
      CLI[Client Wi-Fi]
    end
    subgraph Site["Wi-Fi Zone (Niger)"]
      RT[Routeur MikroTik<br/>Hotspot + portail local]
    end
    subgraph SaaS["Plateforme MikroZone"]
      API[API FastAPI<br/>+ bot Aiogram 3]
      W[Workers Celery<br/>default · router · payments · documents]
      B[Celery beat]
      HUB[Concentrateur<br/>WireGuard]
      PG[(PostgreSQL)]
      RD[(Redis)]
      S3[(Stockage objet<br/>chiffré)]
    end
    PSP[Prestataires de paiement]
    TG[Telegram]

    ADM & RES -- commandes --> TG -- webhook HTTPS --> API
    CLI -- Wi-Fi --> RT
    CLI -. "API d'achat (walled garden)" .-> API
    RT == "tunnel WireGuard<br/>ouvert par le routeur" ==> HUB
    W -- "API-SSL via le tunnel" --> HUB
    PSP -- "webhooks signés" --> API
    W -- "vérification du statut" --> PSP
    API & W --> PG & RD & S3
    B --> RD
```

Le client Wi-Fi ne voit que le portail servi **par le routeur**. Il ne joint la plateforme que
pour un achat en ligne, via une API d'achat étroite autorisée par le *walled garden* (§10.3).

## 3. Déploiement

| Processus | Rôle | Réseau |
|---|---|---|
| `api` (uvicorn) | API REST interne, webhook Telegram (Aiogram), webhooks de paiement, API d'achat du portail | Public (HTTPS derrière un proxy inverse) |
| `worker-default` | Rapports, notifications, publication de l'outbox | Privé |
| `worker-router` | **Seul processus autorisé à joindre les routeurs** (via le tunnel) | Privé + route vers `10.200.0.0/16` |
| `worker-payments` | Initiation, vérification, rapprochement, remboursements | Privé + sortie vers les prestataires |
| `worker-documents` | PDF des tickets, rendu et validation des paquets de portail, aperçus | Privé |
| `beat` (une seule instance) | Planification : santé, synchronisation, expirations, rapprochement, récupération | Privé |
| `wg-hub` | Concentrateur WireGuard (un pair par routeur, pas de transit entre routeurs) | UDP public, `NET_ADMIN` |
| PostgreSQL 16, Redis 7, stockage objet compatible S3 | Données | Privé |

Hébergement : une **machine virtuelle** (VPS) pour le concentrateur et les workers routeur ; le
reste peut tourner sur la même machine au démarrage (Docker Compose) puis être séparé. Une
plateforme de conteneurs managés de type Render ne convient pas au concentrateur (R-14).

Développement local : `docker compose up` lance tout, avec `MZ_ROUTER_GATEWAY=fake` (aucun routeur
réel) et l'adaptateur de paiement `sandbox`. Un routeur virtuel MikroTik CHR peut être ajouté pour
les tests d'intégration réseau (§16).

## 4. Organisation du code

Arborescence cible du backend. Les dossiers des modules existants sont conservés ; leur contenu
est étendu.

```
backend/src/mikrozone/
├── main.py                 fabrique FastAPI (montage API, webhooks, bot)
├── settings.py             configuration typée (pydantic-settings), secrets en SecretStr
├── container.py            assemblage des dépendances (adaptateurs choisis par configuration)
├── core/                   erreurs, identifiants, argent, horloge, i18n, journaux, métriques
├── infra/                  base (session + contexte tenant), Redis, Celery, stockage, coffre de secrets, outbox
├── tenancy/                ActorContext, résolution du tenant, garde d'autorisation
├── modules/
│   ├── organizations/      (existant) organisations, membres, invitations, droits, portées
│   ├── audit/              journal d'audit
│   ├── billing/            offres SaaS, abonnements, droits d'usage
│   ├── network/            (existant : Router) routeurs, enrôlement, Wi-Fi Zones, santé
│   ├── hotspot/            profils, forfaits, comptes Hotspot, sessions, synchronisation
│   ├── ledger/             grand livre générique (aucune notion métier)
│   ├── vouchers/           lots, tickets, cycle de vie, impression
│   ├── sales/              ventes (comptoir, revendeur, en ligne, import)
│   ├── resellers/          comptes, portefeuilles, prix, achats de lots, commissions, rechargements
│   ├── payments/           prestataires, intentions, webhooks, vérification, remboursements, rapprochement
│   ├── checkout/           achat depuis le portail : intention → ticket → activation
│   ├── captive_portal/     thèmes, modèles, rendu, validation, paquet, publication
│   ├── mikhmon_compat/     détection, import, export, coexistence
│   └── reports/            vues de lecture et agrégats
├── mikrotik/               passerelle RouterOS (port + adaptateurs), catalogue d'actions,
│                           exécuteur d'opérations, sauvegardes, scripts versionnés
├── bot/                    Aiogram 3 : dispatcher, middlewares, routeurs par module, claviers, états
├── api/                    routes FastAPI (v1 interne, webhooks, checkout)
└── worker/                 application Celery, tâches, planification
```

### Règles de dépendance

Les flèches indiquent « peut importer ». Toute autre dépendance est refusée par
`import-linter` en CI.

```mermaid
flowchart BT
    core[core / infra / tenancy]
    org[organizations · audit · billing]
    mk[mikrotik]
    led[ledger]
    net[network]
    hs[hotspot]
    vo[vouchers]
    sa[sales]
    pay[payments]
    re[resellers]
    co[checkout]
    cp[captive_portal]
    mh[mikhmon_compat]
    rep[reports]
    ui[bot · api · worker]
    org --> core
    mk --> core
    led --> core
    net --> org & mk
    hs --> net
    vo --> hs & led
    sa --> vo & led
    pay --> led & org
    re --> sa & vo & led
    co --> pay & sa & vo
    cp --> hs & net
    mh --> vo & sa & hs
    rep --> core
    ui --> re & co & cp & mh & rep & org
```

- `payments` ne connaît ni les tickets ni les revendeurs : une intention a un `purpose` ; les
  modules intéressés réagissent à l'événement `payment.succeeded` (§6.6).
- `reports` ne dépend d'aucun module : il lit des **vues SQL** de lecture dédiées (schéma
  `reporting`), seule exception assumée à la règle « chaque module ses tables ».
- `bot`, `api` et `worker` sont des adaptateurs d'entrée : ils n'exécutent aucune requête SQL et
  n'appellent que des services.

## 5. Modules

| Module | Responsabilité | Tables possédées | Dépend de |
|---|---|---|---|
| organizations | Organisations, membres, rôles, permissions, portées, invitations, confirmations, double validation, personnel plateforme | `organizations`, `members`, `member_*`, `action_confirmations`, `approval_requests`, `platform_staff`, `support_access_grants` | core |
| audit | Journal « qui a fait quoi » | `audit_logs` | core |
| billing | Offres SaaS, abonnements, factures, droits d'usage (`Entitlements`) | `saas_plans`, `subscriptions`, `subscription_invoices`, `usage_counters` | organizations |
| mikrotik | Passerelle RouterOS, actions typées, exécution des opérations, sauvegardes | `router_operations`, `router_operation_events`, `router_backups` | core |
| network | Routeurs, enrôlement WireGuard, Wi-Fi Zones, santé | `routers`, `router_enrollment_tokens`, `wireguard_peers`, `hotspots`, `router_health_snapshots` | organizations, mikrotik |
| hotspot | Profils RouterOS, forfaits, comptes Hotspot, sessions, synchronisation, expiration | `hotspot_user_profiles`, `offers`, `hotspot_users`, `hotspot_sessions` | network |
| ledger | Comptes, transactions équilibrées, soldes | `ledger_*` | core |
| vouchers | Lots, tickets, attribution, révocation, impression | `voucher_*`, `vouchers` | hotspot, ledger |
| sales | Enregistrement et annulation des ventes | `sales` | vouchers, ledger |
| resellers | Revendeurs, prix, achats de lots, commissions, rechargements, versements | `resellers`, `reseller_*`, `commission_*`, `topup_requests` | sales, vouchers, ledger |
| payments | Comptes prestataires, intentions, webhooks, vérification, remboursements, rapprochement | `payment_*`, `webhook_receipts`, `refunds`, `reconciliation_*` | ledger, organizations |
| checkout | Parcours d'achat depuis le portail | — (orchestration) | payments, sales, vouchers |
| captive_portal | Thèmes, rendu, validation, paquets, déploiements | `portal_*` | hotspot, network |
| mikhmon_compat | Détection, import, export, coexistence | `mikhmon_detections`, `import_*` | vouchers, sales, hotspot |
| reports | Indicateurs et exports | vues `reporting.*` | — |

## 6. Mécanismes transverses

### 6.1 Isolation multi-tenant (DT-02)

1. **Contexte obligatoire.** Toute méthode de service reçoit un `ActorContext`
   (organisation, membre, rôle, permissions, zones autorisées, canal, identifiant de requête).
   La session de base de données est ouverte *pour* ce contexte.
2. **Row-Level Security.** Au début de chaque transaction, la session exécute
   `set_config('app.org_id', <org>, true)`. Les politiques RLS filtrent toutes les tables portant
   `organization_id`. Sans contexte, aucune ligne n'est visible (vérifié).
3. **Clés étrangères composites** `(organization_id, x_id)` : une ligne ne peut pas référencer une
   ligne d'un autre tenant, même si le code se trompe d'identifiant (vérifié).
4. **Points d'entrée avant tenant** : quatre fonctions `SECURITY DEFINER` minimales (bot,
   webhook de paiement, portail, enrôlement) qui ne renvoient que de quoi établir le contexte.
5. **Rôles PostgreSQL** : `mz_migrator` (propriétaire, migrations), `mz_app` (soumis à RLS, sans
   `UPDATE`/`DELETE` sur les journaux), `mz_system` (contourne RLS ; réservé à la publication de
   l'outbox, à la planification et au traitement des webhooks, dans un code minimal et audité).
6. **Réponse 404** pour une ressource d'un autre tenant ou d'un autre revendeur : on ne révèle pas
   son existence.

### 6.2 Rôles et permissions

Les gestionnaires vérifient des **permissions**, jamais des noms de rôles, côté serveur, à chaque
opération. Masquer une commande Telegram n'est qu'un confort d'affichage.

| Permission | owner | manager | seller | reseller | support |
|---|:-:|:-:|:-:|:-:|:-:|
| `org.manage` (paramètres, transfert, abonnement) | ✔ | | | | |
| `members.manage` | ✔ | ◐ | | | |
| `network.read` (routeurs, santé, sessions) | ✔ | ✔ | | | ✔ |
| `network.operate` (actions routeur) | ✔ | ◐ | | | ◐ |
| `network.approve` (valider la connexion d'un routeur) | ✔ | | | | |
| `offers.manage` | ✔ | ✔ | | | |
| `vouchers.generate` (stock) | ✔ | ✔ | | | |
| `vouchers.read_own` / `vouchers.read_any` | ✔/✔ | ✔/✔ | ✔/◐ | ✔/ | |
| `vouchers.revoke` | ✔ | ✔ | | | |
| `sales.record_counter` | ✔ | ✔ | ✔ | | |
| `resellers.manage` (créer, suspendre, limites) | ✔ | ◐ | | | |
| `resellers.wallet.read_any` | ✔ | ✔ | | | |
| `resellers.topup.approve` | ✔ | ◐ | | | |
| `resellers.buy_lot` (sur son propre portefeuille) | | | | ✔ | |
| `ledger.adjust` (double validation au-delà du seuil) | ✔ | | | | |
| `commissions.manage` | ✔ | ◐ | | | |
| `payments.manage` (comptes prestataires) | ✔ | | | | |
| `payments.refund` | ✔ | ◐ | | | |
| `portal.edit` / `portal.publish` | ✔/✔ | ✔/◐ | | | ✔/ |
| `mikhmon.import` | ✔ | | | | ◐ |
| `reports.org` / `reports.own` | ✔/✔ | ✔/✔ | /✔ | /✔ | |

✔ par défaut · ◐ si accordée explicitement (`member_permissions`) · le support n'a jamais accès
aux soldes, aux secrets ni aux codes de tickets. Les portées par zone (`member_hotspot_scopes`)
restreignent en plus manager, vendeur et support.

### 6.3 Confirmation et double validation

- **Confirmation** : toute action sensible crée une `action_confirmation` (récapitulatif, empreinte
  SHA-256 du contenu, expiration 5 min). Le bouton « Confirmer » porte l'identifiant ; le serveur
  vérifie l'auteur, l'expiration et l'empreinte, puis exécute exactement ce qui a été affiché.
- **Double validation** (`approval_requests`) au-delà de seuils paramétrables par organisation :
  ajustement du grand livre, remboursement, rechargement manuel important, publication de portail
  si l'organisation le souhaite. Le demandeur ne peut pas valider sa propre demande (contrainte en
  base). Une organisation à un seul membre habilité reçoit un délai de réflexion à la place.

### 6.4 Journal d'audit

Écrit dans la **même transaction** que l'action. Ajout seul (déclencheur + droits). Contient
l'acteur, le canal, l'action, la ressource et des métadonnées sans secret ni code de ticket.
Une chaîne d'empreintes par organisation (détection de falsification) est prévue en V2.1.

### 6.5 Secrets (DT-08)

- Chiffrement enveloppe AES-256-GCM (`cryptography`) ; clé maîtresse hors base (variable
  d'environnement issue du gestionnaire de secrets de l'hébergeur, plus tard un KMS) ; identifiant
  de version de clé pour la rotation ; données associées = identifiant + organisation + usage.
- Secrets concernés : mot de passe API des routeurs, mot de passe des sauvegardes, identifiants et
  secrets de webhook des prestataires.
- **Jamais stockés** : clé privée WireGuard des routeurs (générée sur le routeur), codes de
  tickets en clair (empreinte HMAC + chiffré), numéro de téléphone en clair (empreinte + 4 derniers
  chiffres).
- **Jamais livrés au routeur** : aucune clé de paiement ni d'administration dans le portail
  (vérifié par le validateur de paquet, §11.2).

### 6.6 Événements et boîte d'envoi (DT-07)

Les effets de bord entre modules passent par `outbox_events`, écrite dans la même transaction que
le changement d'état, puis publiée vers Celery par un relais. Les consommateurs sont idempotents
(clé = identifiant de l'événement). Catalogue des événements :
[05-interfaces-modules.md §3](05-interfaces-modules.md#3-événements).

### 6.7 Idempotence

Trois niveaux : en-tête `Idempotency-Key` sur l'API (`idempotency_records`) ; clé unique par
organisation sur chaque opération financière, chaque lot, chaque vente, chaque opération routeur ;
déduplication des mises à jour Telegram (`update_id`) et des webhooks (`webhook_receipts`).

### 6.8 Argent

Type `Money(amount_minor: int, currency: str)`, aucune arithmétique flottante, devise portée par
l'organisation (XOF, 0 décimale). Les pourcentages sont en points de base ; l'arrondi est fixé
(au franc inférieur, en faveur de l'organisation) et documenté dans les rapports.

### 6.9 Observabilité

Journaux JSON structurés avec `request_id` et `organization_id`, expurgés (codes, mots de passe,
numéros) ; métriques Prometheus (opérations routeur par état, latence des webhooks, échecs de
vérification, écarts de rapprochement) ; Sentry sans données personnelles. Alertes : routeur hors
ligne, file `router` saturée, webhook non traité après 5 min, écart du grand livre (`ledger_balance_drift`
non vide), rapprochement en écart.

## 7. Couche MikroTik

### 7.1 Canal sécurisé (DT-04)

```mermaid
sequenceDiagram
    autonumber
    actor O as Propriétaire
    participant BOT as Bot
    participant API as Plateforme
    participant R as Routeur
    participant HUB as Concentrateur WG
    O->>BOT: /router_add « hAP-centre »
    BOT->>API: crée le routeur (pending_enrollment) + jeton à usage unique (30 min)
    API-->>O: script RouterOS (document protégé contre le transfert)
    O->>R: colle le script dans le terminal
    Note over R: crée l'interface WireGuard (clé privée générée sur place),<br/>le groupe et l'utilisateur API dédiés, un certificat API-SSL,<br/>limite api-ssl à l'adresse du tunnel, désactive api/telnet/ftp/www côté WAN
    R->>API: enrôlement (jeton + clé publique), en HTTPS sortant
    API->>HUB: ajoute le pair (une adresse /32)
    R->>HUB: ouvre le tunnel (keepalive 25 s, traverse le CGNAT)
    API->>R: lecture seule : identité, modèle, version, ressources
    API-->>O: « Routeur hAP-centre (RouterOS 7.x) prêt. Autoriser la connexion ? »
    O->>BOT: Confirmer
    API->>R: rotation immédiate du mot de passe API, épinglage du certificat
    Note over API: status = active, connection_approved_at renseigné
```

- Aucune ouverture de port côté WAN : c'est le routeur qui appelle.
- Le concentrateur interdit tout transit entre pairs (un routeur ne peut joindre que la
  plateforme), et seuls les workers `router` ont une route vers le réseau du tunnel.
- **WireGuard exige RouterOS 7** (R-02). Les routeurs en version 6 devront être mis à jour, ou un
  tunnel alternatif sera étudié (SSTP, OpenVPN) si le pilote l'impose.

### 7.2 Passerelle (port et adaptateurs)

`RouterGateway` (contrat : [05 §1.3](05-interfaces-modules.md#13-passerelle-routeros)) expose des
méthodes typées, jamais de commande brute.

| Adaptateur | Usage |
|---|---|
| `FakeRouterGateway` | Développement et tests : routeur en mémoire fidèle aux règles RouterOS utiles (unicité des noms, profils, sessions, fichiers, répertoire du portail). **Par défaut.** |
| `ApiSslGateway` | Production : protocole API RouterOS sur TLS (port 8729) via `librouteros`, appels bloquants exécutés dans un fil dédié avec délai maximal. Compatible RouterOS 6 (6.43 et suivantes, nouvelle méthode de connexion) et 7. |
| `RestGateway` (plus tard) | RouterOS 7.1+ uniquement, si l'API REST apporte un gain mesuré. |

### 7.3 Opérations typées

Toute modification passe par `router_operations` : état en base, bail détenu par un worker,
battement de cœur, nouvelle tentative avec délai croissant, **une seule modification à la fois par
routeur** (index unique partiel), lectures en parallèle.

```mermaid
stateDiagram-v2
    [*] --> pending_confirmation: action sensible
    [*] --> queued: action courante
    pending_confirmation --> queued: confirmée
    pending_confirmation --> cancelled: refusée / expirée
    queued --> running: bail obtenu
    running --> queued: erreur transitoire (nouvel essai)
    running --> verifying: appliquée
    verifying --> succeeded: état relu conforme
    verifying --> compensating: écart constaté
    running --> compensating: échec en cours d'application
    compensating --> rolled_back: état précédent restauré
    compensating --> failed: restauration impossible (alerte)
    running --> failed: essais épuisés
```

Catalogue initial des actions (extrait ; la liste complète est fermée et versionnée) :

| Action | Modifie | Confirmation | Sauvegarde préalable | Vérification |
|---|:-:|:-:|:-:|---|
| `system.read_info`, `hotspot.read_*` | | | | — |
| `system.backup` (binaire chiffré + export) | ✔ | | | fichiers présents, empreintes |
| `hotspot.profile.upsert` | ✔ | si existant modifié | | relecture du profil |
| `hotspot.user.upsert_many` (≤ 200 par appel) | ✔ | | | relecture par nom |
| `hotspot.user.disable` / `remove` | ✔ | ✔ (manuel) | | relecture |
| `hotspot.active.kick` | ✔ | ✔ (manuel) | | session absente |
| `hotspot.walled_garden.sync` | ✔ | ✔ | ✔ | liste exactement égale à la liste attendue |
| `portal.stage` / `portal.switch` / `portal.rollback` | ✔ | ✔ (switch) | ✔ | §11.4 |
| `scripts.install` (scripts MikroZone versionnés) | ✔ | ✔ | ✔ | empreinte du script |
| `mikhmon.scan` | | | | — |

Chaque action déclare : schéma des paramètres (Pydantic), versions RouterOS prises en charge,
préconditions (santé, version, espace libre), plan (différence avant/après, présenté à la
confirmation), application, vérification, compensation. L'assistant IA éventuel ne peut que
**proposer** une action du catalogue avec ses paramètres : la validation et la confirmation
humaines restent obligatoires.

### 7.4 Sauvegardes

Avant toute action marquée « sauvegarde préalable », et chaque nuit : `/system backup` chiffré
(mot de passe dans `secrets`) et `/export` ; récupération par le tunnel, empreinte SHA-256,
stockage objet chiffré, rétention paramétrable (30 jours par défaut). La restauration complète
reste une opération manuelle assistée (elle redémarre le routeur).

### 7.5 Santé et synchronisation

| Tâche (beat) | Fréquence | Effet |
|---|---|---|
| Santé (ressources, version, horloge) | 1 min | `router_health_snapshots`, `routers.health` |
| Sessions actives | 1 min | `hotspot_sessions`, détection d'activation |
| Comptes Hotspot (compteurs, écarts) | 5 min | `hotspot_users`, `sync_status = drifted` si modifié à la main |
| Expirations calendaires | 1 min | désactivation puis suppression des comptes expirés |
| Sauvegarde | quotidienne | `router_backups` |

Les fréquences sont étalées (gigue) pour ne pas solliciter tous les routeurs à la même seconde.

## 8. Hotspot et tickets

### 8.1 Cycle de vie d'un ticket

```mermaid
stateDiagram-v2
    [*] --> created: lot généré (code chiffré, compte poussé sur le routeur)
    created --> assigned: attribué à un revendeur
    created --> sold: vente au comptoir / en ligne
    assigned --> sold: vente déclarée par le revendeur
    created --> activated: première connexion observée
    assigned --> activated: première connexion (vente non déclarée)
    sold --> activated: première connexion observée
    activated --> expired: durée, temps ou volume épuisé
    created --> revoked: révocation motivée
    assigned --> revoked
    sold --> revoked: remboursement
    activated --> revoked: révocation (sessions coupées)
```

Chaque transition est écrite dans `voucher_events` (traçabilité complète). Les rapports affichent
séparément : créés, attribués, vendus, activés, expirés, révoqués.

### 8.2 Codes

- Générés par un générateur cryptographique, alphabet sans caractères ambigus (pas de `0/O`,
  `1/I/L`). Entropie minimale imposée : **32 bits** (par exemple 8 caractères alphanumériques ou
  10 chiffres) ; un code à 6 chiffres se devine en quelques milliers d'essais sur une zone qui
  compte des centaines de tickets actifs.
- Stockés en empreinte HMAC (recherche, unicité par routeur) et chiffrés (réimpression autorisée).
- Mode par défaut « identifiant = mot de passe » (un seul code à saisir) ; mode « identifiant +
  mot de passe » disponible.

### 8.3 Synchronisation, activation, expiration (DT-05)

- Les comptes sont créés **sur le routeur** (`/ip hotspot user`) par lots, commentés
  `mz:<lot>` : la connexion d'un client ne dépend pas de la plateforme ; la vente par tickets
  pré-générés continue si le lien routeur–plateforme tombe.
- **Limites natives RouterOS** : temps cumulé (`limit-uptime`), volume (`limit-bytes-total`),
  débit (`rate-limit` du profil), appareils simultanés (`shared-users`).
- **Validité calendaire** (« 24 h après la première connexion ») : la plateforme calcule
  `expires_at` à la première connexion observée et retire le compte à l'échéance ; un script
  MikroZone versionné, installé sur le routeur, applique la même règle quand le lien est coupé.
  Le format des dates dans les scripts a changé en RouterOS 7.10 : chaque version du script est
  testée par version prise en charge (R-16).
- **Activation** : première session observée, ou compteur de temps consommé > 0. Elle peut être
  constatée avec retard si le routeur est hors ligne (R-11).

### 8.4 Impression

PDF A4 (planche de tickets), PDF thermique 58 mm et 80 mm (WeasyPrint ou ReportLab), avec logo,
forfait, prix conseillé, code et QR facultatif. Le fichier contient des codes : chiffré au
stockage, durée de vie 24 h, envoyé par Telegram avec `protect_content` (ni transfert ni
enregistrement dans l'application). L'impression ESC/POS directe est reportée.

## 9. Revendeurs et grand livre

### 9.1 Écritures (DT-03)

Double entrée, ajout seul, soldes matérialisés tenus par déclencheur et recalculables. Le
portefeuille de la spécification (`wallet_accounts`) est une **vue** sur les comptes du revendeur.

| Opération (spécification §1.4) | Débit | Crédit |
|---|---|---|
| `topup` rechargement manuel validé | `cash_clearing` | `reseller_wallet` |
| `topup` par Mobile Money vérifié | `provider_clearing` | `reseller_wallet` |
| `reserve` achat de lot | `reseller_wallet` | `reseller_reserved` |
| `capture` lot attribué | `reseller_reserved` | `sales_revenue` |
| `release` lot échoué ou annulé | `reseller_reserved` | `reseller_wallet` |
| `sale` vente en ligne vérifiée | `provider_clearing` | `sales_revenue` |
| `sale` vente au comptoir | `cash_clearing` | `sales_revenue` |
| `sale` vente en dépôt-vente | `reseller_receivable` | `sales_revenue` |
| `commission_accrual` | `commission_expense` | `commission_payable` (ou `reseller_wallet` si l'organisation crédite les commissions en solde utilisable) |
| `commission_reversal`, `refund`, annulation | écriture inverse de l'originale (`reversal`, une seule fois) | |
| `adjustment` (motif obligatoire, double validation au-delà du seuil) | selon le cas / `adjustments` | |

Garanties vérifiées sur PostgreSQL ([schema/tests](schema/tests)) : équilibre, devise unique,
ajout seul, idempotence, une seule annulation par écriture, **aucun découvert même avec deux
achats simultanés**, soldes égaux au recalcul. La ligne de crédit d'un revendeur abaisse le
plancher de son portefeuille (`floor_minor = -plafond`).

### 9.2 Achat d'un lot (saga)

```mermaid
sequenceDiagram
    autonumber
    actor RV as Revendeur
    participant RS as resellers
    participant L as ledger
    participant V as vouchers
    participant OP as opérations routeur
    RV->>RS: /buy_lot J1 × 50 → récapitulatif → Confirmer
    RS->>RS: contrôles : compte actif, zone autorisée, limites, droits d'usage SaaS
    RS->>L: reserve (clé lot:ID:reserve), même transaction que le lot « reserved »
    RS->>V: générer 50 tickets (created)
    V->>OP: hotspot.user.upsert_many
    alt comptes créés et relus sur le routeur
        OP-->>V: synced
        V->>RS: lot prêt
        RS->>L: capture (clé lot:ID:capture)
        RS->>V: attribuer au revendeur (assigned)
        RS-->>RV: lot disponible (PDF)
    else échec définitif ou délai dépassé (24 h)
        OP-->>V: failed
        V->>V: révoquer les tickets, retirer ceux déjà créés
        RS->>L: release (clé lot:ID:release)
        RS-->>RV: achat annulé, solde rétabli
    end
```

Capture et libération s'excluent (contrainte en base). Chaque étape est idempotente : une reprise
après panne termine la saga sans doubler aucune écriture.

### 9.3 Commissions

- **Déclencheur** paramétrable par règle : vente confirmée ou activation (décision §8 de la
  spécification à confirmer au pilote). Jamais à la génération.
- **Règle applicable** : la plus spécifique (revendeur + forfait + zone > … > générale) ; deux
  règles de même portée ne peuvent pas se chevaucher dans le temps (contrainte d'exclusion).
- **Une seule fois** par ticket et par type de bénéficiaire (contrainte unique) ; annulation ou
  remboursement → écriture inverse et commission « reversed ».

### 9.4 Deux modèles commerciaux

| | Prépayé (prix de gros) | Dépôt-vente (commission) |
|---|---|---|
| Paiement du lot | À l'achat, sur le portefeuille | À la vente, reversement périodique |
| Revenu de l'organisation | À la capture du lot | À chaque vente déclarée |
| Rémunération du revendeur | Marge entre prix de gros et prix de détail (+ commission éventuelle) | Commission |
| Risque d'impayé | Nul | Plafonné par `credit_limit_minor` |

Le dépôt-vente correspond à la « vente à crédit » dont l'autorisation reste à décider (§8 de la
spécification) ; il est désactivé par défaut.

## 10. Paiements

### 10.1 Prestataires (DT-09)

Port `PaymentProvider` avec **capacités déclarées** (initiation par USSD poussé, page de paiement,
webhook, interrogation du statut, remboursement total ou partiel). Adaptateurs : `manual`
(ventes et rechargements saisis), `sandbox` (tests et démonstrations), puis un adaptateur par
prestataire retenu après vérification (opérateurs Mobile Money présents au Niger et agrégateurs
régionaux : disponibilité d'une API marchande, environnement de test et conditions à confirmer,
R-06). Chaque organisation encaisse sur **son propre compte marchand** ; la plateforme ne détient
pas les fonds (R-07).

### 10.2 Cycle d'une intention de paiement

```mermaid
stateDiagram-v2
    [*] --> created
    created --> pending: initiée chez le prestataire
    pending --> succeeded: statut confirmé PAR INTERROGATION du prestataire
    pending --> failed
    pending --> expired: délai dépassé sans confirmation
    created --> cancelled
    succeeded --> refund_pending
    refund_pending --> refunded
    refund_pending --> partially_refunded
```

Un webhook, une redirection ou une capture d'écran ne suffisent jamais : ils déclenchent une
**interrogation du statut** côté serveur, et seul ce statut fait passer à `succeeded`
(`verified_by` obligatoire en base).

### 10.3 Achat depuis le portail local

```mermaid
sequenceDiagram
    autonumber
    actor C as Client Wi-Fi
    participant P as Portail (routeur)
    participant CK as API d'achat (walled garden)
    participant PSP as Prestataire
    participant API as Plateforme
    participant R as Routeur (via tunnel)
    C->>P: choisit « Pass 24 h », saisit son numéro
    P->>CK: POST /v1/checkout/ZONE/intents (forfait, numéro, MAC haché, clé d'idempotence)
    CK->>PSP: initiation (USSD poussé ou équivalent)
    CK-->>P: jeton de suivi
    C->>PSP: valide le paiement sur son téléphone
    PSP->>API: webhook signé → boîte de réception (dédupliqué)
    API->>PSP: interrogation du statut (vérification)
    API->>API: succeeded → vente + ticket (une seule transaction, outbox)
    API->>R: hotspot.user.upsert (priorité haute)
    P->>CK: GET /v1/checkout/intents/JETON (toutes les 3 s)
    CK-->>P: prêt + code (une seule lecture, pour l'appareil d'origine)
    P->>R: connexion automatique avec le code (formulaire de login RouterOS)
    R-->>C: accès Internet (page de statut)
```

- *Walled garden* : uniquement l'hôte de l'API d'achat (adresse dédiée, pas de CDN partagé, R-05)
  et, si le prestataire impose une page web, son hôte exact. Vérifié après chaque synchronisation.
- L'API d'achat est la seule surface publique liée au portail : pas de session, pas de donnée
  d'organisation, limitée en débit par MAC et par adresse, ne renvoie le code qu'une fois et à
  l'appareil d'origine. Aucun secret dans le portail : l'identifiant de zone embarqué est public.
- Si le prestataire ou la plateforme est injoignable, le portail l'indique clairement et propose
  l'achat d'un ticket auprès d'un revendeur.

### 10.4 Webhooks

URL `POST /v1/payments/webhooks/{provider}/{public_id}` ; corps limité en taille ; signature
vérifiée selon le prestataire (HMAC, temps constant) ; enregistrement dans `webhook_receipts`
**avant** traitement (unicité `provider_account_id + dedup_key`) ; réponse rapide, traitement par
le worker `payments` ; filtrage par adresse si le prestataire publie ses plages.

### 10.5 Protection contre les doubles paiements

Clé d'idempotence par intention ; unicité de la référence prestataire par compte ; un seul ticket
par intention ; une seule vente confirmée par ticket ; rechargement : une référence externe ne
crédite qu'une fois. Une notification tardive sur une intention expirée déclenche un
rapprochement manuel, jamais un second ticket automatique.

### 10.6 Remboursements et rapprochement

Remboursement selon les capacités du prestataire (sinon `manual_required`), double validation au-
delà du seuil, révocation du ticket, écriture inverse de la vente et de la commission.
Rapprochement quotidien des relevés (si le prestataire les fournit) ou des statuts interrogés :
écarts listés dans `reconciliation_items` et signalés au propriétaire.

## 11. Portail captif local (DT-06)

### 11.1 Paquet

Fichiers servis par le serveur Hotspot du routeur (répertoire désigné par `html-directory` du
profil Hotspot) :

| Fichier | Rôle |
|---|---|
| `login.html` | Connexion par code ; liste des forfaits ; achat en ligne et confirmation (vues de la même page) |
| `alogin.html` | Après connexion réussie (redirection vers la page demandée ou le statut) |
| `status.html` | Temps restant, consommation, déconnexion |
| `logout.html` | Fin de session |
| `error.html` | Erreurs (messages traduits) |
| `redirect.html`, `rlogin.html` | Redirections standard du Hotspot |
| `md5.js` | Connexion CHAP (hachage côté client) — écrit par nous, pas copié |
| `css/`, `img/`, `js/`, `offers.json` | Ressources strictement nécessaires ; forfaits figés à la construction |

Les modèles préservent les variables et conventions RouterOS : `$(link-login-only)`,
`$(link-orig-esc)`, `$(link-logout)`, `$(link-status)`, `$(chap-id)`, `$(chap-challenge)`,
`$(error)`, `$(username)`, `$(mac)`, `$(ip)`, `$(uptime)`, `$(session-time-left)`,
`$(bytes-in-nice)`, `$(bytes-out-nice)`, blocs `$(if …)` / `$(elif …)` / `$(else)` / `$(endif)`,
champs de formulaire `username`, `password`, `dst`, `popup`. La substitution des variables ne
s'applique qu'aux pages servies par le Hotspot : les pages d'achat sont donc des vues de
`login.html`. Ces points sont à confirmer sur le routeur du pilote et chaque version de modèle
est testée sur les versions RouterOS prises en charge.

### 11.2 Construction

Thème (modèle Essential, Premium ou Business + réglages validés) → version figée → rendu
**Jinja2 en bac à sable** avec échappement automatique (textes saisis par l'utilisateur) → paquet
→ validation → aperçu.

Le validateur refuse le paquet si : variable RouterOS obligatoire absente ou altérée, fichier
attendu manquant, taille totale au-delà de la limite du modèle de routeur (R-03), ressource
externe (CDN, police distante), script tiers, motif de secret détecté, image non réencodée, HTML
invalide. Aperçus **mobile et desktop** : rendu avec des valeurs d'exemple pour chaque variable,
capture par navigateur sans interface (Playwright), envoyée dans Telegram.

### 11.3 Publication sûre

```mermaid
sequenceDiagram
    autonumber
    participant W as worker router
    participant R as Routeur
    W->>R: lire modèle, version et espace libre, puis vérifier la compatibilité du paquet
    W->>R: sauvegarde (binaire + export)
    W->>R: /tool fetch du paquet dans un NOUVEAU répertoire versionné (flash/mz/p-BUILD)
    W->>R: vérifier liste des fichiers, tailles et empreintes
    Note over W,R: confirmation du propriétaire (récapitulatif + aperçu)
    W->>R: basculer html-directory du profil Hotspot vers le nouveau répertoire
    W->>R: test : la page de connexion répond et contient les marqueurs attendus
    alt test réussi
        W->>W: déploiement « active », l'ancien devient « superseded » (conservé)
    else échec
        W->>R: rebasculer vers l'ancien répertoire (instantané)
        W->>W: « rolled_back », alerte
    end
```

L'ancien répertoire n'est jamais écrasé : le retour arrière est une simple bascule. Les deux ou
trois dernières versions sont conservées selon l'espace disponible. Le paquet est téléchargé par
le routeur à travers le tunnel, avec une URL signée à usage unique : pas de FTP à ouvrir.

### 11.4 Limites du mode local

Forfaits et prix figés à la construction : toute modification d'offre propose une reconstruction.
Sans Internet, la page d'achat se masque et le portail affiche le message de vente par tickets.
Les comportements des assistants de portail captif d'Android et d'iOS seront documentés pendant le
pilote, avec une URL locale de secours imprimée sur les tickets (R-04).

## 12. Compatibilité Mikhmon (DT-10)

Mikhmon est une application web open source qui gère le Hotspot par l'API RouterOS et conserve
ses données **sur le routeur** (scripts de profil, planificateurs d'expiration, enregistrements
de vente, commentaires des utilisateurs). MikroZone ne réutilise pas son code et ne suppose aucune
API : il lit ces objets par l'API RouterOS.

| Fonction | Comportement |
|---|---|
| Détection | Action en lecture seule `mikhmon.scan` : indices observés (profils dont le script de connexion suit le motif Mikhmon, scripts d'enregistrement des ventes, planificateurs liés aux utilisateurs, commentaires de lots) → verdict `absent` / `possible` / `present` avec preuves |
| Import | Simulation (plan : créer, lier, ignorer, conflit) → confirmation → application. Les profils et utilisateurs importés restent `ownership = mikhmon` ; les ventes historiques deviennent des ventes `import` sans écriture de trésorerie |
| Coexistence | MikroZone ne modifie ni ne supprime jamais un objet qu'il n'a pas créé (`ownership`) ; ses propres objets sont marqués `mz:` ; il n'installe pas ses scripts d'expiration sur un profil Mikhmon |
| Migration assistée | Par profil : reprise d'un profil Mikhmon sous gestion MikroZone, après confirmation, avec sauvegarde |
| Export | CSV des tickets et des ventes ; création optionnelle d'utilisateurs suivant les conventions observées de Mikhmon pour qu'une installation existante les affiche |

Les formats exacts seront relevés sur un routeur de test avec Mikhmon installé ; ces captures
deviennent les jeux d'essai du module (R-13). La licence de Mikhmon sera vérifiée avant toute
réutilisation, même partielle, de ses conventions de fichiers.

## 13. Abonnements SaaS

Offres (`saas_plans`) avec limites : routeurs, zones, revendeurs, tickets par mois, fonctions
(portail Business, paiement en ligne, import Mikhmon). Le service `Entitlements` est appelé avant
toute création concernée. Impayé : `past_due` (rappels) puis `suspended` = lecture seule et plus
de nouvelles opérations ; **les routeurs et les tickets déjà vendus continuent de fonctionner**,
la plateforme ne coupe jamais l'accès des clients finaux. Paiement des abonnements par le module
`payments` avec le compte prestataire de la plateforme.

## 14. Bot Telegram (Aiogram 3, DT-11)

- **Webhook** monté dans l'application FastAPI (`/telegram/webhook/{chemin secret}`, en-tête
  `X-Telegram-Bot-Api-Secret-Token`) ; *polling* en développement seulement.
- **Middlewares**, dans l'ordre : déduplication (`update_id`, Redis) → limitation de débit →
  identification (`iam_memberships_for_telegram`) → choix de l'organisation active (`/org` si
  plusieurs) → `ActorContext` → langue → journalisation.
- Un `Router` Aiogram par module (`bot/routers/resellers.py`, …), qui n'appelle que les services.
  L'état des conversations guidées (FSM) est dans Redis, avec expiration.
- Les données de rappel (`CallbackData`) ne portent que des identifiants ; les droits sont
  revérifiés à chaque clic.
- Parcours sensibles : récapitulatif → `action_confirmation` → bouton « Confirmer » → exécution
  → message de résultat. Codes de tickets et PDF envoyés avec `protect_content`.
- Commandes : celles de la spécification §1.8, plus `/routers`, `/router_add`, `/hotspots`,
  `/offers`, `/vouchers`, `/sell`, `/sessions`, `/portal`, `/payments`, `/mikhmon`, `/plan`
  (détail et droits : [05 §5](05-interfaces-modules.md#5-commandes-telegram)).

## 15. Files Celery

| File | Tâches | Concurrence |
|---|---|---|
| `default` | outbox, notifications Telegram, rapports, expirations en base | moyenne |
| `router` | opérations routeur ; verrou par routeur | élevée en nombre, une modification à la fois par routeur |
| `payments` | initiation, traitement des webhooks, vérification, remboursements, rapprochement | moyenne, délais courts |
| `documents` | PDF, rendu et validation de portail, aperçus | faible (CPU) |

État en PostgreSQL, la file ne transporte que des identifiants ; `acks_late` ; tâche de
récupération des opérations au bail expiré ; beat en une seule instance.

## 16. Stratégie de tests

| Niveau | Contenu | Outil |
|---|---|---|
| Unitaires | Règles pures : calcul de commission, choix de la règle applicable, générateur de codes (entropie, alphabet), rendu des modèles, validateur de paquet, machines d'état | pytest |
| Base de données | Les 46 vérifications de [schema/tests](schema/tests), puis leur équivalent dans les migrations | PostgreSQL réel |
| Intégration | Services + base + Redis ; accès croisés entre organisations et entre revendeurs (chaque route, chaque commande) ; double dépense concurrente par l'API | pytest, PostgreSQL, Redis |
| Routeur | Faux routeur pour toutes les actions ; puis RouterOS CHR (machine virtuelle, licence gratuite à débit limité) pour l'API réelle, la publication du portail et les scripts, par version prise en charge | CHR |
| Bot | Faux serveur Telegram, conversations complètes par rôle | Aiogram + faux serveur |
| Paiements | Tests de contrat par adaptateur (webhook rejoué, signature invalide, notification en double, statut divergent) | enregistrements anonymisés |
| Portail | Rendu des pages avec variables d'exemple, captures mobile/desktop, puis tests manuels sur appareils Android et iOS au pilote | Playwright |

Critères de fusion : ruff, mypy strict, `import-linter`, couverture ≥ 85 % sur `ledger`,
`resellers`, `payments`, `vouchers`.

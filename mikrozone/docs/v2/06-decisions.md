# 06 — Décisions techniques

Format court inspiré des ADR : contexte, décision, alternatives écartées, conséquences. Statut
de toutes les décisions : **proposée** (en attente de validation).

---

### DT-01 — Monolithe modulaire à dépendances vérifiées

- **Contexte** : équipe réduite, trafic initial inconnu, exigence « modules indépendants et
  testables séparément », interdiction des microservices prématurés.
- **Décision** : une base de code, une image, plusieurs processus (API, workers par file, beat).
  Modules à dépendances acycliques ; chaque module possède ses tables ; règles vérifiées par
  `import-linter` en CI.
- **Écartées** : microservices (coût d'exploitation, transactions distribuées pour le grand
  livre) ; monolithe sans frontières (dette rapide, tests couplés).
- **Conséquences** : une transaction suffit pour « vente + écriture + événement » ; un module
  pourra être extrait derrière ses événements si un besoin d'échelle apparaît.

### DT-02 — Isolation multi-tenant en trois barrières

- **Contexte** : isolation stricte exigée ; une seule fuite entre organisations est inacceptable.
- **Décision** : (1) `ActorContext` obligatoire dans tous les services ; (2) clés étrangères
  composites `(organization_id, x_id)` ; (3) Row-Level Security forcée, contexte positionné par
  transaction ; fonctions `SECURITY DEFINER` minimales pour les quatre points d'entrée « avant
  tenant ».
- **Écartées** : un schéma ou une base par organisation (migrations multipliées, rapports
  plateforme difficiles) ; filtrage applicatif seul (une requête oubliée suffit à fuiter).
- **Conséquences** : vérifié sur PostgreSQL (13 contrôles d'isolation et 3 de résolution des points d'entrée). Les tâches transverses utilisent un
  rôle dédié `mz_system`, à garder minimal et audité.

### DT-03 — Grand livre en double entrée, soldes tenus par la base

- **Contexte** : spécification §1.4 (ajout seul, écritures équilibrées, idempotence, pas de solde
  négatif, recalcul possible) et critère « un achat concurrent ne dépense pas deux fois ».
- **Décision** : `ledger_transactions` + `ledger_entries` (débit/crédit, montants positifs) ;
  équilibre vérifié par déclencheur différé ; solde matérialisé mis à jour par déclencheur à chaque
  écriture, avec plancher (`floor_minor`) en contrainte ; écritures insérées dans l'ordre des
  comptes pour éviter les interblocages.
- **Écartées** : solde modifiable directement (interdit par la spécification) ; recalcul à chaque
  lecture (lent, et ne verrouille rien) ; modèle à une seule entrée d'EdTech (ne trace pas
  revenus, commissions et encaissements).
- **Conséquences** : la base refuse seule un découvert, même avec deux achats simultanés
  (vérifié). Le portefeuille devient une vue.

### DT-04 — Accès aux routeurs : tunnel WireGuard sortant et opérations typées

- **Contexte** : ne jamais exposer l'administration RouterOS sur Internet ; routeurs souvent
  derrière un NAT d'opérateur ; aucune commande libre.
- **Décision** : le routeur ouvre un tunnel WireGuard vers un concentrateur ; l'API-SSL n'écoute
  que sur l'adresse du tunnel ; utilisateur et groupe RouterOS dédiés ; seules les tâches de la
  file `router` joignent le tunnel ; chaque modification est une opération du catalogue (schéma,
  préconditions, sauvegarde, vérification, compensation), une seule à la fois par routeur.
- **Écartées** : API exposée avec filtrage d'adresse (exposition résiduelle, adresses
  dynamiques) ; accès par le service cloud du constructeur (dépendance, pas de contrôle fin).
- **Conséquences** : RouterOS 7 requis pour WireGuard (R-02) ; un concentrateur à superviser
  (R-14) ; garde-fous : interrupteur global, validation par routeur, adaptateur factice par défaut.

### DT-05 — Tickets = comptes locaux du routeur ; RADIUS reporté

- **Contexte** : connectivité parfois instable ; la vente par tickets pré-générés doit survivre à
  une coupure du lien routeur–plateforme (spécification §3.5).
- **Décision** : chaque ticket est un compte `/ip hotspot user` créé à l'avance ; limites natives
  (temps, volume, débit) ; validité calendaire appliquée par la plateforme et, hors ligne, par un
  script MikroZone versionné ; activation constatée par lecture des sessions.
- **Écartées** : RADIUS central (activation en temps réel, mais plus aucune connexion possible si
  le lien tombe) ; User Manager de RouterOS 7 (versions hétérogènes, moins de maîtrise).
- **Conséquences** : synchronisation et rapprochement nécessaires (R-10) ; activation et
  commissions « à l'activation » parfois constatées en retard (R-11). RADIUS reste une option
  pour les zones bien connectées.

### DT-06 — Portail : paquet versionné, bascule de répertoire, achat par API étroite

- **Contexte** : portail local uniquement ; publication sûre avec retour arrière ; aucun secret
  dans le portail ; aucun accès avant paiement confirmé.
- **Décision** : le paquet est construit par la plateforme, téléchargé par le routeur dans un
  répertoire **neuf** ; la publication bascule `html-directory` du profil Hotspot ; le retour
  arrière rebascule. L'achat en ligne appelle une API publique étroite autorisée par le *walled
  garden* (hôte dédié) ; le compte Hotspot n'est créé qu'après vérification du paiement.
- **Écartées** : écraser le répertoire en place (fenêtre d'incohérence, retour arrière lent) ;
  portail hébergé sur le domaine SaaS (contraire à la décision validée) ; FTP pour le transfert
  (service à ouvrir).
- **Conséquences** : espace disque du routeur à surveiller (R-03) ; forfaits figés dans le paquet,
  reconstruction proposée à chaque changement d'offre.

### DT-07 — Boîte d'envoi transactionnelle et Celery

- **Contexte** : effets de bord entre modules (ticket après paiement, commission après vente,
  compte routeur après lot) sans perte ni doublon.
- **Décision** : `outbox_events` écrite dans la transaction métier, relayée vers Celery ; état des
  traitements longs en PostgreSQL (bail, essais, récupération), la file ne transporte que des
  identifiants. Reprise du modèle éprouvé dans EdTech.
- **Écartées** : appels directs entre modules après validation (perte si le processus meurt) ;
  bus de messages externe (prématuré).
- **Conséquences** : consommateurs idempotents obligatoires ; un relais à superviser.

### DT-08 — Secrets chiffrés par l'application

- **Contexte** : identifiants API des routeurs, clés des prestataires, mots de passe de
  sauvegarde.
- **Décision** : chiffrement enveloppe AES-256-GCM, clé maîtresse hors base, version de clé pour
  la rotation, données associées liant le chiffré à sa ligne et à son organisation. Clé privée
  WireGuard générée sur le routeur et jamais transmise ; mot de passe API changé dès l'enrôlement
  terminé.
- **Écartées** : chiffrement natif de la base seul (ne protège pas d'un vidage logique) ;
  stockage en clair (interdit).
- **Conséquences** : la perte de la clé maîtresse rend les secrets irrécupérables : sauvegarde de
  la clé séparée et procédure de rotation testée (R-21).

### DT-09 — Paiements : port à capacités, vérification par interrogation, compte de l'organisation

- **Contexte** : plusieurs prestataires possibles au Niger, de qualité inégale ; « une redirection
  ou une capture ne vaut jamais confirmation ».
- **Décision** : port `PaymentProvider` à capacités déclarées ; webhook enregistré puis **vérifié
  par interrogation du statut** ; idempotence à tous les niveaux ; chaque organisation encaisse sur
  son propre compte marchand.
- **Écartées** : faire confiance au webhook seul ; encaisser pour le compte des organisations
  (réglementation des services de paiement, R-07).
- **Conséquences** : un prestataire sans interrogation de statut n'ouvre pas l'activation
  automatique. Premier adaptateur réel choisi au pilote.

### DT-10 — Compatibilité Mikhmon par observation du routeur

- **Contexte** : nombreux exploitants déjà équipés de Mikhmon ; interdiction de copier du code ou
  de supposer une API non documentée.
- **Décision** : lecture seule des objets que Mikhmon laisse sur le routeur ; import en deux temps
  (simulation, confirmation) ; propriété de chaque objet (`mikrozone`, `mikhmon`, `external`) ;
  MikroZone ne touche jamais un objet qu'il n'a pas créé sans migration confirmée.
- **Conséquences** : formats relevés sur un routeur de test et figés en jeux d'essai ; variantes
  selon les versions de Mikhmon (R-13).

### DT-11 — Aiogram 3 en webhook dans le processus API

- **Contexte** : Aiogram 3 imposé ; interface d'administration = Telegram.
- **Décision** : webhook monté dans FastAPI, *polling* en développement ; un routeur Aiogram par
  module, qui n'appelle que les services ; middlewares de déduplication, de débit,
  d'identification et de contexte ; FSM dans Redis ; codes et PDF envoyés avec `protect_content`.
- **Conséquences** : la sécurité de l'administration dépend du compte Telegram du propriétaire
  (R-12) : confirmations, double validation et alertes compensent.

### DT-12 — Modèles de portail sûrs

- **Décision** : Jinja2 en bac à sable avec échappement automatique ; images matricielles
  réencodées (pas de SVG) ; aucune ressource externe ; validateur bloquant ; code de connexion
  CHAP écrit par l'équipe.
- **Conséquences** : un portail ne peut pas embarquer de script injecté par un réglage.

### DT-13 — Hébergement initial sur machine virtuelle

- **Décision** : VPS avec Docker Compose (API, workers, beat, concentrateur WireGuard),
  PostgreSQL et stockage objet managés si disponibles dans la région retenue, sinon sur la VM avec
  sauvegardes externalisées.
- **Écartée** : conteneurs managés de type Render (pas d'UDP entrant ni de `NET_ADMIN`).

### DT-14 — Identifiants et montants

- **Décision** : UUID v7 générés par l'application ; montants en entiers d'unité mineure ;
  pourcentages en points de base ; arrondi documenté.

---

## Décisions métier

### Tranchées par le client (30 novembre 2026)

| # | Question | Décision | Mise en œuvre |
|---|---|---|---|
| Q2 | Vente à crédit autorisée ? | **Oui (« prêt »)** | Ligne de crédit par revendeur, plafond 0 par défaut, fixé par le gestionnaire ; le portefeuille peut descendre jusqu'à −plafond ; un rechargement rembourse la dette (lot 1) |
| Q3 | Commissions créditées en solde utilisable ou versées ? | **Ajoutées au solde**, pour acheter d'autres tickets | Paramètre d'organisation `commission_settlement = wallet` (appliqué au lot 2) |
| Q5 | Seuils de double validation | **Laissé à l'équipe** : 50 000 FCFA, modifiable par organisation | Au-delà du seuil, une seconde personne habilitée valide ; s'il n'y en a pas, l'opération reste confirmée, motivée et tracée (`approval.waived`) (lot 1) |
| Q10 | Identifiants en UUID ou en entiers | **Sans objet** : pas de code existant | UUID v7 (lot 0) |
| — | Ordre des lots | **Bot Telegram juste après le lot 1** | Le bot devient le lot 2 (voir [00-rapport.md §10](00-rapport.md#10-prochaines-étapes)) |

### Choix de l'équipe pour le lot 3 (1er décembre 2026, modifiables)

| Sujet | Choix | Où |
|---|---|---|
| Q1 — déclencheur des commissions | Proposition par défaut appliquée : **vente déclarée** ; règles « à l'activation » possibles, effectives quand les sessions seront lues (lot 5) | `resellers/commissions.py` |
| Zones d'un revendeur | Aucune zone attribuée = toutes les zones ; une liste attribuée restreint | `vouchers/service.py` |
| Prix revendeur | Obligatoire pour vendre un forfait en lot ; grille générale + grille propre à un revendeur, datées | `resellers/prices.py` |
| Codes de tickets | 8 caractères, alphabet de 31 sans ambiguïté (≈ 39,6 bits) ; identifiant = mot de passe | `vouchers/codes.py` |
| Durée d'un forfait | Temps de connexion (`limit-uptime`, appliqué par le routeur) ; validité calendaire au lot 5 | `hotspot/service.py` |
| Échec d'installation d'un lot | 5 essais (30 s → 4 min), puis tickets révoqués et montant rendu | `network/operations.py` |
| Annulation d'une vente déclarée | Refusée si la commission a déjà été dépensée (pas de dette créée implicitement) | `resellers/commissions.py` |

### Encore ouvertes

| # | Question | Proposition par défaut | Impact technique |
|---|---|---|---|
| Q1 | Commission sur vente confirmée ou sur activation ? | Vente confirmée (appliquée au lot 3) ; activation disponible par règle | Événement déclencheur des règles |
| Q4 | Un même compte Telegram peut-il être revendeur dans deux organisations ? | Oui, avec choix de l'organisation active | Middleware `/org` (déjà possible côté données, lot 0) |
| Q6 | Durées de conservation des données de session (MAC, IP) | 6 mois, sous réserve d'avis juridique | Purge planifiée |
| Q7 | Modèle de routeur et version RouterOS du pilote | — | WireGuard, scripts, taille de paquet |
| Q8 | Prestataires Mobile Money accessibles à l'organisation pilote | — | Premier adaptateur réel |
| Q9 | Taille maximale des modèles de portail | Fixée par modèle de routeur après mesure | Validateur |

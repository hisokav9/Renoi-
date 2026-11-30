# 07 — Registre des risques techniques

Probabilité et impact : **F** faible · **M** moyen · **É** élevé. « Lot » = moment où le risque
doit être traité (voir [00-rapport.md §10](00-rapport.md#10-prochaines-étapes)).

## Risques prioritaires

| ID | Risque | P | I | Atténuation | Lot |
|---|---|:-:|:-:|---|:-:|
| R-01 | **Code existant non audité** : les hypothèses H1–H8 se révèlent fausses (identifiants entiers, rôles différents, routeurs déjà joints par adresse publique) | É | É | Audit du code réel avant toute migration ; plan de migrations ajusté ; aucune révision appliquée sans validation | 0 |
| R-02 | **Hétérogénéité RouterOS** : la version 6 n'a pas WireGuard ; l'API, l'export, les scripts et le format des dates diffèrent entre versions | É | É | Inventaire des routeurs cibles ; liste des versions prises en charge ; actions et scripts déclarant leurs versions ; tests par version sur CHR ; mise à jour vers la 7 ou tunnel alternatif étudié si nécessaire | 4 |
| R-05 | **Walled garden trop large** : un hôte autorisé partage ses adresses avec d'autres services (CDN), ouvrant Internet avant paiement | M | É | API d'achat sur une adresse dédiée ; entrées par hôte exact ; synchronisation qui remplace la liste entière et la vérifie ; test automatique « aucun autre site joignable avant connexion » au pilote | 9 |
| R-06 | **Prestataires de paiement** : absence d'API marchande accessible, pas d'environnement de test, webhooks irréguliers, remboursement non pris en charge | É | É | Vérification commerciale et technique avant développement ; port à capacités ; vérification par interrogation ; mode manuel toujours disponible ; adaptateur `sandbox` pour avancer sans prestataire | 9 |
| R-07 | **Réglementation** : encaisser pour le compte des organisations peut relever de la réglementation des services de paiement (BCEAO, zone UEMOA) ; protection des données personnelles au Niger (MAC, IP, numéros) ; facturation des abonnements | M | É | Chaque organisation encaisse sur son propre compte marchand ; minimisation (empreintes) ; durées de conservation paramétrables ; **avis d'un juriste avant l'ouverture du paiement en ligne et du pilote** | 9, 11 |
| R-12 | **Administration par Telegram** : vol ou partage du compte du propriétaire, codes visibles dans l'historique, fuite du jeton du bot | M | É | Confirmations, double validation au-delà des seuils, alertes sur actions sensibles, `protect_content` pour codes et PDF, révocation de session, jeton du bot en secret et jamais journalisé, rotation documentée | 3 |
| R-14 | **Hébergement** : le concentrateur WireGuard est un point unique de défaillance ; les conteneurs managés ne le supportent pas | M | É | VPS dédié, supervision, sauvegarde de la configuration des pairs, procédure de reprise testée ; les routeurs continuent de servir les tickets existants pendant une panne ; second concentrateur quand le nombre de routeurs le justifie | 4 |
| R-22 | **Périmètre** : cinq modules majeurs ; risque de tout commencer et de ne rien finir | É | É | Lots séquentiels avec critères de sortie ; chaque lot livrable et testable seul ; pilote sur un périmètre réduit | tous |

## Autres risques

| ID | Risque | P | I | Atténuation | Lot |
|---|---|:-:|:-:|---|:-:|
| R-03 | Ressources des routeurs : stockage de quelques Mo sur l'entrée de gamme, mémoire, coût CPU du TLS | M | M | Taille maximale du paquet par modèle (mesurée) ; contrôle de l'espace libre avant publication ; deux à trois versions conservées au plus ; images réencodées | 7 |
| R-04 | Détection du portail : assistants captifs d'Android et d'iOS limités (cookies, fenêtres, fermeture automatique), sites HTTPS non redirigés | É | M | Pages sans dépendance externe et légères ; essais sur appareils réels au pilote ; URL locale de secours imprimée sur les tickets ; options DHCP de portail captif à évaluer selon la version RouterOS | 7, 11 |
| R-08 | Connectivité instable, NAT d'opérateur : opérations interrompues, application partielle | É | M | Tunnel initié par le routeur avec keepalive ; opérations idempotentes, relues et vérifiées ; reprise automatique ; état exact affiché au propriétaire | 4 |
| R-09 | Concurrence sur le grand livre : interblocages, contention sur les comptes communs (`sales_revenue` reçoit toutes les ventes d'une organisation) | M | M | Écritures dans l'ordre des comptes ; transactions courtes ; mesure en charge ; si nécessaire, comptes techniques sans solde matérialisé (sans plancher, recalculés à la lecture) | 1 |
| R-10 | Divergence routeur / base : comptes modifiés à la main, Mikhmon actif, restauration d'une sauvegarde | É | M | Propriété des objets, commentaires `mz:`, rapprochement toutes les 5 min, écarts signalés plutôt que corrigés en silence | 5 |
| R-11 | Activation constatée en retard (routeur hors ligne) : commissions « à l'activation » et rapports décalés | M | F | Date d'activation prise sur le routeur et non à la réception ; rapports indiquant la fraîcheur des données | 5 |
| R-13 | Formats Mikhmon variables selon les versions et les variantes | É | M | Détection à indices multiples et verdict gradué ; simulation obligatoire ; captures réelles comme jeux d'essai ; aucune suppression d'objet Mikhmon | 6 |
| R-15 | RLS mal configurée (table oubliée, mauvais rôle de connexion, contexte non positionné) ou coûteuse | F | É | Contrôle automatique en CI (toute table avec `organization_id` a sa politique) ; connexion applicative refusée si le rôle a `BYPASSRLS` ; tests d'accès croisé sur chaque route et commande ; index menés par `organization_id` | 0 |
| R-16 | Horloge des routeurs fausse (pas de NTP), format des dates des scripts changé en RouterOS 7.10 : expirations erronées | M | M | Client NTP configuré à l'enrôlement et vérifié par la santé ; expiration calculée par la plateforme ; scripts testés par version | 5 |
| R-17 | Impression : imprimantes thermiques et pilotes variés | M | F | PDF aux largeurs 58 et 80 mm ; essais avec le matériel des revendeurs du pilote ; ESC/POS plus tard | 2 |
| R-18 | Volume : sessions, santé, interrogation de nombreux routeurs | M | M | Gigue des tâches, limites par routeur, agrégation, partitionnement des sessions, métriques de file | 5 |
| R-19 | Bot existant à réorganiser (webhook, routeurs par module, FSM Redis) sans interrompre les utilisateurs | M | M | Bascule par fonctionnalité, ancien comportement conservé jusqu'au remplacement ; tests de conversation avec faux serveur Telegram | 3 |
| R-20 | Propriété intellectuelle : pages Hotspot par défaut de MikroTik, code et modèles Mikhmon | F | M | Modèles et `md5.js` écrits par l'équipe ; seules les conventions (noms de variables, de champs) sont reprises ; licence de Mikhmon vérifiée | 6, 7 |
| R-21 | Clé maîtresse des secrets perdue ou compromise | F | É | Stockage dans le gestionnaire de secrets de l'hébergeur, copie de secours hors ligne, rotation par version de clé, procédure testée | 0 |
| R-23 | Fraude : ventes fictives déclarées, codes partagés, tickets révoqués revendus, rechargements non encaissés | M | M | Commission à l'activation possible ; révocation qui coupe les sessions ; double validation des rechargements ; rapports d'anomalies (taux d'activation anormal, ventes sans activation) | 2, 3 |
| R-24 | Dépendance aux limites de l'API Bot Telegram (débit par conversation, taille des fichiers) pour les gros lots | F | F | Envoi groupé en PDF, file `default` avec limitation de débit | 3 |

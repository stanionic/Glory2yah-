# KONSTRIKSYON TANP LAN — Documentation technique

Section événementielle intégrée au module **EVÈNMAN** existant (Flask / SQLAlchemy).
Aucun second module EVÈNMAN, aucun second dashboard admin, aucune nouvelle intégration WhatsApp,
aucun lien avec GKach. Toutes les modifications sont additives.

## 1. Accès et navigation

| Élément | Valeur |
|---|---|
| Blueprint public | `konstriksyon` → `/events/konstriksyon-tanp-lan` |
| Blueprint admin | `admin_konstriksyon` → `/admin/events/konstriksyon` |
| Entrée EVÈNMAN | carte KONSTRIKSYON TANP LAN dans `templates/events/index.html` |
| Landing événement | bouton dans `templates/events/landing.html` |
| Panno Administratè | lien rapide dans `templates/admin.html` |
| Enregistrement | `register_blueprints()` dans `app/__init__.py` |

Assets officiels copiés dans :
- `static/images/konstriksyon/facade_officielle.png`
- `static/videos/konstriksyon/megd_video_promotionnelle.mp4`

## 2. Modèles (`app/models/konstriksyon.py`)

Tables additives avec contraintes CHECK :
- `konstriksyon_contributions` — contribution (référence `KONTRIB-XXXXXX`, type, montant/devise, moyen,
  statut, drapeau `is_test`, token de reconnaissance, validateur admin, notes, horodatages).
- `konstriksyon_status_history` — historique des transitions (`submitted`, `confirmed`, `rejected`, ...).
- `konstriksyon_proof_files` — preuves privées (nom UUID, MIME, taille, supplémentaire ou non).
- `konstriksyon_alert_outbox` — file durable d'alertes WhatsApp (déduplication `dedupe_key`,
  statut `pending`/`sent`/`failed`, compteur d'essais max 4, dernière erreur).

Statuts : `PENDING`, `CONFIRMED`, `REJECTED`, `WORK_PENDING`, `WORK_CONFIRMED`.

## 3. Règles métier (`app/services/konstriksyon_service.py`)

### Montants minimums
- HTG : **2500** — USD : **20** — travail : **0 paiement**.
- **Frontend** : attribut `min` (2500 / 20) + blocage silencieux dans le handler `submit`
  (aucun texte « Minimòm », aucun message d'erreur de minimum affiché).
- **Backend** : validation stricte (`< 2500 HTG` ou `< 20 USD` refusé) ; en cas de POST forgé,
  le flash d'erreur backend reste actif.
- HTG et USD ne sont jamais mélangés dans les totaux.

### Moyens de paiement (exclusifs)
| Clé | Libellé | Numéro / identifiant | Bénéficiaire |
|---|---|---|---|
| `moncash` | MonCash | +50948592888 | Stanley Desinat |
| `natcash` | NatCash | +50942882076 | Stanley Desinat |
| `zelle` | Zelle | +1 (954) 676-2093 | Wilmax Claude |
| `wise` | Wise | @stanleyd256 | Stanley Desinat |
| `unibank` | Unibank Gourdes | 272201521280191 | Stanley Desinat |
| `western_union` | Western Union | WhatsApp +50948592888 | Stanley Desinat |
| `cam` | CAM | WhatsApp +50948592888 | Stanley Desinat |
| `moneygram` | MoneyGram | WhatsApp +50948592888 | Stanley Desinat |
| `other_transfer` | Lòt transfè lajan | WhatsApp +50948592888 | Stanley Desinat |

Les méthodes de transfert (`western_union`, `cam`, `moneygram`, `other_transfer`)
sont additives (aucune migration de base de données) : après soumission valide,
l'utilisateur est redirigé vers `https://wa.me/50948592888` avec un message
pré-rempli contenant le moyen choisi, la référence et le montant. Le bouton
d'accès direct dans le héros s'appelle désormais « Transfere Lajan » et pointe
vers ce même contact WhatsApp 48592888.

### Preuves privées
- Formats acceptés : JPG / JPEG / PNG / PDF, contrôle par magic bytes, taille max 8 Mo.
- Stockage hors `static/` (`KONSTRIKSYON_PROOF_DIR`, par défaut `instance/uploads/konstriksyon_proofs`),
  noms UUID. Téléchargement réservé aux admins connectés (`/admin/events/konstriksyon/preuve/<id>`).
- Lien WhatsApp d'envoi de preuve : `https://wa.me/50942882076` avec le texte
  « Bonjou, mwen fè yon kontribisyon pou Konstriksyon Tanp lan. Men prèv peman mwen. »

### Workflow
- Financier : `PENDING` → `CONFIRMED` ou `REJECTED` **uniquement par validation admin humaine**
  (jamais de confirmation automatique). Confirmation atomique et idempotente.
- Travail : `WORK_PENDING` → `WORK_CONFIRMED` (pas de token de reconnaissance financier).
- Nettoyage : seul un dossier marqué `TEST` peut être supprimé (fichier + historique + preuves + outbox).

### Stèle, reconnaissance, compteurs, partage
- Stèle : uniquement les contributions **financières CONFIRMED non-TEST** ; pagination,
  impression, JSON public `/stele.json`, actualisation automatique toutes les 30 s.
- Lien personnel : `/reconnaissance/<token>` — unique, sans connexion, sans données privées
  (ni téléphone, ni montant, ni preuve, ni référence, ni nom de l'admin validateur).
  Message exact : `RECOGNITION_MESSAGE`.
- Compteurs publics : contributeurs financiers confirmés, total HTG, total USD séparés,
  jours de travail accomplis, noms sur la stèle ; PENDING / REJECTED / TEST exclus.
- Partage : WhatsApp, Facebook, Messenger, copier ; compteur via l'endpoint existant
  `POST /events/konstriksyon-tanp-lan/shares` (`EventShare`). Balises Open Graph sur les pages publiques.

### Notifications
- Notifications internes admin via `NotificationHub` (`admin_konstriksyon_submission`,
  `admin_konstriksyon_work`, `admin_konstriksyon_proof`, `admin_konstriksyon_update`).
- WhatsApp : **uniquement** via la chaîne existante `notification_service._send_whatsapp_alert`
  (aucun client HTTP WhatsApp propre au module). Outbox durable avec déduplication, retries max 4.
  Statut `sent` = accepté par le fournisseur (HTTP 2xx), pas une preuve de lecture humaine.
- Fournisseur CallMeBot : les messages longs ou multi-lignes sont normalisés avant l'appel GET
  (`_callmebot_safe_message` : retours ligne aplatis, `|` remplacé par `/`, espaces compactés,
  longueur encodée plafonnée à ~450 caractères avec `...`). Le texte complet reste dans l'outbox
  et le centre de notifications. La réponse HTTP `210` (« Message queued. ») est traitée comme
  acceptée pour CallMeBot (`sent`).

## 4. Configuration WhatsApp (`.env`)

Aucun provider n'est configuré dans le dépôt. Pour activer l'envoi réel, renseigner **un** des :
- `CALLMEBOT_APIKEY`
- `ULTRAMSG_INSTANCE_ID` + `ULTRAMSG_TOKEN`
- `WHATSAPP_CLOUD_TOKEN` + `WHATSAPP_CLOUD_PHONE_ID`
- `WHATSAPP_ALERT_WEBHOOK_URL`

Les notifications restent dans l'outbox (`pending`) et peuvent être relancées depuis le
tableau de bord admin (« Relanse mesaj an atant yo ») ou via `retry_pending_alerts`.

Avec CallMeBot (testé en local via `.env`, non versionné), les alertes admin réelles
(`admin_konstriksyon_*`, organisation d'événement, nouvelle publicité Marketplace)
ont été acceptées (HTTP `210` — « Message queued. ») puis marquées `sent` dans
`konstriksyon_alert_outbox` (`provider=callmebot`).

## 5. Exports admin

- Excel (`.xlsx`) via `openpyxl`, PDF via `reportlab` — dépendances ajoutées à `requirements.txt`.
- Filtres : statut, type, devise, moyen de paiement, dates, recherche (référence / nom).

## 6. Tests

Suite : `tests/test_konstriksyon.py` — 12 tests (pytest).

```
.\.venv\Scripts\python.exe -m pytest tests/test_konstriksyon.py -q
```

Résultat local : **12 passed, 61 warnings in 40.75s**.

## 7. Validation navigateur (environnement de dev local)

Tests effectués dans un navigateur avec un utilisateur de test non-admin créé uniquement
dans la base de développement locale (non versionnée) :
- **KONFERANS** : création de 2 salles, chargement de la page salle sans erreur console.
- **EVENT** : soumission d'une organisation sur `sos-alo-legliz` → notification admin et
  alerte WhatsApp `org_registration` envoyées → organisation confirmée depuis
  `/admin/events/sos-alo-legliz/organizations` (`status=confirmed`).
- **MARKETPLACE** : création d'une publicité → notification admin et alerte WhatsApp `ad_new`
  → publicité approuvée par l'admin (`admin_status=approved`, visible sur `/mache/`), puis
  rejetée via le dialogue de confirmation (`admin_status=rejected`, absente de `/mache/`).
- **KONSTRIKSYON** : parcours public, soumission, preuve privée, lien de reconnaissance,
  stèle, exports admin et file d'alertes vérifiés ; `/admin/alerts` sans alerte en attente
  après décision.

## 8. Test E2E §18

Soumission réelle effectuée dans le navigateur sur la base de dev :
- `TEST CONTRIBUTION` — 2500 HTG — MonCash — description `[TEST] TEST-KONSTRIKSYON-001`
- Référence `KONTRIB-875BC3`, statut `PENDING`, `is_test = 1`.
- Aucune validation admin simulée : **TEST SUSPENDU — EN ATTENTE DE VALIDATION RÉELLE DE L'ADMINISTRATEUR**.

# 📚 KomgaMAJ

Interface web locale pour enrichir, nettoyer et suivre les métadonnées francophones de votre serveur **[Komga](https://komga.org/)** (BD, comics et mangas) **sans jamais modifier ni renommer vos fichiers `.cbz` / `.cbr`**.

Toutes les modifications passent exclusivement par l'API officielle de Komga et sont verrouillées (`*Lock`) afin que les scans ultérieurs de Komga ne les écrasent pas.

---

## 🔍 Ce que fait KomgaMAJ

### 1. Sources interrogées

- **Bedetheque** : source principale pour les BD et comics (séries, albums, rééditions, jaquettes).
- **Manga-News** : source principale pour les bibliothèques Manga, y compris la gestion multi-éditions (*Standard, Deluxe, Double, Perfect, Extreme…*).
- **BnF & BDfugue** : sources de rattrapage automatique des synopsis manquants à partir de l'ISBN-13.

### 2. Métadonnées recherchées et enrichies

| Niveau | Champs complétés / corrigés | Détails |
| :--- | :--- | :--- |
| **Série** | **Éditeur**, **Statut** (`ONGOING` / `ENDED`), **Nombre total de tomes**, **Genres**, **Synopsis** | Normalisation des genres via table de correspondance, détection des séries terminées. |
| **Tomes** | **Titre**, **Auteurs**, **Date de parution**, **ISBN-13**, **Synopsis**, **Numéro / Tri** | Conversion automatique ISBN-10 → ISBN-13 (et recherche dans les rééditions si absent), normalisation des noms/rôles d'auteurs (scénariste, dessinateur, coloriste, traducteur…), préservation des titres français existants sur les mangas. |

### 3. Recalage des numéros de tomes

Si vos fichiers ou métadonnées Komga ont une numérotation décalée (par exemple un hors-série ou un intégral qui décale les tomes suivants, ou un tome numéroté `#5` alors qu'il s'agit du `#1` d'un cycle), KomgaMAJ détecte les écarts (`Décalé -> #X`) et peut **recaler les champs `number` et `numberSort` dans Komga** sans toucher au nom du fichier sur disque.

---

## 🧭 Guide d'utilisation

### Les onglets de l'interface

- **🆕 Nouveautés** : affiche les séries récemment ajoutées ou mises à jour dans Komga (par exemple lorsque vous venez d'importer de nouveaux tomes), triées par date d'activité récente. C'est la vue idéale au quotidien pour enrichir vos derniers ajouts sans scanner toute la médiathèque.
- **🧩 Métadonnées** : liste toutes les séries qui ont encore au moins une donnée manquante (éditeur, genres, synopsis série/tomes, ISBN, auteurs, date) ou un numéro de tome décalé, avec des pastilles colorées pour repérer en un coup d'œil ce qui manque.
- **📦 Tomes manquants** : recense uniquement les séries **terminées (`ENDED`)** dont votre collection est incomplète. KomgaMAJ calcule la liste exacte des numéros absents (ex. `Tomes manquants : 4, 7, 12`) et propose un bouton pour **copier la liste complète** dans le presse-papiers.
- **✓ Vérifiés** : regroupe les séries que vous avez marquées comme traitées (parce qu'aucune fiche web n'existe ou que les champs restants sont introuvables), afin qu'elles ne polluent plus vos listes à enrichir. Une série ressort automatiquement de cet onglet si vous appliquez une modification ou ajoutez de nouveaux tomes.

---

### Les modes de fonctionnement

Le sélecteur en haut de l'interface permet de choisir votre rythme de travail :

- **✋ Manuel** *(par défaut)* : aucun scan en arrière-plan. Vous parcourez vos séries et utilisez **🔍 Aperçu** (simulation sans écriture) puis **✅ Appliquer** à la demande.
- **⚡ Semi-Auto** : un moteur en tâche de fond analyse progressivement les séries incomplètes (hors *Vérifiés*) en utilisant le cache SQLite local pour ne pas surcharger les sites sources.
  - Une barre dédiée affiche la progression en direct (`▶ Lancer`, `⏸ Pause`, `▶ Reprendre`, `🗑 Relancer tout`) et **3 filtres rapides** :
    - **✨ Propositions** : séries prêtes à valider, avec des **cases à cocher** pour choisir précisément quoi appliquer (métadonnées série et/ou chaque tome individuellement).
    - **🎯 Overrides** : séries ambiguës nécessitant votre confirmation avant enrichissement.
    - **— Rien trouvé** : séries sans nouvelle donnée disponible (avec raccourci `✓ Marquer Vérifié`).
  - **Priorité au manuel** : si vous lancez une action manuelle pendant le scan de fond, le worker se met automatiquement en attente pour ne pas vous ralentir.
  - Les propositions sont sauvegardées dans `/data/semi_auto_proposals.json` et conservées après redémarrage.
- **🔒 Auto** : volontairement **verrouillé** pour le moment afin d'éviter toute écriture automatique non vérifiée dans Komga.

---

### 🎯 Override et vérification des liens

Un **Override** permet d'associer manuellement une série Komga à une fiche précise sur **Bedetheque** ou **Manga-News**. C'est utile lorsque :
- la recherche automatique hésite entre plusieurs séries (homonymes, spin-offs, titres japonais/français différents) ;
- vous possédez une édition spéciale de manga (Deluxe, Double, Perfect, Extreme…) qui possède un découpage en tomes différent de l'édition classique.

**Comment vérifier et choisir le bon lien :**
1. En mode **Manuel** (après un clic sur **🔍 Aperçu** si la série n'est pas reconnue) comme en mode **Semi-Auto** (dans le filtre **🎯 Overrides**), KomgaMAJ propose une liste de candidats avec leur score de pertinence.
2. **Cliquez directement sur le lien (`↗`)** : il s'ouvre dans un nouvel onglet pour vous permettre de vérifier visuellement la fiche sur Bedetheque ou Manga-News avant de valider.
3. Si c'est la bonne fiche, cliquez sur **✓ Choisir cet override** (en Semi-Auto, l'analyse de la série se relance immédiatement avec ce lien).
4. Vous pouvez aussi coller directement n'importe quelle URL dans le champ **Override** d'une carte série :
   - Fiche série Bedetheque (`https://www.bedetheque.com/serie-...`) ;
   - Fiche série Manga-News (`https://www.manga-news.com/index.php/serie/...`) ;
   - **Ou lien direct d'une édition Manga-News** (ex. `https://www.manga-news.com/index.php/manga/Hokuto-no-Ken-Deluxe/vol-1`) : KomgaMAJ reconnaît l'édition exacte et remonte automatiquement à la fiche parente pour enrichir tous les tomes correspondants.

---

### 📚 Choix d'éditions visuel (`📚 Éd.`)

Sur chaque tome (et directement dans les propositions Semi-Auto), le bouton **`📚 Éd.`** ouvre un comparateur visuel :

1. KomgaMAJ récupère toutes les éditions disponibles pour ce numéro de tome sur **Bedetheque** (BD/Comics) ou **Manga-News** (Mangas).
2. Il compare visuellement chaque jaquette à la couverture de votre tome Komga et affiche un **pourcentage de ressemblance**, trié de la plus proche à la plus éloignée.
3. Des pastilles indiquent la complétude de chaque édition (`✓ ISBN`, `✓ Date`, `✓ Syn`, `✓ Aut`, `✓ Édit`), accompagnées d'un lien **Voir ↗** pour vérifier la fiche si besoin.
4. Deux actions sont disponibles :
   - **✅ Choisir** : applique immédiatement les métadonnées de cette édition à ce tome précis.
   - **📌 Override série** *(sur Manga-News)* : épingle cette édition comme override de **toute la série** en un clic, pratique pour passer d'un coup l'ensemble d'un manga sur son édition Deluxe / Double / Collector.

---

## 🛡️ Sauvegarde et restauration des métadonnées Komga (recommandé)

KomgaMAJ ne modifie jamais vos fichiers `.cbz` / `.cbr`, mais il met à jour les métadonnées enregistrées dans la base de données SQLite de Komga (`database.sqlite`). Avant une première utilisation massive ou un gros passage en Semi-Auto, faites une sauvegarde.

### 💾 Sauvegarder avant de lancer KomgaMAJ

- **Via l'interface web de Komga** : ouvrez **Paramètres du serveur** → **Gestion du serveur**, téléchargez une sauvegarde de la base (ou vérifiez vos sauvegardes automatiques) et conservez l'archive `.zip`.
- **En ligne de commande (Docker)** :
  ```bash
  docker stop komga
  cp /chemin/vers/komga/config/database.sqlite \
     /chemin/vers/komga/config/database.sqlite.bak_$(date +%Y%m%d_%H%M%S)
  docker start komga
  ```

### ♻️ Restaurer les métadonnées en cas de besoin

1. Arrêtez **Komga** (et mettez KomgaMAJ en pause si un scan Semi-Auto tourne).
2. Déplacez la base actuelle et supprimez les fichiers temporaires `-wal` / `-shm` :
   ```bash
   cd /chemin/vers/komga/config
   mv database.sqlite database.sqlite.avant_restauration
   rm -f database.sqlite-wal database.sqlite-shm
   ```
3. Remettez votre sauvegarde (`database.sqlite` extraite du `.zip` ou votre copie `.bak_*`), puis relancez `docker start komga`.

---

## 🚀 Installation rapide (Docker Compose)

1. Créez un fichier `docker-compose.yml` :

```yaml
services:
  komgamaj:
    image: ghcr.io/thierbug/komgamaj:latest
    container_name: komgamaj
    restart: unless-stopped
    ports:
      - "8580:8580"
    environment:
      - KOMGA_URL=[http://192.168.1.50:25600](http://192.168.1.50:25600)
      # Option 1 (recommandée) : clé API Komga (Mon compte -> Clés API)
      - KOMGA_API_KEY=votre_cle_api_komga
      # Option 2 : sinon utilisez vos identifiants Komga
      # - KOMGA_USER=votre_email@exemple.com
      # - KOMGA_PASSWORD=votre_mot_de_passe
      # Noms de vos bibliothèques Manga (séparés par des virgules)
      - MANGA_LIBRARIES=Mangas,Manga
      - TZ=Europe/Paris
    volumes:
      - ./data:/data
```

2. Lancez le conteneur :

```bash
docker compose up -d
```

3. Ouvrez **`http://votre-ip:8580`** dans votre navigateur.

---

## ⚙️ Variables d'environnement

| Variable | Obligatoire | Description |
| :--- | :---: | :--- |
| `KOMGA_URL` | Oui | URL de votre serveur Komga (ex. `http://192.168.1.50:25600` ou `http://komga:25600` sur le même réseau Docker). |
| `KOMGA_API_KEY` | Oui* | Clé API générée dans Komga (*Mon compte → Clés API*). Recommandé. |
| `KOMGA_USER` / `KOMGA_PASSWORD` | Oui* | Alternative à la clé API (authentification basique). |
| `MANGA_LIBRARIES` | Non | Noms de vos bibliothèques Manga séparés par des virgules (défaut : `Mangas,Manga`). Détermine l'utilisation prioritaire de Manga-News. |
| `KOMGAMAJ_PORT` | Non | Port d'écoute interne (défaut : `8580`). |
| `TZ` | Non | Fuseau horaire (défaut : `Europe/Paris`). |

*\*Renseignez soit `KOMGA_API_KEY`, soit le couple `KOMGA_USER` + `KOMGA_PASSWORD`.*

---

## 💾 Données persistantes (`/data`)

Le volume `/data` conserve automatiquement toute votre configuration locale :

- `web_cache.sqlite` : cache SQLite des requêtes web (évite de re-solliciter les sites déjà consultés) ;
- `series_urls_override.csv` : vos liens manuels Bedetheque / Manga-News ;
- `verified_incomplete.json` : séries marquées comme *Vérifiées* ;
- `semi_auto_proposals.json` & `komgamaj_mode.json` : propositions en attente et mode actif ;
- `history.jsonl` : historique des modifications appliquées.

---

## ⚖️ Usage responsable

KomgaMAJ est destiné à un usage personnel et s'appuie sur un cache SQLite persistant ainsi que des délais de courtoisie afin de ne pas surcharger les sites sources (Bedetheque, Manga-News, BnF, BDfugue). Chaque utilisateur reste responsable de l'utilisation qu'il en fait.

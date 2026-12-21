# KomgaMAJ

Interface web locale pour enrichir les métadonnées francophones de votre serveur **Komga** (BD, comics et mangas) sans jamais modifier ni renommer vos fichiers CBZ/CBR.

## Fonctionnalités

- **Sources francophones** : Bedetheque (BD/Comics), Manga-News (Mangas & éditions spéciales), BnF et BDfugue (rattrapage de synopsis par ISBN-13).
- **Sélecteur d'éditions visuel** : comparaison de la couverture Komga avec les éditions Bedetheque et Manga-News (score de ressemblance, badges de complétude, bouton d'override série).
- **Modes Manuel & Semi-Auto** : analyse en arrière-plan avec propositions persistantes et sélection granulaire par case à cocher.
- **Vues dédiées** : Nouveautés, Métadonnées manquantes, Tomes manquants (séries terminées incomplètes avec liste copiable) et séries Vérifiées.

## Installation rapide (Docker Compose)

```yaml
services:
  komgamaj:
    image: ghcr.io/thierbug/komgamaj:latest
    container_name: komgamaj
    restart: unless-stopped
    ports:
      - "8580:8580"
    environment:
      - KOMGA_URL=http://192.168.1.50:25600
      # Option 1 (recommandée) : clé API Komga (Mon compte -> Clés API)
      - KOMGA_API_KEY=votre_cle_api_komga
      # Option 2 : sinon utilisez vos identifiants Komga
      # - KOMGA_USER=votre_email@exemple.com
      # - KOMGA_PASSWORD=votre_mot_de_passe
      - MANGA_LIBRARIES=Mangas,Manga
      - TZ=Europe/Paris
    volumes:
      - ./data:/data
```

Lancez `docker compose up -d` puis ouvrez `http://votre-ip:8580`.

## Variables d'environnement

- `KOMGA_URL` : URL de votre serveur Komga (ex. `[http://192.168.1.50:25600](http://192.168.1.50:25600)`).
- `KOMGA_API_KEY` : clé API Komga (*Mon compte -> Clés API*) — ou `KOMGA_USER` + `KOMGA_PASSWORD`.
- `MANGA_LIBRARIES` : noms de vos bibliothèques Manga séparés par des virgules (défaut : `Mangas,Manga`).
- `KOMGAMAJ_PORT` : port interne (défaut : `8580`).

## Usage responsable

KomgaMAJ est destiné à un usage personnel et utilise un cache SQLite persistant (`/data/web_cache.sqlite`) avec délais de courtoisie afin de ne pas surcharger les sites sources.

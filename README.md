# Orange Livebox — HA-LOGS L2.17C

Fork maintenu pour l’installation **HA-LOGS** de `smornierHA`.

- **Version candidate du fork :** `2.5.8`
- **Révision fonctionnelle :** `L2.17C-r2`
- **Base upstream :** [`cyr-ius/hass-livebox-component`](https://github.com/cyr-ius/hass-livebox-component) `2.5.6`
- **Dernière version upstream analysée :** [`3.0.2`](https://github.com/cyr-ius/hass-livebox-component/releases/tag/3.0.2)
- **Branche locale maintenue :** `livebox-l2.17c`
- **Domaine Home Assistant conservé :** `livebox`

> [!WARNING]
> Ne pas installer une mise à jour provenant directement du dépôt upstream par-dessus ce fork : elle écraserait les adaptations HA-LOGS. Toute nouvelle version upstream doit d’abord faire l’objet d’une comparaison et d’une fusion sélective.

## Installation avec HACS

Ce dépôt est destiné à être ajouté comme **dépôt personnalisé de type Integration** dans HACS :

```text
https://github.com/smornierHA/hass-livebox-component
```

Télécharger ensuite la release stable **`2.5.7`**, puis redémarrer Home Assistant. Le domaine restant `livebox`, la configuration existante de l’intégration est conservée ; seule l’origine des fichiers suivis par HACS change.

[![Ouvrir ce dépôt dans HACS](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=smornierHA&repository=hass-livebox-component&category=integration)

## Apports HA-LOGS L2.17C

- catalogue canonique par MAC combinant l’inventaire Livebox, les réservations DHCP Home et les réservations DHCP Guest ;
- conservation des identités Home Assistant, y compris pour les clients hors ligne ou visibles uniquement dans DHCP ;
- nom Home Assistant comme source de vérité, avec réalignement contrôlé vers la Livebox ;
- whitelist explicite et distincte des réservations DHCP ;
- création et suppression sécurisées des réservations DHCP Home/Guest ;
- contrôle WAN par équipement uniquement lorsqu’il est réellement supporté ;
- services avec `dry_run`, vérifications de fraîcheur et refus des opérations ambiguës ;
- compteurs et diagnostics bornés pour la console réseau ;
- correctif upstream 2.5.6 limitant les attributs enregistrés par Recorder.

Les détails d’architecture, les règles de fusion et la checklist de validation sont documentés dans [`custom_components/livebox/HA_LOGS_FORK.md`](custom_components/livebox/HA_LOGS_FORK.md).

## Politique des branches

- `master` reste le miroir de l’upstream ;
- `livebox-l2.17c` porte la version HA-LOGS ;
- les releases HACS sont créées depuis la branche HA-LOGS ;
- chaque intégration d’une nouvelle release upstream doit conserver un commit de base identifiable et un delta local auditable.

## Crédit upstream

Le composant d’origine est développé par [`cyr-ius`](https://github.com/cyr-ius). Les fonctionnalités générales de connexion à la Livebox, les plateformes Home Assistant et la bibliothèque `aiosysbus` proviennent du projet upstream.

## Développement et validation

Le dépôt utilise `uv` pour l’environnement de développement :

```bash
uv sync --group dev
uv run pytest -ra
```

La branche HA-LOGS exécute également :

- validation HACS ;
- Hassfest ;
- compilation statique Python et validation des métadonnées ;
- suite de tests upstream.


### Validation de la cible Home Assistant 2026.9.1

La préparation initiale de l'environnement de test et ses résultats sont
documentés dans [la preuve de validation](docs/validation-ha-2026.9.1.md).
Les adaptations de la version candidate et les vérifications à effectuer avant
sa publication figurent dans [le dossier du fork](custom_components/livebox/HA_LOGS_FORK.md).

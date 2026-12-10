# Validation cible Home Assistant 2026.9.1

Date : 2026-09-06T10:33:21Z.
Base examinée : `f5554bba97772244570ee8e0af0a61117e11ce70`, branche maintenue `livebox-l2.17c`.
Arbre Git de référence : `71927212c0708595dba26b767c00f8c5b06931fd`.

**Statut : outillage préparé et tests locaux exécutés ; compatibilité cible non validée.**
Cette préparation ne modifie aucun fichier runtime de l'intégration.

## Pourquoi cette préparation

Le [run 33438188999](https://github.com/smornierHA/hass-livebox-component/actions/runs/33438188999), portant la base ci-dessus, échoue durant `uv sync`, avant pytest. Le verrou contient le harness 0.2.1, Home Assistant 0.16.1 et PyYAML 3.13 ; ce dernier échoue à compiler sous Python 3.14.7.

La mise à niveau cible utilise :

- Python 3.14.6 ;
- Home Assistant 2026.9.1 ;
- pytest-homeassistant-custom-component 0.13.364 ;
- aiosysbus 1.2.4, conformément au manifeste de l'intégration ;
- uv 0.11.33 pour générer et installer le verrou.

Le [harness 0.13.364](https://github.com/MatthewFlamm/pytest-homeassistant-custom-component/releases/tag/0.13.364) déclare explicitement Home Assistant 2026.9.1 dans ses sources. Le verrou est réellement régénéré, puis installé avec `uv sync --locked`. Une assertion des trois versions de paquets précède pytest dans la CI.

Les deux workflows de correction automatique `apply-l217c-ci-fixes*.yml` sont retirés : ils se déclenchaient sur push de la branche maintenue et modifiaient/poussaient directement tests et dépendances. Les corrections sont désormais portées par la PR normale.

## Preuves locales

| Contrôle                               | Résultat                                                                                 |
| -------------------------------------- | ---------------------------------------------------------------------------------------- |
| Sources runtime/tests                  | 44 fichiers récupérés à la base, empreintes de blobs Git vérifiées avant tout ajustement |
| Résolution                             | 166 packages, succès en 21,80 s                                                          |
| Installation verrouillée               | 151 packages, préparation 24,10 s, installation 0,74 s                                   |
| Versions exécutées                     | Python 3.14.6, HA 2026.9.1, harness 0.13.364, aiosysbus 1.2.4                            |
| Diagnostic initial sur sources exactes | Arrêt après 5 échecs : mock async DHCP absent                                            |
| Correction de test isolée              | `async_get_dhcp_staticleases` simulé avec AsyncMock, sans changement runtime             |
| Suite complète                         | **84 collectés : 77 réussis, 7 échecs, 10,71 s**                                         |
| Couverture                             | **56,78 % ; seuil existant de 85 % non atteint**                                         |
| `git diff --check`                     | Réussi                                                                                   |

Commande de suite complète :

```sh
uv run --locked pytest -ra --timeout=15
```

Le temps limite par test sert au diagnostic local. Le workflow garde la suite et la couverture existantes ; aucun `--no-cov`, aucune assertion métier supprimée et aucun seuil abaissé.

## Échecs restant à traiter dans un périmètre dédié

| Test                                                            | Constat                                                        |
| --------------------------------------------------------------- | -------------------------------------------------------------- |
| `test_device_tracker[7]`                                        | Entité attendue absente                                        |
| `test_switch_wan_access[7]`                                     | Entité attendue absente                                        |
| `test_switch_wan_access_override_without_value_disable[7]`      | Entité attendue absente                                        |
| `test_device_tracker_adds_repeaters_before_clients`             | Appel de test avec signature ancienne, argument tracked absent |
| `test_device_tracker_adds_associated_wifi_stats`                | Constructeur de test sans stable_name et normalized_mac        |
| `test_device_tracker_updates_via_device_on_coordinator_refresh` | Même manque dans le constructeur de test                       |
| `test_device_metric_sensors_are_created_for_wifi_clients`       | Double SimpleNamespace sans should_create_client_entity        |

Ces résultats distinguent des défauts de doubles/tests d'entités attendues non trouvées. Ils ne permettent pas de conclure que le runtime est compatible avec HA2026.9.1. Les tests de catalogue, d'identité et de services propres au fork restent à compléter selon les risques ; la seule suite héritée ne couvre pas tout le delta local.

## Actions et limites de livraison

Les actions référencées sont épinglées sur des commits vérifiés le 6 septembre 2026 :

| Action                          | Référence vérifiée     | Commit                                   |
| ------------------------------- | ---------------------- | ---------------------------------------- |
| actions/checkout                | v7                     | 3d3c42e5aac5ba805825da76410c181273ba90b1 |
| actions/setup-python            | v7                     | 5fda3b95a4ea91299a34e894583c3862153e4b97 |
| astral-sh/setup-uv              | v7.6.0 (tag v7 résolu) | 37802adc94f370d6bfd71619e3f0bf239e1f3b78 |
| hacs/action                     | main                   | 1ebf01c408f29afcb6406bd431bc98fd8cbb15aa |
| home-assistant/actions/hassfest | master                 | a7c616ce81ccda50150bf1595786c71b1883fabb |

Les jobs ont des permissions contents:read, une concurrence par PR/branche et une durée maximale. Les actions externes peuvent elles-mêmes charger des composants ; l'épinglage du dépôt action ne prouve pas l'immuabilité de toutes leurs dépendances transitives.

Le checkout par défaut de pull_request vise la combinaison avec la base. Son SHA est affiché avant pytest ; tout changement de base impose de réévaluer cette combinaison. Un résultat sur l'ancien head ne valide pas une nouvelle révision intégrée.

État à cette rédaction :

- préparé : oui ;
- testé localement : oui, **résultat en échec** ;
- validé en CI : non ;
- fusionné : non ;
- publié : non ;
- déployé : non.

La PR doit rester en brouillon tant que les échecs et la couverture n'ont pas un traitement validé. HACS/Hassfest ne remplacent pas les tests applicatifs. Aucun changement HA ou installation upstream n'est requis pour livrer cette seule remise en état de l'outillage.

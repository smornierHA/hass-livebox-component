# HA-LOGS Livebox — fork L2.17C

## Identité

- **Fork local :** HA-LOGS Livebox L2.17C
- **Base upstream intégrée :** `cyr-ius/hass-livebox-component` **2.5.6**
- **Révision locale :** `L2.17C-r1`
- **Version HACS du fork :** `2.5.7`
- **Dépôt publié :** `smornierHA/hass-livebox-component`
- **Branche maintenue :** `livebox-l2.17c`
- **Correctif upstream 2.5.6 fusionné :** Recorder / attributs non enregistrés (`ca5c291`)
- **Outillage de test :** `pyproject.toml` et `uv.lock` repris du commit upstream `ff5e445` pour Python 3.14, sans fusion de code runtime.
- **Politique :** une mise à jour HACS directe depuis le dépôt upstream est interdite, car elle écraserait les adaptations HA-LOGS.

## Responsabilités locales principales

- `catalog.py` : catalogue canonique Livebox par MAC, fusion inventaire + DHCP Home + DHCP Guest.
- `coordinator.py` : collecte, santé des sources, dernier snapshot valide, synthèses réseau et performance de démarrage.
- `device_tracker.py` : miroir de chaque identité canonique, conservation des identités HA et attributs L2.17C.
- `switch.py` : contrôle WAN sécurisé et switches réellement supportés.
- `l217c_services.py` : réconciliation, nommage HA → Livebox, DHCP Home/Guest, whitelist et contrôles réseau.
- `sensor.py` : compteurs bornés et agrégats nécessaires à la console réseau.
- `__init__.py` / `services.yaml` : enregistrement des services HA-LOGS.
- `entity.py` : socle commun et exclusion des attributs volumineux du Recorder.

## Règles de fusion upstream

1. Ne jamais utiliser **Télécharger / Mettre à jour** dans HACS sur le dépôt upstream sans comparaison préalable.
2. Identifier les fichiers modifiés entre la base upstream connue et la nouvelle release.
3. Classer chaque changement : sans conflit, fusion sélective, conflit fonctionnel ou refus.
4. Conserver l’ordre d’autorité des noms : nom explicite HA → nom Livebox exploitable → MAC.
5. Conserver le catalogue canonique : `Devices ∪ DHCP Home ∪ DHCP Guest`.
6. Toute absence servant à une purge doit provenir de trois lectures réussies et fraîches.
7. Ne jamais réintroduire le polling Scheduler global ni créer des switches WAN pour les enregistrements DHCP-only.
8. Après fusion, incrémenter la révision locale et exécuter la checklist ci-dessous.

## Checklist de validation

- Configuration Home Assistant valide.
- Intégration Livebox chargée sans erreur.
- `catalog_count == inventory ∪ static_home ∪ static_guest`.
- `missing_tracker_count == 0` et `reactivate_count == 0`.
- Les seules entrées stale sont les identités explicitement protégées.
- Les trois sources de réconciliation sont fraîches et `ok`.
- Dry-run de réalignement des noms sans modification inattendue.
- Services DHCP Home/Guest et WAN présents.
- Console V3 : Guest stable, menus accessibles, zones/tri, état WAN et QR invités.
- Aucun nouveau warning Recorder lié aux gros attributs Livebox.

## Publication distante

- Le dépôt publié est `smornierHA/hass-livebox-component`.
- `master` reste le miroir de l’upstream et ne doit pas recevoir les adaptations HA-LOGS.
- `livebox-l2.17c` porte la branche locale maintenue.
- La release HACS stable du présent état est `2.5.7` (`L2.17C-r1`).
- Toute évolution upstream doit être comparée à la base connue avant fusion sélective dans la branche locale.

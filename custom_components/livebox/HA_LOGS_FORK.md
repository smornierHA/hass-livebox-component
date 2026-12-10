# HA-LOGS Livebox — fork L2.17C

## Identité

- **Fork local :** HA-LOGS Livebox L2.17C
- **Base upstream intégrée :** `cyr-ius/hass-livebox-component` **2.5.6**
- **Révision candidate :** `L2.17C-r2`
- **Version candidate du fork :** `2.5.8`
- **Dernière version upstream analysée :** `3.0.3` (`f1cc566a1d39a399f84d56a822bd3e313ca6a5e4`)
- **Dépôt publié :** `smornierHA/hass-livebox-component`
- **Branche maintenue :** `livebox-l2.17c`
- **Correctif upstream 2.5.6 fusionné :** Recorder / attributs non enregistrés (`ca5c291`)
- **Outillage de test :** `pyproject.toml` et `uv.lock` repris du commit upstream `ff5e445` pour Python 3.14, sans fusion de code runtime.
- **Politique :** une mise à jour HACS directe depuis le dépôt upstream est interdite, car elle écraserait les adaptations HA-LOGS.

## Correctifs repris de la version amont 3.0.3

- `aiosysbus` 1.2.7, renouvellement de session après une coupure, réauthentification
  après un changement de mot de passe et libération des sessions lors de l'arrêt,
  du déchargement et des vérifications de connexion.
- Rafraîchissement périodique de la topologie des répéteurs et consultation unique
  des réglages DHCP pour les baux dynamiques Home et Guest à chaque cycle.
- État des compteurs de trafic isolé par entité, valeurs optiques indisponibles
  correctement signalées et tension convertie pour le GPON. Les débits d'interface
  utilisent les bits renvoyés par la Livebox, ce qui supprime un facteur 8 erroné.
- Calendrier des appels, anonymisation des diagnostics et ciblage du service
  `remove_call_missed`. Le service accepte aussi bien `call_id` que l'ancien
  champ `callId`.
- Compatibilité de la mise à jour des liens entre clients et répéteurs avec
  `DeviceInfo` dans Home Assistant 2026.12.

## Adaptations HA-LOGS pour Home Assistant 2026.12

- Les nouveaux trackers du catalogue sont activés par défaut. Home Assistant
  a inversé le défaut de `ScannerEntity` en 2026.11. Les désactivations déjà
  enregistrées dans le registre sont préservées.
- Le nom et le rattachement de chaque client sont recherchés dans le registre
  de son entrée Livebox. La résolution par MAC vérifie aussi le propriétaire
  du tracker. Les consultations des registres utilisées par le fork sont
  propres à l'entrée Livebox et leurs identifiants sont conservés.
- `via_device` reste utilisé pour lier les appareils dans le registre.
  Home Assistant prévoit la fin de sa compatibilité en 2027.8.

Le fork conserve son domaine et ses identités d'entités. La nouvelle option WAN
de l'amont repose sur un fonctionnement différent du fork : suppression des
interrupteurs du registre lorsqu'elle est désactivée et interrogation du
planificateur par client lorsqu'elle est active. Le fork conserve ses options
actuelles, son catalogue à trois sources et les lectures WAN à la demande.
Les débits d'interface restent en Mbit/s avec les mêmes identifiants. Le correctif
s'applique aux nouvelles mesures sans réécrire l'historique.

Les jetons de session restent en mémoire. Après un arrêt brutal, le routeur
expire l'ancienne session selon son propre délai.

## Validation du candidat

La suite verrouillée sur Home Assistant 2026.9.1 et `aiosysbus` 1.2.7 passe ses
179 tests. Elle atteint 87,79 % de couverture, pour un seuil CI de 85 %.
Un essai séparé avec Home Assistant 2026.12.1, Python 3.14.10 et une Livebox 7
simulée confirme le démarrage des six plateformes, les 27 trackers avec état,
les trois sources fraîches, la reprise après une coupure, la reconfiguration,
le service des appels manqués et la fermeture de session au déchargement.
La recette sur la Livebox réelle reste à effectuer avant publication stable.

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
- La release installable stable reste `2.5.7` (`L2.17C-r1`) pendant la validation de `2.5.8`.
- Toute évolution upstream doit être comparée à la base connue avant fusion sélective dans la branche locale.

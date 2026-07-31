# Conception du pipeline — DHIS2 → PostgreSQL (HIC)

**Périmètre :** conception orientée production pour ingérer les extractions DHIS2 de la Tâche 1 dans PostgreSQL. Ce document couvre l'orchestration, la gestion des échecs, le schéma, les chargements incrémentaux et une gate de qualité — pas un déploiement Airflow complet.

## 1. Orchestration

**Outil :** Apache Airflow (approche DAG, largement utilisée sur les plateformes de données MoH / HMIS).

| Enjeu | Choix |
|---|---|
| Cadence | Mensuelle, planifiée le jour 3 à 02:00 UTC (`0 2 3 * *`) — laisse le temps aux reports tardifs des formations sanitaires |
| Catchup / backfill | Activé ; `data_interval_start` pilote la partition cible `YYYYMM` |
| Déclenchement manuel | Airflow UI / CLI avec conf `{"period": "202501"}` pour les re-runs |
| Graphe de tâches | `resolve_metadata` → `extract_partition` → `load_staging` → `dq_gate` → `merge_mart` → `publish_metrics` |

L'extraction réutilise la logique de `task1/extract.py` (mapping piloté par config, batches analytics mensuels). Les credentials vivent dans Airflow Connections / Secrets Backend — jamais dans git.

## 2. Gestion des échecs et particularités de la démo

| Mode de défaillance | Stratégie |
|---|---|
| Erreurs API transitoires (429/5xx) | Retries avec backoff exponentiel côté client HTTP ; retries de tâche Airflow (3×, 5 min) |
| Réponse analytics partielle | Soft-fail si le row count chute de >50 % vs baseline glissante ; quarantaine de la partition ; alerte |
| Timeout / payload tronqué | Extraire **un mois par tâche** (unité de travail déjà retenue) ; ne jamais demander un cube multi-années en un seul appel |
| Reset des données démo | Comparer checksum + row count de la partition à l'historique `etl_run_partition`. Effacement global soudain → marquer le run `RESET_SUSPECTED`, geler le merge, notifier l'opérateur, re-seed depuis la dernière archive CSV known-good |
| Erreurs auth / permissions | Échec immédiat (pas de tempête de retries) ; remonter en SLA miss Airflow |

Dead-letter : les partitions en échec partent en object storage (`s3://hic-dlq/dhis2/{run_id}/{period}.json`) avec paramètres de requête et trace d'erreur pour replay.

## 3. Modèle PostgreSQL

Modèle dimensionnel (voir `schema.sql`) :

- **Dimensions :** `dim_org_unit`, `dim_data_element`, `dim_period`
- **Fait :** `fact_dhis2_datavalue` — grain = une valeur par (data element, org unit, period)
- **Audit :** `etl_run`, `etl_run_partition`

Miroir staging : `staging.dhis2_datavalue_raw` (truncate par run ou delete scopé période) accueille le payload CSV avant MERGE.

## 4. Chargements incrémentaux (sans doublons)

Clé naturelle : `(data_element_id, org_unit_id, period_id)`.

1. N'extraire que les périodes ≥ watermark (ou le mois de l'intervalle Airflow).
2. Charger en staging uniquement pour cette période.
3. `INSERT … ON CONFLICT (…) DO UPDATE` (upsert PostgreSQL) vers la table de fait, en rafraîchissant `value`, `source_run_id`, `loaded_at`.
4. Avancer le watermark seulement après succès de la gate DQ + merge.

Rejouer le même mois est **idempotent** : les upserts écrasent les valeurs ; aucun doublon.

SCD optionnel pour les noms d'org unit : mise à jour in-place de `dim_org_unit.name` (Type 1) — suffisamment stable sur la démo ; passer en Type 2 seulement si le MoH exige l'historique des renommages OU.

## 5. Gate de qualité des données (intégrée au pipeline)

Avant promote staging → mart, exécuter des contrôles automatisés (même famille que la Tâche 3) :

1. **Plancher de row count** — lignes de partition ≥ minimum configurable (ex. districts × indicateurs × 0,7).
2. **Complétude** — mois-districts manquants signalés ; échec de gate si le taux de manquants > seuil.
3. **Taux d'outliers** — outliers IQR ; seuils warn vs fail.

Gate en échec : laisser le mart inchangé, poser `etl_run.status = 'DQ_FAILED'`, ouvrir un ticket / alerte Slack. En cas de succès : merge des enregistrements ; métriques exportées pour les panneaux de fraîcheur Superset.

## 6. Aval

Superset se connecte aux vues mart (`vw_indicator_monthly_district`) filtrées par `indicator_key`. Les analystes HIC ne requêtent jamais le staging.

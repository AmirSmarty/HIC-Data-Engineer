# Constats de qualité des données

Les contrôles automatisés ont été exécutés avec `python task3/dq_checks.py` sur l'extraction de la Tâche 1 (`task1/sample_output`, janv.–déc. 2025, niveau district). Sortie machine : `dq_report.json`.

## Problème 1 — Cellules district-période manquantes (complétude temporelle)

**Constat**

| Indicateur | Cellules manquantes | Grille attendue (13 districts × 12 mois) |
|---|---|---|
| `malaria_confirmed_cases` | 9 | 156 |
| `anc_1st_visit` | 8 | 156 |
| `fully_immunised_under_1` | 11 | 156 |
| `opd_attendance` | 8 | 156 |

Les trous se concentrent en **oct.–déc. 2025**. Exemples : Kono / Bonthe / Koinadugu absents en `202510` ; Port Loko / Bonthe / Koinadugu absents en `202512`.

**Cause probable**

Reporting incomplet des formations sanitaires en fin d'année, lag de la table analytics sur la démo partagée, ou districts sans valeurs agrégées soumises pour ces mois (DHIS2 analytics omet les cellules vides plutôt que de renvoyer des zéros).

**Remédiation pour les enregistrements en échec**

1. **Ne pas inventer de zéros** pour les cellules analytics manquantes sans règle métier MoH.
2. Mettre la partition en quarantaine en staging ; marquer `etl_run_partition.status = 'DQ_FAILED'` si le taux de manquants dépasse le seuil (ex. >10 % des cellules attendues).
3. Déclencher une re-extraction ciblée après avancée de `lastAnalyticsTableSuccess` ; si toujours manquant, ouvrir un ticket data-management listant OU + period + indicateur.
4. Les tableaux de bord aval doivent distinguer « non reporté » de « reporté à zéro ».

**Contrôle automatisé :** `check_temporal_completeness` dans `dq_checks.py`.

---

## Problème 2 — Valeurs mensuelles irréalistes / outliers (IQR)

**Constat**

Six séries district × indicateur contenaient des outliers IQR, par exemple :

- `ANC 1st visit` — **Port Loko** `202505` = 3345 (bornes ≈ 942–3190)
- `ANC 1st visit` — **Western Area** `202505` = 6836 (bornes ≈ 2057–5959)
- `ANC 1st visit` — **Bombali** `202505` = 2122
- `ANC 1st visit` — **Kenema** `202505` (dépassement de borne)
- Fully immunised — **Port Loko** (1 mois outlier)

Mai 2025 apparaît comme un mois de pic ANC dans plusieurs districts.

**Cause probable**

Saisonnalité / effets de campagne, rattrapage de saisie par lot, ou vraie hausse. Sur une instance démo, la génération de données synthétiques peut aussi produire des pics nets. Moins probable mais possible : double comptage après refonte de formulaire.

**Remédiation pour les enregistrements en échec**

1. Soft-flag des outliers (`severity=warning`) — **ne pas supprimer** automatiquement du mart.
2. Ajouter une colonne `outlier_flag` ou une table annexe pour les filtres Superset.
3. Si la valeur viole une règle dure (négative, ou >N× max historique), quarantainer ce grain et demander confirmation à l'officier M&E du district.
4. Après confirmation : accepter (lever le flag), corriger via saisie DHIS2 + re-extraction, ou exclure des publications d'indicateurs officiels.

**Contrôle automatisé :** `check_unrealistic_values` dans `dq_checks.py`.

---

## Problème 3 — Silence de reporting (non-reporting consécutif)

**Constat**

Le district **Kono** a eu **≥2 mois consécutifs** (`202510`–`202511`) **sans aucune ligne** pour les quatre indicateurs — silence total de reporting au grain district sur cette fenêtre. D'autres districts présentent des trous intermittents d'un mois (capturés au Problème 1) mais pas un silence multi-mois complet.

**Cause probable**

Interruption de reporting à l'échelle du district (connectivité, supervision, ou reset démo touchant un sous-ensemble d'org units). Peut aussi refléter des analytics non encore rafraîchies pour ces OU.

**Remédiation pour les enregistrements en échec**

1. Traiter le silence consécutif comme une alerte de **sévérité plus élevée** qu'une cellule manquante isolée.
2. Conserver les dernières valeurs known-good pour la continuité opérationnelle, mais les étiqueter comme périmées (`as_of_period`).
3. Bloquer la publication de totaux nationaux qui omettent silencieusement le district sans note de couverture.
4. Escalader au focal point HMIS ; re-extraire après confirmation que les données ont été saisies et que les analytics ont été reconstruites.

**Contrôle automatisé :** `check_reporting_silence` dans `dq_checks.py`.

---

## Intégration pipeline

```bash
python task3/dq_checks.py --fail-on-findings
```

Code de sortie `1` dès qu'un contrôle a des findings — adapté comme tâche Airflow `dq_gate` avant `merge_mart` (voir `task2/pipeline_design.md`). Les seuils pourront être resserrés plus tard (ex. échouer seulement sur `severity=error` ou missingness > X %).

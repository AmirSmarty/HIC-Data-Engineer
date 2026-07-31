# Test technique HIC — Data Engineer

Devoir à réaliser à domicile pour le poste **Data Engineer — Centre d'Intelligence Sanitaire (HIC)**.

Dépôt public : https://github.com/AmirSmarty/HIC-Data-Engineer

## Aperçu

Cette soumission couvre les trois tâches du sujet, sur l'instance de démonstration publique DHIS2 (Sierra Leone) :

| Tâche | Livrables |
|---|---|
| 1 — Extraction | `task1/extract.py`, `task1/sample_output/` (12 mois de CSV) |
| 2 — Conception du pipeline | `task2/pipeline_design.md`, `task2/schema.sql` |
| 3 — Qualité des données | `task3/dq_checks.py`, `task3/dq_findings.md` |

Éléments d'ingénierie complémentaires : `config/indicators.yaml`, `tests/`, `.env.example`.

## Structure du dépôt

```
README.md
requirements.txt
.env.example
config/indicators.yaml
task1/
  extract.py
  sample_output/YYYY/MM/data_values.csv
task2/
  pipeline_design.md
  schema.sql
task3/
  dq_checks.py
  dq_findings.md
  dq_report.json          # généré par dq_checks.py
tests/
  test_extract_and_dq.py
```

## Prérequis

- Python 3.10+ (testé avec 3.14)
- Accès réseau à `https://play.im.dhis2.org/dev`

## Installation (environnement vierge)

```bash
git clone https://github.com/AmirSmarty/HIC-Data-Engineer.git
cd HIC-Data-Engineer

python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt

cp .env.example .env               # identifiants démo préremplis
```

Identifiants par défaut (sujet d'examen) :

- URL : `https://play.im.dhis2.org/dev`
- Username : `admin`
- Password : `district`

## Tâche 1 — Exécuter l'extraction

```bash
python task1/extract.py --start 2025-01 --end 2025-12
```

Sortie : CSV partitionnés sous `task1/sample_output/2025/01/data_values.csv` … `2025/12/`.

Colonnes : `period`, `org_unit_id`, `org_unit_name`, `data_element_id`, `data_element_name`, `indicator_key`, `value`, `extracted_at`.

### Choix de la période (section 4 vs Annexe A)

La section 4 mentionne janv. 2023 – déc. 2024 ; **l'Annexe A spécifie janv. 2025 – déc. 2025**. Sur cette instance démo, les analytics des indicateurs cibles n'ont **aucune couverture au niveau district pour 2023–2024** (vérifié via `/api/analytics`). Cette soumission extrait donc **2025**, conformément à l'Annexe A.

### Mapping des indicateurs

| Indicateur du sujet | Source résolue | Notes |
|---|---|---|
| Malaria Confirmed Cases | `Rapid diagnostic test for Malaria positive` (`wZwzzRnr9N4`) | Les data elements exacts `Malaria confirmed *` existent mais renvoient **0** ligne analytics district pour 2025 |
| ANC 1st Visit | `ANC 1st visit` (`fbfJHSPpUQD`) | Correspondance exacte |
| Fully Immunised Under 1 | `Fully Immunized child` (`UOlfIjgN8X6`) | Orthographe US sur la démo |
| OPD Attendance | Somme des DE du groupe Morbidity dont le nom se termine par `new` | Aucun DE `OPD Attendance` sur la démo |

Le mapping est externalisé dans `config/indicators.yaml` et journalisé à l'exécution.

## Tâche 2 — Conception du pipeline

Voir [`task2/pipeline_design.md`](task2/pipeline_design.md) (orchestration Airflow, modes de défaillance, upserts incrémentaux, gate DQ) et [`task2/schema.sql`](task2/schema.sql) (modèle dimensionnel PostgreSQL + staging + audit).

## Tâche 3 — Qualité des données

```bash
python task3/dq_checks.py
python task3/dq_checks.py --fail-on-findings   # exit non nul pour les gates pipeline
```

Narratif des constats : [`task3/dq_findings.md`](task3/dq_findings.md).

## Tests

```bash
pytest -q
```

Les tests couvrent les helpers de période, le filtrage morbidité, le parsing analytics (y compris le proxy OPD en somme), l'écriture atomique des CSV et les trois contrôles DQ — **sans** appeler l'API DHIS2 live.

## Choix de conception (notes d'ingénierie)

- **Batches API mensuels** — un jeu d'appels analytics par `YYYYMM` pour limiter la taille des payloads et permettre le retry au niveau partition.
- **Écriture CSV atomique** — fichier temporaire + `os.replace` pour éviter les partitions à moitié écrites en cas d'échec.
- **Retries avec backoff** — HTTP 429/5xx gérés dans `DHIS2Client`.
- **Config plutôt que hardcoding** — IDs d'indicateurs, mode d'agrégation et périodes par défaut dans le YAML.

## Limitations connues

- Les données de la démo publique peuvent être réinitialisées ; les CSV d'exemple sont un snapshot ponctuel.
- Malaria et OPD utilisent des **proxies documentés**, car les libellés exacts de l'Annexe A sont absents ou vides au grain analytics district.
- Le proxy OPD somme les cas morbidité `new` — approximation de charge, pas une définition officielle MoH d'OPD Attendance.
- Le niveau d'unité d'organisation est fixé à District (**level 2**) dans la hiérarchie Sierra Leone.

## Divulgation d'assistance IA

Des outils d'IA ont servi à accélérer le scaffolding, l'exploration API, la rédaction documentaire et la génération de tests. Les décisions de mapping d'indicateurs, l'interprétation DQ et les choix de conception du pipeline ont été validés contre les réponses live de l'API DHIS2 démo, et sont documentés ci-dessus pour transparence.

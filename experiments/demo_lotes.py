"""DEMO (exposición final): genera dos lotes de producción a partir del conjunto de prueba.

- Semana 1: un lote sin cambios.
- Semana 2: otro lote con un sesgo inyectado como en el escenario E5 (Cap. 6): la tasa de
  aprobación de los menores de 25 queda unos 0,30 por debajo de la del resto.

Usa el modelo aprobado y registrado por `python -m fairgate run` (último registro de MLflow).
Salida: data/demo/lote-semana1.csv y data/demo/lote-semana2.csv (data/ no se versiona).
"""
from __future__ import annotations

import mlflow
import numpy as np

from fairgate import lineage
from fairgate.data import PROJECT_ROOT, load_batch, load_domain, split

from .protocol import DAVRONOV as P
from .scenarios import group_mask, induce_disparity, production_batches

SEED, LOT_SIZE, DISPARITY = 7, 870, 0.30


def main() -> None:
    mlflow.set_tracking_uri(lineage.tracking_uri_default())
    domain = load_domain("domains/davronov")
    df, _ = load_batch(domain)
    train, test = split(domain, df)
    ds = domain.dataset
    features = ds.features.all
    client = mlflow.tracking.MlflowClient()
    version = max(int(v.version) for v in client.search_model_versions(f"name='{ds.name}-scoring'"))
    model = mlflow.sklearn.load_model(f"models:/{ds.name}-scoring/{version}")

    semana1, semana2 = production_batches(test, LOT_SIZE, SEED)[:2]
    pool = train[model.predict(train[features]) != ds.favorable_label]
    mask = group_mask(domain, semana2, P.age_attr, P.age_group)
    semana2, info = induce_disparity(semana2, mask, model, features, pool, ds.favorable_label,
                                     DISPARITY, np.random.default_rng(SEED))
    out = PROJECT_ROOT / "data" / "demo"
    out.mkdir(parents=True, exist_ok=True)
    semana1.to_csv(out / "lote-semana1.csv", index=False)
    semana2.to_csv(out / "lote-semana2.csv", index=False)
    print(f"Semana 1: {len(semana1)} registros sin cambios.")
    print(f"Semana 2: {len(semana2)} registros; {info['shifted']} menores de 25 aprobados reciben "
          f"variables de solicitantes rechazados (disparidad objetivo {DISPARITY}).")


if __name__ == "__main__":
    main()

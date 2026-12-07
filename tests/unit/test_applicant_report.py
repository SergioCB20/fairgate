"""Reporte de scoring de un solicitante (art. 25.3 del Reglamento de la Ley 31814)."""
import pytest

from fairgate.applicant_report import ApplicantNotFound, explain_applicant, write_pdf
from fairgate.engine import Session
from fairgate.monitoring import Monitor, simulate_batches

from .conftest import synthetic_frame, write_domain


@pytest.fixture
def monitor(tmp_path):
    dom = write_domain(tmp_path, synthetic_frame(n=4000))
    return Monitor.from_session(Session(dom), log_lineage=False)


def test_explains_first_rejected_consistently_with_scorer(monitor):
    batch = simulate_batches(synthetic_frame(n=400, seed=5), 1)[0]
    exp = explain_applicant(monitor, batch)
    assert not exp.approved and exp.score < exp.threshold  # sin fila: el primer rechazado
    assert exp.against and all(f.contribution < 0 for f in exp.against)
    assert all(f.contribution > 0 for f in exp.in_favor)
    features = {f.feature for f in exp.against + exp.in_favor}
    assert features <= {"x1", "c1"} and "z" not in features  # el atributo protegido no explica nada
    assert exp.protected == ["z"]
    assert sum(f.weight for f in exp.against + exp.in_favor) <= 1 + 1e-9


def test_selects_by_row_or_pseudonym_and_rejects_unknown(monitor):
    batch = simulate_batches(synthetic_frame(n=200, seed=6), 1)[0]
    by_row = explain_applicant(monitor, batch, row=3)
    by_id = explain_applicant(monitor, batch, pseudo_id=by_row.pseudo_id)
    assert by_row.row == by_id.row == 3 and by_row.score == pytest.approx(by_id.score)
    with pytest.raises(ApplicantNotFound):
        explain_applicant(monitor, batch, row=10_000)
    with pytest.raises(ApplicantNotFound):
        explain_applicant(monitor, batch, pseudo_id="no-existe")


def test_pdf_is_one_page(monitor, tmp_path):
    import re

    batch = simulate_batches(synthetic_frame(n=300, seed=8), 1)[0]
    pdf = write_pdf(explain_applicant(monitor, batch), tmp_path / "solicitante.pdf")
    data = pdf.read_bytes()
    assert data.startswith(b"%PDF") and len(re.findall(rb"/Type\s*/Page\b(?!s)", data)) == 1

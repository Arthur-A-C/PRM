"""Regressão da seção 7 sobre os QUATRO arquivos reais, análise integral (sem amostra). Leva ~2 minutos.

Os arquivos ficam fora do Git: defina PRM_CMP_ENTRADA com a pasta que os contém para executar
(ex.: PRM_CMP_ENTRADA=C:/Users/PW/Documents/PRM-catalogos-dev/entrada pytest tests/test_catalog_comparison_real.py).
"""
import os
from pathlib import Path

import pytest

from app.services.catalog_comparison import pipeline, validation

ENTRADA = os.environ.get("PRM_CMP_ENTRADA", "")
pytestmark = pytest.mark.skipif(not ENTRADA or not Path(ENTRADA).is_dir(), reason="PRM_CMP_ENTRADA não definido (arquivos reais fora do Git)")


@pytest.fixture(scope="module")
def analysis():
    return pipeline.analyze(ENTRADA, log=lambda *_: None)


def test_all_four_sources_read_and_reconciled(analysis):
    assert analysis.missing_sources == []
    counts = {code: (r.read, len(r.variants), len(r.rejections)) for code, r in analysis.results.items()}
    assert counts == {"portwell": (1026, 1026, 0), "choice": (2750, 2750, 0), "eco": (7945, 7945, 0), "dimensional": (77965, 77965, 0)}


def test_every_family_has_a_profile_or_is_pending(analysis):
    families = {i.family for i in analysis.items.values() if i.family}
    assert families <= set(analysis.profiles["perfis"])
    assert all(p["status"] in {"proposta", "pendente", "homologado"} for p in analysis.profiles["perfis"].values())


@pytest.mark.parametrize("index", range(15))
def test_section_7_case(analysis, index):
    checks = validation.check(analysis)
    assert len(checks) == 15
    case = checks[index]
    assert case["confere"], case

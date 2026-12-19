"""Testes da pré-validação (exigem as calculadoras rodando)."""
from pathlib import Path

import pytest

from validador_nfe import Calculadora
from validador_nfe.prevalidacao import Config, PreValidador

FIX = Path(__file__).parent / "fixtures"
NOTA_2023 = FIX / "nfe_2023_ar_condicionado.xml"
NOTA_2027 = FIX / "nfe_2027_com_ibscbs_erros.xml"


@pytest.fixture(scope="module")
def calc():
    c = Calculadora()
    try:
        c.versao()
    except Exception:
        pytest.skip("calculadoras não estão rodando")
    yield c
    c.close()


def codigos(rel):
    return [(a.item, a.codigo) for a in rel.achados if a.severidade == "ERRO"]


def test_nota_anterior_a_reforma_passa(calc):
    rel = PreValidador(calc).validar(NOTA_2023)
    assert rel.aprovada
    assert [a.codigo for a in rel.achados] == ["PV-003"]


def test_2027_sem_grupo_ibscbs_reprova(calc):
    rel = PreValidador(calc, Config(data_referencia="2027-03-10")).validar(NOTA_2023)
    assert codigos(rel) == [(1, "PV-010"), (2, "PV-010")]


def test_sugere_preenchimento_com_calculo_oficial(calc):
    cfg = Config(data_referencia="2027-03-10", classificacao_por_ncm={"*": ("000", "000001")})
    rel = PreValidador(calc, cfg).validar(NOTA_2023)
    assert rel.sugestao[1]["vBC"] == "2117.68"      # vProd + frete - ICMS (PIS/COFINS saem em 2027)
    assert rel.sugestao[1]["vCBS"] == "186.36"
    assert "<IBSCBS>" in rel.xml_grupo_sugerido


def test_cclasstrib_incompativel_com_ncm(calc):
    cfg = Config(data_referencia="2027-03-10", classificacao_por_ncm={"*": ("200", "200003")})
    rel = PreValidador(calc, cfg).validar(NOTA_2023)
    assert (1, "PV-012") in codigos(rel)


def test_detecta_valor_e_total_divergentes(calc):
    rel = PreValidador(calc).validar(NOTA_2027)
    assert sorted(codigos(rel)) == [(0, "PV-031"), (2, "PV-020")]
    assert any(a.codigo == "PV-001" and a.severidade == "INFO" for a in rel.achados)  # sem assinatura


def test_simples_sem_cativsn(calc):
    xml = NOTA_2027.read_text(encoding="utf-8").replace("<CRT>3</CRT>", "<CRT>1</CRT>")
    rel = PreValidador(calc, Config(aliquotas_sn=("0.10", "2.50"))).validar(xml)
    assert rel.regime == "Simples Nacional"
    assert (1, "PV-040") in codigos(rel)

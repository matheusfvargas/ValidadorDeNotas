"""Testes de integração: exigem as duas calculadoras rodando (scripts/setup_calculadoras.sh --run)."""
import httpx
import pytest

from validador_nfe import Calculadora

DATA = "2027-01-01"
ALIQ = {"cbs": 8.8, "ibsEstadual": 0.05, "ibsMunicipal": 0.05}


@pytest.fixture(scope="module")
def calc():
    c = Calculadora()
    try:
        c.versao()
    except (httpx.HTTPError, Exception):
        pytest.skip("calculadoras não estão rodando")
    yield c
    c.close()


def test_versao(calc):
    v = calc.versao()
    assert v["regime_geral"]["ambiente"] == "offline"
    assert v["simples_nacional"]["versaoDb"]


def test_observabilidade_separa_itens_validos_e_com_erro(calc):
    op = {"id": "t", "versao": "1.0.0", "dhFatoGerador": "2027-03-10T10:00:00-03:00", "municipio": 4314902,
          "uf": "RS", "itens": [
              {"numero": 1, "ncm": "84151011", "cst": "000", "cClassTrib": "000001", "baseCalculo": 1000.0,
               "aliquotasNominais": ALIQ},
              {"numero": 2, "ncm": "02013000", "cst": "200", "cClassTrib": "200035", "baseCalculo": 80.0,
               "aliquotasNominais": ALIQ}]}
    r = calc.calcular_regime_geral(op)
    assert r.itens[0].ok
    assert not r.itens[1].ok
    assert [e.codigo for e in r.erros] == ["REG-011"]
    assert r.itens[0].tributos["IBSCBS"]["gIBSCBS"]["gCBS"]["vCBS"] == "88.00"


def test_ncm_aplicavel(calc):
    assert calc.ncm_aplicavel("000001", "84151011", DATA) is True
    assert calc.ncm_aplicavel("200035", "02013000", DATA) is False


def test_tabelas(calc):
    assert len(calc.classificacoes_tributarias(DATA)) > 100
    assert {a["codigo"] for a in calc.atividades_simples(DATA)} >= {"01", "90"}
    assert calc.classificacao("999999", DATA) is None


def test_simples_exige_aliquotas_efetivas(calc):
    op = {"id": "s", "versao": "2.0.0", "data": "2027-03-15", "tpDoc": "55", "CRT": "1",
          "itens": [{"numero": 1, "cAtivSN": "01", "cClassTrib": "000001", "ncm": "84151011",
                     "baseCalculo": "1000.00"}]}
    codigos = {e.codigo for e in calc.calcular_simples(op).erros}
    assert {"VSN-004", "VSN-006"} <= codigos


def test_descrever_erro(calc):
    assert calc.descrever_erro("REG-011")["titulo"] == "NCM não vinculada"

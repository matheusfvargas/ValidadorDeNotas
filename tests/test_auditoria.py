"""Auditoria de cadastro (exige a calculadora do regime geral rodando)."""
from pathlib import Path

import pytest

from validador_nfe import Calculadora
from validador_nfe.auditoria import AuditorCadastro, Produto, carregar, ler_planilha
from validador_nfe.fontes_gtin import InfoGTIN

FIX = Path(__file__).parent / "fixtures"
DATA = "2027-01-01"


@pytest.fixture(scope="module")
def auditor():
    c = Calculadora()
    try:
        c.versao()
    except Exception:
        pytest.skip("calculadoras não estão rodando")
    yield AuditorCadastro(c, data_referencia=DATA)
    c.close()


def erros(r):
    return [a.codigo for a in r.achados if a.severidade == "ERRO"]


def todos(r):
    return [a.codigo for a in r.achados]


def test_le_planilha_e_lista_de_gtins(tmp_path):
    ps = ler_planilha(FIX / "catalogo_exemplo.csv")
    assert [p.codigo for p in ps] == ["1", "2", "3", "4", "5", "6"]
    assert ps[0].ncm == "10063021" and ps[0].cclass_trib == "000001"
    lista = tmp_path / "gtins.csv"
    lista.write_text("7896006744115\n7899466435883\n")
    assert [p.gtin for p in ler_planilha(lista)] == ["7896006744115", "7899466435883"]


def test_xml_vira_cadastro_sem_falso_conflito():
    ps = carregar(sorted(FIX.glob("*.xml")))
    assert {p.codigo for p in ps} == {"131044", "131045"}
    p = next(p for p in ps if p.codigo == "131044")
    assert (p.gtin, p.ncm, p.cst, p.cclass_trib) == ("7899466435883", "84151011", "000", "000001")


def test_classificacoes_com_anexo(auditor):
    com_anexo = auditor.classificacoes_com_anexo
    assert "200003" in com_anexo and "000001" not in com_anexo


def test_arroz_com_tributacao_integral_avisa_beneficio(auditor):
    r = auditor.auditar_produto(Produto("1", "ARROZ", None, "10063021", "000", "000001"))
    assert r.sugestao == ("200", "200003") and r.precisa_confirmar
    assert "AC-023" in todos(r) and r.ok


def test_ncm_fora_do_anexo(auditor):
    r = auditor.auditar_produto(Produto("4", "AR SPLIT", None, "84151011", "200", "200003"))
    assert erros(r) == ["AC-022"]
    assert r.sugestao == ("000", "000001") and not r.precisa_confirmar


def test_cst_incompativel_e_classificacao_inexistente(auditor):
    assert erros(auditor.auditar_produto(Produto("x", None, None, "84151011", "200", "000001"))) == ["AC-024"]
    assert erros(auditor.auditar_produto(Produto("y", None, None, "84151011", "000", "999999"))) == ["AC-021"]


def test_sem_classificacao_e_gtin_invalido(auditor):
    r = auditor.auditar_produto(Produto("6", None, "7899466435884", None))
    assert erros(r) == ["AC-001", "AC-010", "AC-020"]


def test_imposto_seletivo_e_medicamento(auditor):
    r = auditor.auditar_produto(Produto("2", "CERVEJA", None, "22030000", "000", "000001"))
    assert r.imposto_seletivo and "AC-030" in todos(r)
    m = auditor.auditar_produto(Produto("5", "REMEDIO", None, "30049099"))
    assert m.sugestao == ("200", "200032") and m.precisa_confirmar


class FonteFake:
    nome = "Fake"

    def consultar(self, gtin):
        return InfoGTIN(gtin, "Fake", True, "ARROZ 5KG", "10063021")


def test_ncm_completada_e_conferida_pelo_gtin(auditor):
    a = AuditorCadastro(auditor.calc, FonteFake(), DATA)
    r = a.auditar_produto(Produto("1", None, "7896006744115"))
    assert r.ncm == "10063021" and "AC-004" in todos(r) and r.produto.descricao == "ARROZ 5KG"
    r2 = a.auditar_produto(Produto("1", None, "7896006744115", "10063011", "000", "000001"))
    assert "AC-011" in todos(r2)


# ------------------------------------------------------------------ Simples Nacional / cAtivSN
@pytest.fixture(scope="module")
def auditor_sn(auditor):
    return AuditorCadastro(auditor.calc, data_referencia=DATA, simples=True)


def test_regime_pelo_crt_tem_prioridade(auditor):
    a = AuditorCadastro(auditor.calc, data_referencia=DATA, simples=True)
    assert not a.auditar_produto(Produto("x", None, None, "61091000", "000", "000001", crt="3")).simples
    assert a.auditar_produto(Produto("x", None, None, "61091000", "000", "000001", crt="1")).simples
    assert not auditor.auditar_produto(Produto("x", None, None, "61091000", "000", "000001")).simples


def test_sugere_cativsn_revenda_e_cobra_ausente(auditor_sn):
    r = auditor_sn.auditar_produto(Produto("1", None, None, "61091000", "000", "000001", cfop="5102", csosn="102"))
    assert (r.sugestao_cativsn, r.cativsn_confirmar) == ("01", False)
    assert erros(r) == ["AC-041"]


def test_cativsn_de_nfse_e_rejeitado(auditor_sn):
    r = auditor_sn.auditar_produto(Produto("2", None, None, "61091000", "000", "000001", c_ativ_sn="07"))
    assert erros(r) == ["AC-040"]


def test_cativsn_sem_icms_e_zfm(auditor_sn):
    r = auditor_sn.auditar_produto(Produto("4", None, None, "61091000", "000", "000001", c_ativ_sn="02", csosn="102"))
    assert "AC-042" in todos(r) and r.ok
    sem_icms = auditor_sn.auditar_produto(Produto("x", None, None, "61091000", "000", "000001", c_ativ_sn="02",
                                                  csosn="400"))
    assert (sem_icms.sugestao_cativsn, sem_icms.cativsn_confirmar, sem_icms.ok) == ("02", True, True)
    zfm = auditor_sn.auditar_produto(Produto("5", None, None, "42021900", "000", "000001", cfop="5101", uf_emit="AM"))
    assert (zfm.sugestao_cativsn, zfm.cativsn_confirmar) == ("03", True)


def test_nao_tributavel_sugere_90(auditor_sn):
    r = auditor_sn.auditar_produto(Produto("3", None, None, "49019900", "410", "410999", c_ativ_sn="90"))
    assert r.sugestao_cativsn == "90" and r.ok

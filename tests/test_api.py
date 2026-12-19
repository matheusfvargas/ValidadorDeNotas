"""API FastAPI e tela web. Os testes marcados com `calc` exigem as calculadoras rodando."""
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from validador_nfe import Calculadora
from validador_nfe.api import criar_app

FIX = Path(__file__).parent / "fixtures"
NOTA_2027 = FIX / "nfe_2027_com_ibscbs_erros.xml"
NOTA_2023 = FIX / "nfe_2023_ar_condicionado.xml"


def _arq(*caminhos):
    return [("arquivos", (p.name, p.read_bytes())) for p in caminhos]


@pytest.fixture(scope="module")
def cliente():
    calc = Calculadora()
    try:
        calc.versao()
    except Exception:
        calc.close()
        pytest.skip("calculadoras não estão rodando")
    with TestClient(criar_app(calc, fonte_gtin=False)) as c:
        yield c
    calc.close()


@pytest.fixture
def sem_calc():
    """App apontando para calculadoras inexistentes: valida o que não depende delas."""
    calc = Calculadora("http://127.0.0.1:9/api", "http://127.0.0.1:9/api", timeout=1)
    with TestClient(criar_app(calc, fonte_gtin=False)) as c:
        yield c
    calc.close()


# ------------------------------------------------------------------------ sem calculadora
def test_tela_e_docs(sem_calc):
    r = sem_calc.get("/")
    assert r.status_code == 200 and "Validador de NF-e" in r.text
    assert sem_calc.get("/openapi.json").json()["paths"].keys() >= {
        "/api/saude", "/api/prevalidacao", "/api/prevalidacao/xml", "/api/auditoria", "/api/auditoria/csv"}


def test_saude_com_calculadora_fora(sem_calc):
    r = sem_calc.get("/api/saude")
    assert r.status_code == 503 and r.json()["ok"] is False


def test_prevalidacao_calculadora_fora_da_503(sem_calc):
    assert sem_calc.post("/api/prevalidacao", files=_arq(NOTA_2027)).status_code == 503


def test_chave_de_api(sem_calc, monkeypatch):
    monkeypatch.setenv("VALIDADOR_API_KEY", "segredo")
    assert sem_calc.post("/api/prevalidacao", files=_arq(NOTA_2027)).status_code == 401
    r = sem_calc.post("/api/prevalidacao", files=_arq(NOTA_2027), headers={"X-API-Key": "errada"})
    assert r.status_code == 401
    r = sem_calc.post("/api/prevalidacao", files=_arq(NOTA_2027), headers={"X-API-Key": "segredo"})
    assert r.status_code == 503  # passou da autenticação
    assert sem_calc.get("/").status_code == 200  # tela continua aberta (pede a chave no navegador)


@pytest.mark.parametrize("campos, trecho", [
    ({"data": "10/03/2027"}, "AAAA-MM-DD"),
    ({"classificacao": "000-000001"}, "CST:cClassTrib"),
    ({"aliquotas_sn": "abc"}, "pIBSSN:pCBSSN"),
])
def test_prevalidacao_parametros_invalidos(sem_calc, campos, trecho):
    r = sem_calc.post("/api/prevalidacao", files=_arq(NOTA_2027), data=campos)
    assert r.status_code == 422 and trecho in r.json()["detail"]


def test_auditoria_parametros_invalidos(sem_calc):
    f = _arq(FIX / "catalogo_exemplo.csv")
    assert sem_calc.post("/api/auditoria", files=f, data={"regime": "lucro"}).status_code == 422
    assert sem_calc.post("/api/auditoria", files=f, data={"uf": "Amazonas"}).status_code == 422
    r = sem_calc.post("/api/auditoria", files=[("arquivos", ("planilha.pdf", b"%PDF"))])
    assert r.status_code == 422 and "formato" in r.json()["detail"]
    r = sem_calc.post("/api/auditoria", files=[("arquivos", ("vazio.csv", b"codigo;descricao\n"))])
    assert r.status_code == 422 and "Nenhum produto" in r.json()["detail"]


def test_limite_de_upload(sem_calc, monkeypatch):
    monkeypatch.setenv("VALIDADOR_MAX_MB", "0.001")
    assert sem_calc.post("/api/prevalidacao", files=_arq(NOTA_2027)).status_code == 413


# ------------------------------------------------------------------------ com calculadora
def test_saude(cliente):
    j = cliente.get("/api/saude").json()
    assert j["ok"] and j["calculadoras"]["regime_geral"]["versaoDb"]


def test_prevalidacao_varios_arquivos(cliente):
    r = cliente.post("/api/prevalidacao", files=_arq(NOTA_2027, NOTA_2023) + [("arquivos", ("lixo.xml", b"<a>"))],
                     data={"data": "2027-03-10"})
    assert r.status_code == 200
    j = r.json()
    assert j["total"] == 3 and j["aprovadas"] == 0
    n27, n23, lixo = j["notas"]
    assert n27["arquivo"] == NOTA_2027.name and not n27["aprovada"]
    assert {"PV-020", "PV-031"} <= {a["codigo"] for a in n27["achados"]}
    assert n27["xml_grupo_sugerido"].lstrip().startswith("<")
    assert {a["codigo"] for a in n23["achados"]} == {"PV-010"}  # 2023 simulada em 2027: falta o grupo IBSCBS
    assert "Não foi possível ler" in lixo["erro"]


def test_prevalidacao_data_da_nota(cliente):
    n = cliente.post("/api/prevalidacao", files=_arq(NOTA_2023)).json()["notas"][0]
    assert n["aprovada"] and "PV-003" in {a["codigo"] for a in n["achados"]}


def test_prevalidacao_xml_no_corpo(cliente):
    r = cliente.post("/api/prevalidacao/xml", params={"data": "2027-03-10"}, content=NOTA_2027.read_bytes(),
                     headers={"Content-Type": "application/xml"})
    assert r.status_code == 200
    j = r.json()
    assert j["aprovada"] is False and "arquivo" not in j and j["chave"]
    r = cliente.post("/api/prevalidacao/xml", content=b"nada", headers={"Content-Type": "application/xml"})
    assert r.status_code == 422


def test_auditoria_planilha_e_xml(cliente):
    r = cliente.post("/api/auditoria", files=_arq(FIX / "catalogo_simples.csv", NOTA_2027),
                     data={"regime": "simples", "data": "2027-01-01"})
    assert r.status_code == 200
    j = r.json()
    assert j["data_referencia"] == "2027-01-01" and j["resumo"]["simples"] >= 5
    origens = {x["produto"]["origem"] for x in j["resultados"]}
    assert {"catalogo_simples.csv", NOTA_2027.name} <= origens  # sem o prefixo do arquivo temporário
    camiseta = next(x for x in j["resultados"] if x["produto"]["c_ativ_sn"] == "07")
    assert "AC-040" in {a["codigo"] for a in camiseta["achados"]}


def test_auditoria_csv(cliente):
    r = cliente.post("/api/auditoria/csv", files=_arq(FIX / "catalogo_exemplo.csv"), data={"data": "2027-01-01"})
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    assert "catalogo_sugerido.csv" in r.headers["content-disposition"]
    texto = r.content.decode("utf-8-sig")
    assert texto.splitlines()[0].startswith("codigo;descricao;gtin;ncm_cadastro")
    assert len(texto.splitlines()) == 7

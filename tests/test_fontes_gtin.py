"""Fontes de GTIN com respostas simuladas (não precisam de rede nem das calculadoras)."""
import httpx
import pytest

from validador_nfe.fontes_gtin import (CacheGTIN, CosmosGTIN, FonteEmCadeia, FonteGTINErro, InfoGTIN,
                                       SefazGTIN, gtin_valido)

RET_OK = """<soap:Envelope xmlns:soap="http://www.w3.org/2003/05/soap-envelope"><soap:Body>
<ccgConsGTINResponse xmlns="http://www.portalfiscal.inf.br/nfe/wsdl/ccgConsGtin"><nfeResultMsg>
<retConsGTIN versao="1.00" xmlns="http://www.portalfiscal.inf.br/nfe"><verAplic>1</verAplic><cStat>9490</cStat>
<xMotivo>Consulta realizada com sucesso</xMotivo><dhResp>2026-12-19T10:00:00-03:00</dhResp>
<GTIN>7896006744115</GTIN><tpGTIN>13</tpGTIN><xProd>ARROZ BRANCO TIPO 1 5KG</xProd><NCM>10063021</NCM>
</retConsGTIN></nfeResultMsg></ccgConsGTINResponse></soap:Body></soap:Envelope>"""

RET_NAO = RET_OK.replace("<cStat>9490</cStat>", "<cStat>9494</cStat>").replace(
    "Consulta realizada com sucesso", "GTIN do produto inexistente no CCG")


def mock(handler):
    return httpx.MockTransport(handler)


def test_gtin_valido():
    assert gtin_valido("7896006744115")
    assert gtin_valido("7899466435883")
    assert not gtin_valido("7899466435884")
    assert not gtin_valido("SEM GTIN")


def test_sefaz_envelope_e_sucesso():
    visto = {}

    def h(req):
        visto["corpo"] = req.content.decode()
        visto["ct"] = req.headers["content-type"]
        return httpx.Response(200, text=RET_OK)

    info = SefazGTIN(transport=mock(h)).consultar("7896006744115")
    assert info == InfoGTIN("7896006744115", "SEFAZ", True, "ARROZ BRANCO TIPO 1 5KG", "10063021", [])
    assert '<consGTIN versao="1.00" xmlns="http://www.portalfiscal.inf.br/nfe"><GTIN>7896006744115</GTIN>' in visto["corpo"]
    assert visto["ct"].startswith("application/soap+xml")


def test_sefaz_nao_encontrado_e_prefixo():
    f = SefazGTIN(transport=mock(lambda r: httpx.Response(200, text=RET_NAO)))
    info = f.consultar("7896006744115")
    assert not info.encontrado and info.motivo.startswith("9494")
    assert not f.consultar("0012345678905").encontrado  # GTIN estrangeiro: nem consulta


def test_sefaz_consumo_indevido_e_erro():
    f = SefazGTIN(transport=mock(lambda r: httpx.Response(200, text=RET_NAO.replace("9494", "656"))))
    with pytest.raises(FonteGTINErro):
        f.consultar("7896006744115")


def test_cosmos():
    def h(req):
        assert req.headers["X-Cosmos-Token"] == "tok"
        assert req.url.path == "/gtins/7896006744115.json"
        return httpx.Response(200, json={"description": "ARROZ", "ncm": {"code": "10063021"},
                                         "brand": {"name": "X"}})

    info = CosmosGTIN("tok", transport=mock(h)).consultar("7896006744115")
    assert (info.encontrado, info.ncm, info.marca) == (True, "10063021", "X")
    nf = CosmosGTIN("tok", transport=mock(lambda r: httpx.Response(404))).consultar("7896006744115")
    assert not nf.encontrado


def test_cadeia_cai_para_reserva_e_cache(tmp_path):
    chamadas = []

    def cosmos(req):
        chamadas.append(1)
        return httpx.Response(200, json={"description": "ARROZ", "ncm": {"code": "10063021"}})

    sefaz = SefazGTIN(transport=mock(lambda r: httpx.Response(500, text="erro")))
    cadeia = FonteEmCadeia(sefaz, CosmosGTIN("tok", transport=mock(cosmos)))
    fonte = CacheGTIN(cadeia, tmp_path / "c.json")
    assert fonte.consultar("7896006744115").fonte == "Cosmos"
    assert cadeia.erros and cadeia.erros[0].startswith("SEFAZ")
    CacheGTIN(cadeia, tmp_path / "c.json").consultar("7896006744115")
    assert len(chamadas) == 1

"""Fontes de dados de produto por GTIN (descrição, NCM, CEST).

- ``SefazGTIN``: Consulta GTIN do Cadastro Centralizado de GTIN (NT 2022.001), serviço oficial e gratuito
  da SVRS. Exige certificado ICP-Brasil (e-CNPJ/e-CPF) de um emitente de NF-e/NFC-e, com TLS mútuo.
  Só responde GTINs brasileiros (prefixo 789/790) cujo dono da marca autorizou a publicação.
- ``CosmosGTIN``: API da Bluesoft Cosmos (paga, token ``X-Cosmos-Token``). Traz NCM, mas não CEST nem
  cClassTrib.
- ``FonteEmCadeia``: tenta as fontes em ordem e para na primeira que achar o GTIN.
- ``CacheGTIN``: guarda as respostas num JSON para não repetir consultas (a SEFAZ bloqueia consumo
  excessivo com o cStat 656).

Nenhuma destas fontes foi testada contra o serviço real neste ambiente; os formatos seguem a NT 2022.001
e a documentação pública do Cosmos. Os testes usam respostas simuladas.
"""
from __future__ import annotations

import json
import os
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Protocol

import httpx

URL_SEFAZ_GTIN = os.getenv("SEFAZ_GTIN_URL", "https://dfe-servico.svrs.rs.gov.br/ws/ccgConsGTIN/ccgConsGTIN.asmx")
URL_COSMOS = os.getenv("COSMOS_URL", "https://api.cosmos.bluesoft.com.br")
NS_NFE = "http://www.portalfiscal.inf.br/nfe"
NS_WSDL = "http://www.portalfiscal.inf.br/nfe/wsdl/ccgConsGtin"


def gtin_valido(gtin: str | None) -> bool:
    """Dígito verificador GS1 (GTIN-8/12/13/14)."""
    if not gtin or not gtin.isdigit() or len(gtin) not in (8, 12, 13, 14):
        return False
    corpo, dv = gtin[:-1], int(gtin[-1])
    soma = sum(int(d) * (3 if i % 2 == 0 else 1) for i, d in enumerate(reversed(corpo)))
    return (10 - soma % 10) % 10 == dv


@dataclass
class InfoGTIN:
    gtin: str
    fonte: str
    encontrado: bool
    descricao: str | None = None
    ncm: str | None = None
    cest: list[str] = field(default_factory=list)
    marca: str | None = None
    motivo: str | None = None  # ex.: cStat/xMotivo da SEFAZ quando não encontrado


class FonteGTIN(Protocol):
    nome: str

    def consultar(self, gtin: str) -> InfoGTIN: ...


class FonteGTINErro(RuntimeError):
    """Falha de comunicação ou de configuração da fonte (não é 'GTIN não encontrado')."""


# ---------------------------------------------------------------------------------------------- SEFAZ
class SefazGTIN:
    """Webservice ccgConsGTIN (SOAP 1.2, TLS mútuo com o certificado do emitente).

    ``certificado``: caminho de um .pem com certificado+chave, ou tupla (cert.pem, chave.pem). Para um
    .pfx/.p12, use ``SefazGTIN.de_pfx(caminho, senha)`` (precisa do pacote ``cryptography``).
    """
    nome = "SEFAZ"
    SUCESSO = "9490"

    def __init__(self, certificado: str | tuple[str, str] | None = None, url: str = URL_SEFAZ_GTIN,
                 timeout: float = 30.0, transport: httpx.BaseTransport | None = None):
        self.url = url
        self.cli = httpx.Client(cert=certificado, timeout=timeout, transport=transport)

    @classmethod
    def de_pfx(cls, pfx: str | Path, senha: str, pasta_temp: str | Path | None = None, **kw) -> "SefazGTIN":
        try:
            from cryptography.hazmat.primitives.serialization import (Encoding, NoEncryption, PrivateFormat,
                                                                      pkcs12)
        except ImportError as e:  # pragma: no cover
            raise FonteGTINErro("Para usar .pfx instale 'cryptography' (pip install cryptography)") from e
        chave, cert, extras = pkcs12.load_key_and_certificates(Path(pfx).read_bytes(), senha.encode())
        pasta = Path(pasta_temp or Path.home() / ".validador_nfe")
        pasta.mkdir(parents=True, exist_ok=True)
        pem = pasta / "certificado_sefaz.pem"
        conteudo = chave.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())
        conteudo += cert.public_bytes(Encoding.PEM) + b"".join(c.public_bytes(Encoding.PEM) for c in extras or [])
        pem.write_bytes(conteudo)
        pem.chmod(0o600)
        return cls(certificado=str(pem), **kw)

    @staticmethod
    def envelope(gtin: str) -> str:
        return (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<soap12:Envelope xmlns:soap12="http://www.w3.org/2003/05/soap-envelope">'
            f'<soap12:Body><ccgConsGTIN xmlns="{NS_WSDL}"><nfeDadosMsg>'
            f'<consGTIN versao="1.00" xmlns="{NS_NFE}"><GTIN>{gtin}</GTIN></consGTIN>'
            '</nfeDadosMsg></ccgConsGTIN></soap12:Body></soap12:Envelope>'
        )

    @classmethod
    def interpretar(cls, gtin: str, xml_resposta: str | bytes) -> InfoGTIN:
        root = ET.fromstring(xml_resposta)
        ret = root if root.tag == f"{{{NS_NFE}}}retConsGTIN" else root.find(f".//{{{NS_NFE}}}retConsGTIN")
        if ret is None:
            raise FonteGTINErro("Resposta da SEFAZ sem retConsGTIN")

        def t(tag):
            el = ret.find(f"{{{NS_NFE}}}{tag}")
            return el.text.strip() if el is not None and el.text else None

        c_stat, motivo = t("cStat"), t("xMotivo")
        if c_stat == "656":
            raise FonteGTINErro(f"SEFAZ bloqueou por consumo indevido (656): {motivo}")
        if c_stat != cls.SUCESSO:
            return InfoGTIN(gtin, cls.nome, False, motivo=f"{c_stat} - {motivo}")
        cest = [el.text.strip() for el in ret.findall(f"{{{NS_NFE}}}CEST") if el.text]
        return InfoGTIN(gtin, cls.nome, True, descricao=t("xProd"), ncm=t("NCM"), cest=cest)

    def consultar(self, gtin: str) -> InfoGTIN:
        if not gtin.startswith(("789", "790")):
            return InfoGTIN(gtin, self.nome, False, motivo="SEFAZ só consulta GTIN com prefixo 789/790")
        try:
            r = self.cli.post(self.url, content=self.envelope(gtin).encode(),
                              headers={"Content-Type": "application/soap+xml; charset=utf-8"})
        except httpx.HTTPError as e:
            raise FonteGTINErro(f"SEFAZ indisponível: {e}") from e
        if r.status_code != 200:
            raise FonteGTINErro(f"SEFAZ respondeu HTTP {r.status_code}: {r.text[:300]}")
        return self.interpretar(gtin, r.content)


# --------------------------------------------------------------------------------------------- Cosmos
class CosmosGTIN:
    """GET {COSMOS_URL}/gtins/{gtin}.json com o header X-Cosmos-Token."""
    nome = "Cosmos"

    def __init__(self, token: str | None = None, url: str = URL_COSMOS, user_agent: str | None = None,
                 timeout: float = 30.0, transport: httpx.BaseTransport | None = None):
        token = token or os.getenv("COSMOS_TOKEN")
        if not token:
            raise FonteGTINErro("Informe o token do Cosmos (COSMOS_TOKEN)")
        self.cli = httpx.Client(base_url=url.rstrip("/"), timeout=timeout, transport=transport, headers={
            "X-Cosmos-Token": token, "Content-Type": "application/json",
            "User-Agent": user_agent or os.getenv("COSMOS_USER_AGENT", "Cosmos-API-Request"),
        })

    def consultar(self, gtin: str) -> InfoGTIN:
        try:
            r = self.cli.get(f"/gtins/{gtin}.json")
        except httpx.HTTPError as e:
            raise FonteGTINErro(f"Cosmos indisponível: {e}") from e
        if r.status_code == 404:
            return InfoGTIN(gtin, self.nome, False, motivo="GTIN não encontrado no Cosmos")
        if r.status_code == 429:
            raise FonteGTINErro("Cosmos: limite de requisições do plano atingido (HTTP 429)")
        if r.status_code != 200:
            raise FonteGTINErro(f"Cosmos respondeu HTTP {r.status_code}: {r.text[:300]}")
        d = r.json()
        ncm = (d.get("ncm") or {}).get("code")
        cest = d.get("cest")
        cest = [str(cest.get("code") if isinstance(cest, dict) else cest)] if cest else []
        return InfoGTIN(gtin, self.nome, True, descricao=d.get("description"),
                        ncm=ncm.replace(".", "") if ncm else None, cest=cest,
                        marca=(d.get("brand") or {}).get("name"))


# ----------------------------------------------------------------------------------- composição/cache
class FonteEmCadeia:
    """Tenta cada fonte em ordem; erros de uma fonte não impedem as seguintes."""

    def __init__(self, *fontes: FonteGTIN):
        self.fontes = [f for f in fontes if f is not None]
        self.nome = "+".join(f.nome for f in self.fontes)
        self.erros: list[str] = []

    def consultar(self, gtin: str) -> InfoGTIN:
        motivos = []
        for f in self.fontes:
            try:
                info = f.consultar(gtin)
            except FonteGTINErro as e:
                self.erros.append(f"{f.nome}: {e}")
                motivos.append(f"{f.nome}: erro de consulta")
                continue
            if info.encontrado and info.ncm:
                return info
            motivos.append(f"{f.nome}: {info.motivo or 'sem NCM'}")
        return InfoGTIN(gtin, self.nome or "nenhuma", False, motivo="; ".join(motivos) or "nenhuma fonte configurada")


class CacheGTIN:
    """Cache em arquivo JSON. Só guarda respostas definitivas (encontrado ou não encontrado)."""

    def __init__(self, fonte: FonteGTIN, arquivo: str | Path):
        self.fonte, self.arquivo = fonte, Path(arquivo)
        self.nome = fonte.nome
        self.dados = json.loads(self.arquivo.read_text("utf-8")) if self.arquivo.exists() else {}

    def consultar(self, gtin: str) -> InfoGTIN:
        if gtin in self.dados:
            return InfoGTIN(**self.dados[gtin])
        info = self.fonte.consultar(gtin)
        if info.encontrado or not (info.motivo or "").count("erro de consulta"):
            self.dados[gtin] = asdict(info)
            self.arquivo.parent.mkdir(parents=True, exist_ok=True)
            self.arquivo.write_text(json.dumps(self.dados, ensure_ascii=False, indent=1), "utf-8")
        return info

"""Leitura dos campos da NF-e (modelo 55) que a pré-validação usa."""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

NS = {"n": "http://www.portalfiscal.inf.br/nfe"}
ZERO = Decimal("0")


def _txt(el: ET.Element | None, path: str) -> str | None:
    if el is None:
        return None
    f = el.find(path, NS)
    return f.text.strip() if f is not None and f.text else None


def _dec(el: ET.Element | None, path: str) -> Decimal:
    v = _txt(el, path)
    return Decimal(v) if v else ZERO


def _dec_any(el: ET.Element | None, *paths: str) -> Decimal:
    """Primeiro valor encontrado entre vários caminhos (ex.: ICMS00, ICMS20...)."""
    for p in paths:
        v = _txt(el, p)
        if v:
            return Decimal(v)
    return ZERO


@dataclass
class GrupoIBSCBS:
    """Grupo IBSCBS informado no item (TTribNFe)."""
    cst: str | None
    cclass_trib: str | None
    vbc: Decimal | None = None
    p_ibs_uf: Decimal | None = None
    v_ibs_uf: Decimal | None = None
    p_ibs_mun: Decimal | None = None
    v_ibs_mun: Decimal | None = None
    v_ibs: Decimal | None = None
    p_cbs: Decimal | None = None
    v_cbs: Decimal | None = None
    p_ibs_sn: Decimal | None = None
    v_ibs_sn: Decimal | None = None
    p_cbs_sn: Decimal | None = None
    v_cbs_sn: Decimal | None = None


@dataclass
class ItemNFe:
    n_item: int
    c_prod: str | None
    x_prod: str | None
    ncm: str | None
    cfop: str | None
    unidade: str | None
    quantidade: Decimal
    v_prod: Decimal
    v_frete: Decimal
    v_seg: Decimal
    v_desc: Decimal
    v_outro: Decimal
    v_icms: Decimal
    v_fcp: Decimal
    v_pis: Decimal
    v_cofins: Decimal
    c_ativ_sn: str | None
    ibscbs: GrupoIBSCBS | None
    gtin: str | None = None        # cEAN ("SEM GTIN" vira None)
    gtin_trib: str | None = None   # cEANTrib
    cest: str | None = None
    csosn: str | None = None       # ICMS do Simples (101, 102, 300, 400, 500...)


@dataclass
class NFe:
    chave: str | None
    modelo: str | None
    dh_emi: str | None
    c_mun_fg: str | None
    uf_emit: str | None
    crt: str | None
    itens: list[ItemNFe] = field(default_factory=list)
    tot_ibscbs: dict[str, Decimal] = field(default_factory=dict)
    xml_nfe: str = ""  # só o elemento <NFe>, para validar no XSD

    @property
    def simples_nacional(self) -> bool:
        return self.crt in ("1", "2", "4")


def _opt(el, path):
    v = _txt(el, path)
    return Decimal(v) if v else None


def _grupo(imposto: ET.Element) -> GrupoIBSCBS | None:
    g = imposto.find("n:IBSCBS", NS)
    if g is None:
        return None
    b = "n:gIBSCBS/"
    return GrupoIBSCBS(
        cst=_txt(g, "n:CST"), cclass_trib=_txt(g, "n:cClassTrib"),
        vbc=_opt(g, b + "n:vBC"),
        p_ibs_uf=_opt(g, b + "n:gIBSUF/n:pIBSUF"), v_ibs_uf=_opt(g, b + "n:gIBSUF/n:vIBSUF"),
        p_ibs_mun=_opt(g, b + "n:gIBSMun/n:pIBSMun"), v_ibs_mun=_opt(g, b + "n:gIBSMun/n:vIBSMun"),
        v_ibs=_opt(g, b + "n:vIBS"),
        p_cbs=_opt(g, b + "n:gCBS/n:pCBS"), v_cbs=_opt(g, b + "n:gCBS/n:vCBS"),
        p_ibs_sn=_opt(g, "n:gTribSN/n:gIBSSN/n:pIBSSN"), v_ibs_sn=_opt(g, "n:gTribSN/n:gIBSSN/n:vIBSSN"),
        p_cbs_sn=_opt(g, "n:gTribSN/n:gCBSSN/n:pCBSSN"), v_cbs_sn=_opt(g, "n:gTribSN/n:gCBSSN/n:vCBSSN"),
    )


def _gtin(v: str | None) -> str | None:
    return v if v and v.isdigit() else None


_ICMS = ["n:ICMS/*/n:vICMS"]
_FCP = ["n:ICMS/*/n:vFCP"]


def ler_nfe(origem: str | bytes | Path) -> NFe:
    """Aceita caminho, string XML ou bytes; aceita <nfeProc> ou <NFe>."""
    if isinstance(origem, Path) or (isinstance(origem, str) and not origem.lstrip().startswith("<")):
        dados = Path(origem).read_bytes()
    else:
        dados = origem.encode() if isinstance(origem, str) else origem
    root = ET.fromstring(dados)
    nfe_el = root if root.tag.endswith("}NFe") else root.find("n:NFe", NS)
    if nfe_el is None:
        raise ValueError("XML não contém o elemento <NFe>")
    inf = nfe_el.find("n:infNFe", NS)
    ide, emit = inf.find("n:ide", NS), inf.find("n:emit", NS)

    texto = dados.decode("utf-8")
    m = re.search(r"<NFe[\s>].*?</NFe>", texto, re.S)
    xml_nfe = m.group(0) if m else texto

    itens = []
    for det in inf.findall("n:det", NS):
        prod, imp = det.find("n:prod", NS), det.find("n:imposto", NS)
        itens.append(ItemNFe(
            n_item=int(det.get("nItem")),
            c_prod=_txt(prod, "n:cProd"), x_prod=_txt(prod, "n:xProd"), ncm=_txt(prod, "n:NCM"),
            cfop=_txt(prod, "n:CFOP"), unidade=_txt(prod, "n:uTrib"), quantidade=_dec(prod, "n:qTrib"),
            v_prod=_dec(prod, "n:vProd"), v_frete=_dec(prod, "n:vFrete"), v_seg=_dec(prod, "n:vSeg"),
            v_desc=_dec(prod, "n:vDesc"), v_outro=_dec(prod, "n:vOutro"),
            v_icms=_dec_any(imp, *_ICMS), v_fcp=_dec_any(imp, *_FCP),
            v_pis=_dec_any(imp, "n:PIS/*/n:vPIS"), v_cofins=_dec_any(imp, "n:COFINS/*/n:vCOFINS"),
            c_ativ_sn=_txt(det, ".//n:cAtivSN"),
            ibscbs=_grupo(imp) if imp is not None else None,
            gtin=_gtin(_txt(prod, "n:cEAN")), gtin_trib=_gtin(_txt(prod, "n:cEANTrib")),
            cest=_txt(prod, "n:CEST"), csosn=_txt(imp, "n:ICMS/*/n:CSOSN"),
        ))

    tot = inf.find("n:total/n:IBSCBSTot", NS)
    tot_ibscbs = {}
    if tot is not None:
        for nome, p in {"vBCIBSCBS": "n:vBCIBSCBS", "vIBS": "n:gIBS/n:vIBS", "vCBS": "n:gCBS/n:vCBS",
                        "vIBSUF": "n:gIBS/n:gIBSUF/n:vIBSUF", "vIBSMun": "n:gIBS/n:gIBSMun/n:vIBSMun"}.items():
            v = _txt(tot, p)
            if v:
                tot_ibscbs[nome] = Decimal(v)

    return NFe(
        chave=(inf.get("Id") or "").removeprefix("NFe") or None, modelo=_txt(ide, "n:mod"),
        dh_emi=_txt(ide, "n:dhEmi"), c_mun_fg=_txt(ide, "n:cMunFG"), uf_emit=_txt(emit, "n:enderEmit/n:UF"),
        crt=_txt(emit, "n:CRT"), itens=itens, tot_ibscbs=tot_ibscbs, xml_nfe=xml_nfe,
    )

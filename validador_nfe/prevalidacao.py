"""Pré-validação da NF-e antes da transmissão (IBS/CBS).

Fluxo por nota:
  1. XSD oficial (via calculadora). Nota ainda sem assinatura é aceita.
  2. Presença do grupo IBSCBS / cAtivSN conforme o ano e o regime (CRT).
  3. cClassTrib válida para NF-e na data e NCM vinculada à cClassTrib.
  4. Recálculo item a item na calculadora oficial e comparação com o informado.
  5. Soma dos itens x IBSCBSTot.
Devolve um Relatorio com os achados e, quando possível, o XML do grupo IBSCBS sugerido.
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from .calculadora import Calculadora, CalculadoraErro
from .nfe import NFe, ItemNFe, ler_nfe

ERRO, AVISO, INFO = "ERRO", "AVISO", "INFO"

# Alíquotas de teste de 2027 (CBS cheia de referência, IBS 0,1%). Ajustar quando sair a resolução oficial.
ALIQUOTAS_2027 = {"cbs": 8.8, "ibsEstadual": 0.05, "ibsMunicipal": 0.05}


@dataclass
class Achado:
    severidade: str
    codigo: str
    mensagem: str
    item: int = 0  # 0 = nota inteira
    campo: str | None = None
    informado: str | None = None
    esperado: str | None = None


@dataclass
class Relatorio:
    chave: str | None
    data_referencia: str
    regime: str
    achados: list[Achado] = field(default_factory=list)
    sugestao: dict[int, dict[str, Any]] = field(default_factory=dict)  # valores calculados por item
    xml_grupo_sugerido: str | None = None

    @property
    def aprovada(self) -> bool:
        return not any(a.severidade == ERRO for a in self.achados)

    def add(self, *a, **kw):
        self.achados.append(Achado(*a, **kw))

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["aprovada"] = self.aprovada
        return d

    def to_json(self, **kw) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, default=str, **kw)

    def texto(self) -> str:
        linhas = [f"NF-e {self.chave or '(sem chave)'}  |  data ref. {self.data_referencia}  |  {self.regime}",
                  "RESULTADO: " + ("APROVADA" if self.aprovada else "COM ERROS")]
        for a in sorted(self.achados, key=lambda a: (a.item, a.severidade != ERRO)):
            onde = f"item {a.item}" if a.item else "nota"
            extra = f" (informado {a.informado}, esperado {a.esperado})" if a.esperado is not None else ""
            linhas.append(f"  [{a.severidade}] {onde} {a.codigo}: {a.mensagem}{extra}")
        return "\n".join(linhas)


@dataclass
class Config:
    data_referencia: str | None = None          # simula outra data (padrão: dhEmi)
    aliquotas_nominais: dict[str, float] = field(default_factory=lambda: dict(ALIQUOTAS_2027))
    # Quando o item não traz o grupo IBSCBS: (CST, cClassTrib) a usar para sugerir o preenchimento.
    # Chave = NCM ou "*" para padrão. Normalmente vem do cadastro de produtos do cliente.
    classificacao_por_ncm: dict[str, tuple[str, str]] = field(default_factory=dict)
    aliquotas_sn: tuple[str, str] | None = None  # (pIBSSN, pCBSSN) do optante, se não vierem na nota
    tolerancia: Decimal = Decimal("0.01")


def _d(v) -> Decimal | None:
    return None if v is None else Decimal(str(v))


class PreValidador:
    def __init__(self, calc: Calculadora | None = None, config: Config | None = None):
        self.calc = calc or Calculadora()
        self.cfg = config or Config()

    # ------------------------------------------------------------------ API
    def validar(self, origem: str | bytes | Path) -> Relatorio:
        nfe = ler_nfe(origem)
        data = self.cfg.data_referencia or (nfe.dh_emi or "")[:10] or date.today().isoformat()
        ano = int(data[:4])
        rel = Relatorio(nfe.chave, data, "Simples Nacional" if nfe.simples_nacional else "Regime geral")

        self._xsd(nfe, rel)
        if nfe.modelo != "55":
            rel.add(AVISO, "PV-002", f"Modelo {nfe.modelo}: por enquanto só NF-e (55) é validada")
        if ano < 2026:
            rel.add(INFO, "PV-003", f"Data {data} anterior à Reforma: IBS/CBS não se aplica. "
                                    "Use data_referencia para simular 2026/2027.")
            return rel

        sev_ausente = ERRO if ano >= 2027 else AVISO
        for item in nfe.itens:
            self._estrutura_item(item, nfe, rel, data, sev_ausente)

        if nfe.simples_nacional:
            self._recalcular_simples(nfe, rel, data)
        else:
            self._recalcular_regime_geral(nfe, rel, data, ano)
        self._totais(nfe, rel)
        return rel

    # ------------------------------------------------------------------ etapas
    def _xsd(self, nfe: NFe, rel: Relatorio) -> None:
        try:
            ok, msg = self.calc.validar_xml(nfe.xml_nfe, "nota")
        except CalculadoraErro as e:
            rel.add(AVISO, "PV-001", f"Não foi possível validar o XSD: {e}")
            return
        if ok:
            return
        if "not complete" in msg and "Signature" in msg:
            rel.add(INFO, "PV-001", "XML ainda sem assinatura digital (esperado antes da transmissão)")
            return
        try:
            detalhe = json.loads(msg).get("detail", msg)
        except ValueError:
            detalhe = msg
        rel.add(ERRO, "PV-001", f"Schema (XSD) inválido: {detalhe}")

    def _classificacao(self, item: ItemNFe) -> tuple[str | None, str | None, bool]:
        """(CST, cClassTrib, veio_da_nota)."""
        if item.ibscbs and item.ibscbs.cclass_trib:
            return item.ibscbs.cst, item.ibscbs.cclass_trib, True
        m = self.cfg.classificacao_por_ncm
        cst, ct = m.get(item.ncm or "") or m.get("*") or (None, None)
        return cst, ct, False

    def _estrutura_item(self, item: ItemNFe, nfe: NFe, rel: Relatorio, data: str, sev: str) -> None:
        n = item.n_item
        if item.ibscbs is None:
            rel.add(sev, "PV-010", "Grupo IBSCBS ausente no item", item=n, campo="imposto/IBSCBS")
        if nfe.simples_nacional and nfe.crt in ("1", "2"):
            if not item.c_ativ_sn:
                rel.add(sev, "PV-040", "cAtivSN (atividade do Simples) não informado", item=n, campo="cAtivSN")
            elif not self.calc.atividade_admitida(item.c_ativ_sn, data, "55",
                                                  item.ibscbs.cclass_trib if item.ibscbs else None):
                rel.add(ERRO, "PV-041", f"cAtivSN {item.c_ativ_sn} inexistente, não admitido em NF-e ou incompatível "
                        "com a cClassTrib na data",
                        item=n, campo="cAtivSN")

        cst, ct, da_nota = self._classificacao(item)
        if not ct:
            return
        origem = "" if da_nota else " (sugerida pelo cadastro)"
        if self.calc.classificacao_no_dfe(ct, data, "NFe") is None:
            rel.add(ERRO, "PV-011", f"cClassTrib {ct}{origem} inexistente ou não permitida em NF-e na data",
                    item=n, campo="cClassTrib")
            return
        if item.ncm and not self.calc.ncm_aplicavel(ct, item.ncm, data):
            rel.add(ERRO, "PV-012", f"NCM {item.ncm} não vinculada à cClassTrib {ct}{origem}", item=n,
                    campo="NCM")

    def _base(self, item: ItemNFe, ano: int) -> Decimal:
        r = self.calc.base_calculo_unificada({
            "anoFatoGerador": ano, "tipoDocumento": 55, "natureza": "bem",
            "vProd": float(item.v_prod), "vFrete": float(item.v_frete), "vSeg": float(item.v_seg),
            "vOutro": float(item.v_outro), "vDesc": float(item.v_desc), "vICMS": float(item.v_icms),
            "vFCP": float(item.v_fcp), "vPIS": float(item.v_pis), "vCOFINS": float(item.v_cofins),
        })
        return Decimal(str(r["baseRG"])).quantize(Decimal("0.01"))

    def _recalcular_regime_geral(self, nfe: NFe, rel: Relatorio, data: str, ano: int) -> None:
        itens_op, mapa = [], {}
        for item in nfe.itens:
            cst, ct, _ = self._classificacao(item)
            if not ct:
                continue
            esperado_base = self._base(item, ano)
            if item.ibscbs and item.ibscbs.vbc is not None:
                self._comparar(rel, item.n_item, "vBC", item.ibscbs.vbc, esperado_base)
            it = {"numero": item.n_item, "ncm": item.ncm, "cst": cst, "cClassTrib": ct,
                  "baseCalculo": float(esperado_base), "quantidade": float(item.quantidade or 0) or None,
                  "unidade": item.unidade}
            if ano >= 2027:
                it["aliquotasNominais"] = self.cfg.aliquotas_nominais
            itens_op.append({k: v for k, v in it.items() if v is not None})
            mapa[item.n_item] = item
        if not itens_op:
            return
        op = {"id": nfe.chave or "pre-validacao", "versao": "1.0.0", "dhFatoGerador": f"{data}T12:00:00-03:00",
              "municipio": int(nfe.c_mun_fg), "uf": nfe.uf_emit, "itens": itens_op}
        res = self.calc.calcular_regime_geral(op)
        ok_nums = []
        for r in res.itens:
            item = mapa.get(r.numero_item)
            for e in r.erros:
                rel.add(ERRO, e.codigo, e.detalhe or e.titulo, item=r.numero_item, campo=e.ponteiro)
            if r.estado == "NAO_IMPLEMENTADO":
                rel.add(AVISO, "PV-021", "Cálculo ainda não implementado na calculadora oficial", item=r.numero_item)
            if not r.ok or "IBSCBS" not in r.tributos:
                continue
            ok_nums.append(r.numero_item)
            g = r.tributos["IBSCBS"].get("gIBSCBS") or {}
            calc = {
                "CST": r.tributos["IBSCBS"].get("CST"), "cClassTrib": r.tributos["IBSCBS"].get("cClassTrib"),
                "vBC": g.get("vBC"), "pIBSUF": (g.get("gIBSUF") or {}).get("pIBSUF"),
                "vIBSUF": (g.get("gIBSUF") or {}).get("vIBSUF"), "pIBSMun": (g.get("gIBSMun") or {}).get("pIBSMun"),
                "vIBSMun": (g.get("gIBSMun") or {}).get("vIBSMun"), "vIBS": g.get("vIBS"),
                "pCBS": (g.get("gCBS") or {}).get("pCBS"), "vCBS": (g.get("gCBS") or {}).get("vCBS"),
            }
            rel.sugestao[r.numero_item] = calc
            gi = item.ibscbs
            if gi:
                for campo, inf in [("vIBSUF", gi.v_ibs_uf), ("vIBSMun", gi.v_ibs_mun), ("vIBS", gi.v_ibs),
                                   ("vCBS", gi.v_cbs), ("pCBS", gi.p_cbs), ("pIBSUF", gi.p_ibs_uf),
                                   ("pIBSMun", gi.p_ibs_mun)]:
                    self._comparar(rel, item.n_item, campo, inf, _d(calc[campo]))
        if ok_nums and len(ok_nums) == len(itens_op):
            self._gerar_xml(op, rel)

    def _gerar_xml(self, op: dict, rel: Relatorio) -> None:
        try:
            r = self.calc.rg.post("/calculadora/regime-geral", json=op)
            if r.status_code == 200:
                rel.xml_grupo_sugerido = self.calc.gerar_xml_grupo(r.json())
        except Exception as e:  # sugestão é opcional
            rel.add(INFO, "PV-050", f"Não foi possível gerar o XML sugerido: {e}")

    def _recalcular_simples(self, nfe: NFe, rel: Relatorio, data: str) -> None:
        itens_op, mapa = [], {}
        for item in nfe.itens:
            cst, ct, _ = self._classificacao(item)
            g = item.ibscbs
            p_ibs = g.p_ibs_sn if g and g.p_ibs_sn is not None else None
            p_cbs = g.p_cbs_sn if g and g.p_cbs_sn is not None else None
            if (p_ibs is None or p_cbs is None) and self.cfg.aliquotas_sn:
                p_ibs, p_cbs = map(Decimal, self.cfg.aliquotas_sn)
            if not ct or p_ibs is None or p_cbs is None:
                if ct:
                    rel.add(AVISO, "PV-042", "Sem alíquotas efetivas do Simples (pIBSSN/pCBSSN): item não recalculado",
                            item=item.n_item)
                continue
            base = item.v_prod + item.v_frete + item.v_seg + item.v_outro - item.v_desc
            itens_op.append({"numero": item.n_item, "cAtivSN": item.c_ativ_sn, "cClassTrib": ct, "ncm": item.ncm,
                             "baseCalculo": str(base), "valorImpostoSeletivo": "0",
                             "pIBSSN": str(p_ibs), "pCBSSN": str(p_cbs)})
            mapa[item.n_item] = item
        if not itens_op:
            return
        op = {"id": nfe.chave or "pre-validacao", "versao": "2.0.0", "data": data, "tpDoc": "55",
              "CRT": nfe.crt, "itens": itens_op}
        res = self.calc.calcular_simples(op)
        for r in res.itens:
            for e in r.erros:
                rel.add(ERRO, e.codigo, e.detalhe or e.titulo, item=r.numero_item, campo=e.ponteiro)
            if r.estado == "NAO_CALCULADO" and r.motivo:
                rel.add(AVISO, r.motivo.get("codigo", "PV-043"), r.motivo.get("descricao", ""), item=r.numero_item)
            if r.estado != "CALCULADO":
                continue
            t = r.tributos
            rel.sugestao[r.numero_item] = {k: t.get(k) for k in ("vBC", "pIBSSN", "vIBSSN", "pCBSSN", "vCBSSN")}
            g = mapa[r.numero_item].ibscbs
            if g:
                self._comparar(rel, r.numero_item, "vIBSSN", g.v_ibs_sn, _d(t.get("vIBSSN")))
                self._comparar(rel, r.numero_item, "vCBSSN", g.v_cbs_sn, _d(t.get("vCBSSN")))

    def _totais(self, nfe: NFe, rel: Relatorio) -> None:
        if not nfe.tot_ibscbs:
            if any(i.ibscbs for i in nfe.itens):
                rel.add(ERRO, "PV-030", "Itens com IBSCBS mas total IBSCBSTot ausente", campo="total/IBSCBSTot")
            return
        soma = {"vBCIBSCBS": Decimal(0), "vCBS": Decimal(0), "vIBS": Decimal(0)}
        for i in nfe.itens:
            if i.ibscbs:
                soma["vBCIBSCBS"] += i.ibscbs.vbc or 0
                soma["vCBS"] += i.ibscbs.v_cbs or 0
                soma["vIBS"] += i.ibscbs.v_ibs or 0
        for campo, v in soma.items():
            if campo in nfe.tot_ibscbs and abs(nfe.tot_ibscbs[campo] - v) > self.cfg.tolerancia:
                rel.add(ERRO, "PV-031", f"Total {campo} diferente da soma dos itens", campo=f"IBSCBSTot/{campo}",
                        informado=str(nfe.tot_ibscbs[campo]), esperado=str(v))

    def _comparar(self, rel: Relatorio, n: int, campo: str, informado, esperado) -> None:
        if informado is None or esperado is None:
            return
        if abs(Decimal(informado) - Decimal(esperado)) > self.cfg.tolerancia:
            rel.add(ERRO, "PV-020", f"{campo} diverge do cálculo oficial", item=n, campo=campo,
                    informado=str(informado), esperado=str(esperado))


def validar_nfe(origem: str | bytes | Path, config: Config | None = None) -> Relatorio:
    with Calculadora() as c:
        return PreValidador(c, config).validar(origem)

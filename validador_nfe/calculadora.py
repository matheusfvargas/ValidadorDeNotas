"""Cliente Python para as calculadoras RTC da Receita Federal (IBS/CBS).

- Regime geral:      https://github.com/Receitafederal/calculadora-rtc-regime-regular  (porta 8080)
- Simples Nacional:  https://github.com/Receitafederal/calculadora-rtc-simples-nacional (porta 8082)

As duas APIs rodam localmente (perfil ``offline``). Ver ``scripts/setup_calculadoras.sh``.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import date
from typing import Any

import httpx

URL_REGIME_GERAL = os.getenv("CALC_RG_URL", "http://localhost:8080/api")
URL_SIMPLES = os.getenv("CALC_SN_URL", "http://localhost:8082/api")

# Estados que a observabilidade devolve por item
ESTADOS_OK = {"CALCULADO", "CALCULO_SIMULADO"}
ESTADOS_ERRO = {"INCONSISTENCIA_ENTRADA", "FALHA_TECNICA"}


class CalculadoraErro(RuntimeError):
    """Falha de comunicação ou resposta inesperada da calculadora."""


@dataclass
class ErroItem:
    numero_item: int
    codigo: str
    titulo: str
    detalhe: str
    ponteiro: str | None = None


@dataclass
class ResultadoItem:
    numero_item: int
    estado: str
    tributos: dict[str, Any] = field(default_factory=dict)
    erros: list[ErroItem] = field(default_factory=list)
    motivo: dict[str, Any] | None = None  # só no Simples (NAO_CALCULADO)

    @property
    def ok(self) -> bool:
        return self.estado in ESTADOS_OK or self.estado == "NAO_CALCULADO" and not self.erros


@dataclass
class ResultadoCalculo:
    itens: list[ResultadoItem]
    total: dict[str, Any]
    bruto: dict[str, Any]

    @property
    def erros(self) -> list[ErroItem]:
        return [e for i in self.itens for e in i.erros]


def _iso(d: date | str) -> str:
    return d.isoformat() if isinstance(d, date) else d


class Calculadora:
    """Fachada única para as duas calculadoras."""

    def __init__(self, url_rg: str = URL_REGIME_GERAL, url_sn: str = URL_SIMPLES, timeout: float = 30.0):
        self.rg = httpx.Client(base_url=url_rg.rstrip("/"), timeout=timeout)
        self.sn = httpx.Client(base_url=url_sn.rstrip("/"), timeout=timeout)

    def close(self) -> None:
        self.rg.close()
        self.sn.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    # ------------------------------------------------------------------ util
    @staticmethod
    def _json(resp: httpx.Response, aceitar: tuple[int, ...] = (200,)) -> Any:
        if resp.status_code not in aceitar:
            raise CalculadoraErro(f"{resp.request.method} {resp.request.url} -> {resp.status_code}: {resp.text[:500]}")
        return resp.json() if resp.content else None

    def _get(self, cli: httpx.Client, path: str, **params) -> Any:
        try:
            return self._json(cli.get(path, params={k: v for k, v in params.items() if v is not None}))
        except httpx.HTTPError as e:  # pragma: no cover - rede
            raise CalculadoraErro(str(e)) from e

    def _get_opcional(self, cli: httpx.Client, path: str, **params) -> Any | None:
        """GET que devolve None em 404 (ex.: combinação inexistente)."""
        r = cli.get(path, params={k: v for k, v in params.items() if v is not None})
        if r.status_code == 404:
            return None
        return self._json(r)

    # ------------------------------------------------------------ saúde
    def versao(self) -> dict[str, Any]:
        return {
            "regime_geral": self._get(self.rg, "/calculadora/dados-abertos/versao"),
            "simples_nacional": self._get(self.sn, "/versao"),
        }

    # ------------------------------------------------------------ cálculo
    def calcular_regime_geral(self, operacao: dict[str, Any]) -> ResultadoCalculo:
        """POST /calculadora/observabilidade/regime-geral (erros por item, não interrompe)."""
        bruto = self._json(self.rg.post("/calculadora/observabilidade/regime-geral", json=operacao), (200, 422))
        return self._parse_observabilidade(bruto)

    def calcular_simples(self, operacao: dict[str, Any]) -> ResultadoCalculo:
        """POST /calculadora/observabilidade/simples-nacional.

        Cada item exige cAtivSN, cClassTrib, ncm/nbs, baseCalculo, valorImpostoSeletivo e as alíquotas
        efetivas do Simples (pIBSSN, pCBSSN), que dependem da faixa de receita da empresa.
        """
        bruto = self._json(self.sn.post("/calculadora/observabilidade/simples-nacional", json=operacao), (200, 422))
        return self._parse_observabilidade(bruto)

    @staticmethod
    def _parse_observabilidade(bruto: dict[str, Any]) -> ResultadoCalculo:
        itens = []
        for obj in bruto.get("objetos", []):
            n = obj.get("nObj")
            erros = [
                ErroItem(n, e.get("code") or e.get("codigo", ""), e.get("title") or e.get("titulo", ""),
                         e.get("detail") or e.get("detalhe", ""), e.get("pointer"))
                for e in obj.get("erros") or []
            ]
            itens.append(ResultadoItem(n, obj.get("estadoItem", ""), obj.get("tribCalc") or {}, erros,
                                       obj.get("motivoEstado")))
        return ResultadoCalculo(itens, bruto.get("total") or {}, bruto)

    def base_calculo_unificada(self, entrada: dict[str, Any]) -> dict[str, Any]:
        return self._json(self.rg.post("/calculadora/base-calculo/base-calculo-unificada", json=entrada))

    def descrever_erro(self, codigo: str) -> dict[str, Any]:
        cli = self.sn if codigo.upper().startswith("VSN") else self.rg
        path = ("/calculadora/observabilidade/simples-nacional/erros" if cli is self.sn
                else "/calculadora/observabilidade/erros")
        return self._get(cli, path, codigo=codigo)

    # ------------------------------------------------------------ XML
    def validar_xml(self, xml: str | bytes, subtipo: str = "nota", tipo: str = "nfe") -> tuple[bool, str]:
        """Valida contra o XSD oficial. subtipo: 'nota' (documento) ou 'grupo' (só tributação)."""
        r = self.rg.post("/calculadora/xml/validate", params={"tipo": tipo, "subtipo": subtipo},
                         content=xml if isinstance(xml, bytes) else xml.encode(),
                         headers={"Content-Type": "application/xml"})
        if r.status_code == 200:
            return True, ""
        if r.status_code in (400, 422):
            return False, r.text
        raise CalculadoraErro(f"validate -> {r.status_code}: {r.text[:500]}")

    def gerar_xml_grupo(self, resultado_regime_geral: dict[str, Any], tipo: str = "nfe") -> str:
        """Gera o XML do grupo IBSCBS a partir da resposta de POST /regime-geral (não da observabilidade)."""
        r = self.rg.post("/calculadora/xml/generate", params={"tipo": tipo}, json=resultado_regime_geral)
        if r.status_code != 200:
            raise CalculadoraErro(f"generate -> {r.status_code}: {r.text[:500]}")
        return r.text

    # ------------------------------------------------------------ dados abertos
    _DA = "/calculadora/dados-abertos"

    def situacoes_tributarias(self, data: date | str) -> list[dict]:
        return self._get(self.rg, f"{self._DA}/situacoes-tributarias/cbs-ibs", data=_iso(data))

    def classificacoes_tributarias(self, data: date | str) -> list[dict]:
        return self._get(self.rg, f"{self._DA}/classificacoes-tributarias/cbs-ibs", data=_iso(data))

    def classificacao(self, cclass_trib: str, data: date | str) -> dict | None:
        return self._get_opcional(self.rg, f"{self._DA}/classificacoes-tributarias/cbs-ibs/class-trib/{cclass_trib}",
                                  data=_iso(data))

    def classificacao_no_dfe(self, cclass_trib: str, data: date | str, sigla_dfe: str = "NFe") -> dict | None:
        return self._get_opcional(self.rg, f"{self._DA}/classificacoes-tributarias/cbs-ibs/{sigla_dfe}/{cclass_trib}",
                                  data=_iso(data))

    def ncm(self, ncm: str, data: date | str) -> dict | None:
        return self._get_opcional(self.rg, f"{self._DA}/ncm", ncm=ncm, data=_iso(data))

    def ncm_aplicavel(self, cclass_trib: str, ncm: str, data: date | str) -> bool:
        """True se a NCM é aceita para a cClassTrib na data (a API responde {"valido": bool})."""
        r = self._get_opcional(self.rg, f"{self._DA}/classificacoes-tributarias/ncm-aplicavel",
                               cClassTrib=cclass_trib, ncm=ncm, dataOcorrenciaFatoGerador=_iso(data))
        return bool(r and r.get("valido"))

    def atividades_simples(self, data: date | str, tp_doc: str | None = "55",
                           cclass_trib: str | None = None) -> list[dict]:
        return self._get(self.sn, "/calculadora/simples-nacional/atividades", data=_iso(data), tpDoc=tp_doc,
                         cClassTrib=cclass_trib)

    def atividade_simples(self, codigo: str, data: date | str, tp_doc: str | None = "55",
                          cclass_trib: str | None = None) -> dict | None:
        return self._get_opcional(self.sn, f"/calculadora/simples-nacional/atividades/{codigo}", data=_iso(data),
                                  tpDoc=tp_doc, cClassTrib=cclass_trib)

    def atividade_admitida(self, codigo: str, data: date | str, tp_doc: str = "55",
                           cclass_trib: str | None = None) -> bool:
        """True se o cAtivSN existe, é admitido no documento e (se informada) é compatível com a cClassTrib.

        A API responde 200 mesmo para atividade de outro documento (ex.: 07 só vale em NFS-e); o que decide são
        os campos admissivelNoDocumento e compativelComClassTrib.
        """
        a = self.atividade_simples(codigo, data, tp_doc, cclass_trib)
        if not a or not a.get("admissivelNoDocumento", True):
            return False
        return a.get("compativelComClassTrib", True) is not False


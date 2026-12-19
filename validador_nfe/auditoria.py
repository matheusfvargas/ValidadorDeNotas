"""Auditoria de cadastro de produtos (IBS/CBS) com catálogo pré-mapeado.

O cliente não precisa montar uma planilha fiscal própria. Entradas aceitas (podem ser combinadas):
  * XMLs de NF-e já emitidas: o cadastro é extraído dos itens (cProd, xProd, GTIN, NCM, CST, cClassTrib);
  * CSV/XLSX com qualquer subconjunto das colunas codigo, descricao, gtin, ncm, cst, cclasstrib, cativsn
    (uma lista só de GTINs também serve).

Para cada produto:
  1. GTIN: confere o dígito verificador e, se houver fonte configurada, busca descrição/NCM/CEST
     (SEFAZ CCG com o certificado do cliente e/ou Cosmos) para completar ou conferir a NCM.
  2. NCM: precisa existir na data (base da calculadora oficial); marca Imposto Seletivo.
  3. cClassTrib: deve existir, ser permitida em NF-e, ter o CST correspondente e aceitar a NCM.
  4. Sugestão: compara a NCM com os anexos da LC 214/2025 que a calculadora oficial conhece. NCM em
     algum anexo gera candidatas (alíquota zero, redução de 60%...); sem anexo, sugere 000001.

Saída: relatório (texto/JSON) com códigos AC-xxx e um CSV de catálogo sugerido para o ERP.

Limitação: classificações sem anexo de NCM (ex.: dependentes só do destinatário ou da operação) aceitam
qualquer NCM e por isso não entram nas candidatas; elas continuam sendo validadas quando informadas.
"""
from __future__ import annotations

import csv
import io
import json
import unicodedata
from dataclasses import asdict, dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Iterable

from .calculadora import Calculadora, CalculadoraErro
from .fontes_gtin import FonteGTIN, InfoGTIN, gtin_valido
from .nfe import ler_nfe

ERRO, AVISO, INFO = "ERRO", "AVISO", "INFO"
NCM_SONDA = "99999999"  # NCM inexistente: classificação que a rejeita tem anexo de NCM
CLASSIF_PADRAO = ("000", "000001")
# Benefícios que não têm anexo de NCM na base oficial, mas dependem de um requisito do produto.
# (prefixo da NCM, cClassTrib, condição). A primeira da lista vira a sugestão.
REGRAS_SEM_ANEXO = [
    ("3002", "200053", "medicamento registrado na Anvisa classificado como soro ou vacina"),
    ("30", "200032", "medicamento registrado na Anvisa (ou manipulado)"),
    ("30", "200009", "medicamento registrado na Anvisa e sujeito à alíquota zero"),
]
_CONDICIONAL = ("administração pública", "administracao publica", "órgãos", "orgaos", "entidades",
                "imunes", "diferimento", "governo")


# ---------------------------------------------------------------------------------------------- dados
@dataclass
class Produto:
    codigo: str | None = None
    descricao: str | None = None
    gtin: str | None = None
    ncm: str | None = None
    cst: str | None = None
    cclass_trib: str | None = None
    c_ativ_sn: str | None = None
    cfop: str | None = None
    csosn: str | None = None
    crt: str | None = None                # do emitente (XML); 1/2 = Simples Nacional
    uf_emit: str | None = None
    origem: str = ""                      # arquivo de onde veio
    variantes: set[tuple] = field(default_factory=set, repr=False)  # (ncm, cst, cClassTrib) vistos nas notas

    @property
    def chave(self) -> str:
        return self.codigo or self.gtin or self.descricao or "?"


@dataclass
class Candidata:
    cclass_trib: str
    cst: str
    descricao: str
    tratamento: str
    reducao: float
    condicional: bool  # depende do comprador ou da operação (ex.: órgão público, diferimento)
    condicao: str | None = None  # requisito do produto que a NCM não prova (ex.: registro na Anvisa)


@dataclass
class Achado:
    severidade: str
    codigo: str
    mensagem: str
    informado: str | None = None
    esperado: str | None = None


@dataclass
class ResultadoProduto:
    produto: Produto
    ncm: str | None = None                # NCM usada na análise (cadastro ou fonte do GTIN)
    info_gtin: InfoGTIN | None = None
    imposto_seletivo: bool = False
    candidatas: list[Candidata] = field(default_factory=list)
    sugestao: tuple[str, str] | None = None  # (CST, cClassTrib)
    precisa_confirmar: bool = False
    simples: bool = False                 # regras do Simples Nacional aplicadas
    sugestao_cativsn: str | None = None
    cativsn_motivo: str | None = None
    cativsn_confirmar: bool = False
    achados: list[Achado] = field(default_factory=list)

    def add(self, *a, **kw):
        self.achados.append(Achado(*a, **kw))

    @property
    def ok(self) -> bool:
        return not any(a.severidade == ERRO for a in self.achados)


@dataclass
class RelatorioAuditoria:
    data_referencia: str
    fonte_gtin: str | None
    resultados: list[ResultadoProduto] = field(default_factory=list)
    avisos_fonte: list[str] = field(default_factory=list)

    @property
    def aprovado(self) -> bool:
        return all(r.ok for r in self.resultados)

    def resumo(self) -> dict[str, int]:
        return {
            "produtos": len(self.resultados),
            "com_erro": sum(not r.ok for r in self.resultados),
            "precisa_confirmar": sum(r.precisa_confirmar for r in self.resultados),
            "imposto_seletivo": sum(r.imposto_seletivo for r in self.resultados),
            "simples": sum(r.simples for r in self.resultados),
        }

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        for r in d["resultados"]:
            r["produto"].pop("variantes", None)
        d["resumo"], d["aprovado"] = self.resumo(), self.aprovado
        return d

    def to_json(self, **kw) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, default=str, **kw)

    def texto(self) -> str:
        s = self.resumo()
        linhas = [f"Auditoria de cadastro  |  data ref. {self.data_referencia}  |  fonte GTIN: {self.fonte_gtin or '-'}",
                  f"{s['produtos']} produtos, {s['com_erro']} com erro, {s['precisa_confirmar']} para confirmar, "
                  f"{s['imposto_seletivo']} com Imposto Seletivo"]
        for a in self.avisos_fonte:
            linhas.append(f"  [AVISO] fonte GTIN: {a}")
        for r in self.resultados:
            p = r.produto
            sug = f"{r.sugestao[0]}/{r.sugestao[1]}" if r.sugestao else "-"
            marca = " (confirmar)" if r.precisa_confirmar else ""
            sn = ""
            if r.simples:
                sn = f"  cAtivSN {r.sugestao_cativsn or '-'}" + (" (confirmar)" if r.cativsn_confirmar else "")
            linhas.append(f"- {p.chave}  {p.descricao or ''}  NCM {r.ncm or '-'}  sugestão {sug}{marca}{sn}")
            for a in sorted(r.achados, key=lambda a: a.severidade != ERRO):
                extra = f" (informado {a.informado or '-'}, esperado {a.esperado})" if a.esperado is not None else ""
                linhas.append(f"    [{a.severidade}] {a.codigo}: {a.mensagem}{extra}")
            if len(r.candidatas) > 1 or (r.candidatas and r.precisa_confirmar):
                for c in r.candidatas:
                    cond = (" [depende do comprador/operação]" if c.condicional
                            else f" [exige: {c.condicao}]" if c.condicao else "")
                    linhas.append(f"      candidata {c.cst}/{c.cclass_trib}: {c.tratamento}: {c.descricao[:90]}{cond}")
        return "\n".join(linhas)

    def catalogo_csv(self) -> str:
        """Catálogo sugerido, pronto para importar no ERP (separador ;)."""
        buf = io.StringIO()
        w = csv.writer(buf, delimiter=";")
        w.writerow(["codigo", "descricao", "gtin", "ncm_cadastro", "ncm_sugerida", "fonte_ncm", "cest",
                    "cst_atual", "cclasstrib_atual", "cst_sugerido", "cclasstrib_sugerida", "precisa_confirmar",
                    "candidatas", "imposto_seletivo", "cativsn_atual", "cativsn_sugerido", "cativsn_motivo", "erros"])
        for r in self.resultados:
            p, g = r.produto, r.info_gtin
            w.writerow([
                p.codigo or "", p.descricao or (g.descricao if g else "") or "", p.gtin or "", p.ncm or "",
                r.ncm or "", (g.fonte if g and g.encontrado else "cadastro") if r.ncm else "",
                ",".join(g.cest) if g else "", p.cst or "", p.cclass_trib or "",
                r.sugestao[0] if r.sugestao else "", r.sugestao[1] if r.sugestao else "",
                "sim" if r.precisa_confirmar else "não",
                " ".join(f"{c.cst}/{c.cclass_trib}" for c in r.candidatas),
                "sim" if r.imposto_seletivo else "não",
                p.c_ativ_sn or "", r.sugestao_cativsn or "", r.cativsn_motivo or "",
                " ".join(a.codigo for a in r.achados if a.severidade == ERRO),
            ])
        return buf.getvalue()


# -------------------------------------------------------------------------------------------- leitura
def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()
    return "".join(ch for ch in s if ch.isalnum())


_COLUNAS = {
    "codigo": {"codigo", "cprod", "sku", "codproduto", "codigoproduto", "id"},
    "descricao": {"descricao", "xprod", "produto", "nome", "descricaoproduto"},
    "gtin": {"gtin", "ean", "cean", "codigobarras", "codbarras", "ean13", "gtinean"},
    "ncm": {"ncm", "codigoncm"},
    "cst": {"cst", "cstibscbs", "cstibs"},
    "cclass_trib": {"cclasstrib", "classtrib", "classificacaotributaria", "cclass"},
    "c_ativ_sn": {"cativsn", "atividadesn"},
    "cfop": {"cfop"},
    "csosn": {"csosn"},
}


def _digitos(v: Any) -> str | None:
    if v is None:
        return None
    s = str(v).strip()
    if s.endswith(".0"):  # número vindo do Excel
        s = s[:-2]
    s = "".join(ch for ch in s if ch.isdigit())
    return s or None


def _produto_de_linha(linha: dict[str, Any], origem: str) -> Produto | None:
    campos = {}
    for k, v in linha.items():
        if k is None:
            continue
        nk = _norm(str(k))
        for campo, aliases in _COLUNAS.items():
            if nk in aliases:
                campos[campo] = v
    if not any(campos.values()):
        return None
    txt = lambda c: (str(campos[c]).strip() or None) if campos.get(c) not in (None, "") else None
    return Produto(codigo=txt("codigo"), descricao=txt("descricao"), gtin=_digitos(campos.get("gtin")),
                   ncm=_digitos(campos.get("ncm")), cst=_digitos(campos.get("cst")),
                   cclass_trib=_digitos(campos.get("cclass_trib")), c_ativ_sn=_digitos(campos.get("c_ativ_sn")),
                   cfop=_digitos(campos.get("cfop")), csosn=_digitos(campos.get("csosn")), origem=origem)


def ler_planilha(caminho: str | Path) -> list[Produto]:
    caminho = Path(caminho)
    if caminho.suffix.lower() in (".xlsx", ".xlsm"):
        try:
            import openpyxl
        except ImportError as e:  # pragma: no cover
            raise RuntimeError("Para ler .xlsx instale 'openpyxl' (pip install openpyxl)") from e
        ws = openpyxl.load_workbook(caminho, read_only=True, data_only=True).active
        linhas = ws.iter_rows(values_only=True)
        cab = [str(c or "") for c in next(linhas)]
        registros = [dict(zip(cab, l)) for l in linhas]
    else:
        texto = caminho.read_text(encoding="utf-8-sig")
        primeira = texto.splitlines()[0] if texto else ""
        if not any(_norm(c) in set().union(*_COLUNAS.values()) for c in primeira.replace(";", ",").split(",")):
            # lista simples de GTINs, um por linha, sem cabeçalho
            registros = [{"gtin": l} for l in texto.splitlines() if l.strip()]
        else:
            sep = ";" if primeira.count(";") >= primeira.count(",") else ","
            registros = list(csv.DictReader(io.StringIO(texto), delimiter=sep))
    return [p for r in registros if (p := _produto_de_linha(r, caminho.name))]


def ler_xmls(caminhos: Iterable[str | Path]) -> list[Produto]:
    """Extrai o cadastro dos itens das notas. Um produto por cProd (ou GTIN)."""
    produtos: dict[str, Produto] = {}
    for c in caminhos:
        nfe = ler_nfe(Path(c))
        for it in nfe.itens:
            gtin = it.gtin or it.gtin_trib
            chave = it.c_prod or gtin or it.x_prod
            cst = it.ibscbs.cst if it.ibscbs else None
            ct = it.ibscbs.cclass_trib if it.ibscbs else None
            p = produtos.get(chave)
            if p is None:
                p = produtos[chave] = Produto(it.c_prod, it.x_prod, gtin, it.ncm, cst, ct, it.c_ativ_sn, it.cfop,
                                              it.csosn, nfe.crt, nfe.uf_emit, origem=Path(c).name)
            else:  # última nota completa o que faltava
                p.gtin, p.ncm = p.gtin or gtin, p.ncm or it.ncm
                p.cst, p.cclass_trib = p.cst or cst, p.cclass_trib or ct
                p.c_ativ_sn, p.cfop, p.csosn = p.c_ativ_sn or it.c_ativ_sn, p.cfop or it.cfop, p.csosn or it.csosn
                p.crt, p.uf_emit = nfe.crt or p.crt, nfe.uf_emit or p.uf_emit
            p.variantes.add((it.ncm, cst, ct))
    return list(produtos.values())


def carregar(entradas: Iterable[str | Path]) -> list[Produto]:
    entradas = [Path(e) for e in entradas]
    xmls = [e for e in entradas if e.suffix.lower() == ".xml"]
    produtos = ler_xmls(xmls) if xmls else []
    for e in entradas:
        if e.suffix.lower() != ".xml":
            produtos += ler_planilha(e)
    return produtos


# ------------------------------------------------------------------------------------------- auditor
class AuditorCadastro:
    def __init__(self, calc: Calculadora, fonte_gtin: FonteGTIN | None = None, data_referencia: str | None = None,
                 simples: bool | None = None, uf_emitente: str | None = None):
        """simples: força o regime quando a entrada não traz o CRT (planilha). None = decide pelo CRT do XML
        (1 ou 2) ou pela presença de cAtivSN no cadastro."""
        self.calc = calc
        self.simples = simples
        self.uf_emitente = uf_emitente
        self.fonte = fonte_gtin
        self.data = data_referencia or max(date.today(), date(2027, 1, 1)).isoformat()
        self._classif: dict[str, dict] | None = None
        self._com_anexo: list[str] | None = None
        self._ncm_cache: dict[str, dict | None] = {}
        self._cand_cache: dict[str, list[Candidata]] = {}

    # ---------------------------------------------------------------- base oficial (com cache)
    @property
    def classificacoes_nfe(self) -> dict[str, dict]:
        if self._classif is None:
            todas = self.calc.classificacoes_tributarias(self.data)
            self._classif = {c["codigo"]: c for c in todas
                             if any(t.get("tipo") == 55 for t in c.get("tiposDfeClassificacao") or [])}
        return self._classif

    @property
    def classificacoes_com_anexo(self) -> list[str]:
        """cClassTrib permitidas em NF-e que só aceitam NCMs de um anexo."""
        if self._com_anexo is None:
            self._com_anexo = [c for c in self.classificacoes_nfe
                               if not self.calc.ncm_aplicavel(c, NCM_SONDA, self.data)]
        return self._com_anexo

    def _ncm(self, ncm: str) -> dict | None:
        if ncm not in self._ncm_cache:
            try:
                self._ncm_cache[ncm] = self.calc.ncm(ncm, self.data)
            except CalculadoraErro:
                self._ncm_cache[ncm] = None
        return self._ncm_cache[ncm]

    def candidatas(self, ncm: str) -> list[Candidata]:
        if ncm in self._cand_cache:
            return list(self._cand_cache[ncm])
        out = []
        for ct in self.classificacoes_com_anexo:
            if self.calc.ncm_aplicavel(ct, ncm, self.data):
                c = self.classificacoes_nfe[ct]
                desc = c.get("descricao", "")
                trat = c.get("descricaoTratamentoTributario", "")
                cond = any(k in (desc + " " + trat).lower() for k in _CONDICIONAL)
                out.append(Candidata(ct, ct[:3], desc, trat, float(c.get("percentualReducaoCbs") or 0), cond))
        out.sort(key=lambda c: (c.condicional, -c.reducao, c.cclass_trib))
        regras = []
        for prefixo, ct, condicao in REGRAS_SEM_ANEXO:
            c = self.classificacoes_nfe.get(ct)
            if c and ncm.startswith(prefixo) and ct not in {x.cclass_trib for x in out + regras}:
                regras.append(Candidata(ct, ct[:3], c.get("descricao", ""), c.get("descricaoTratamentoTributario", ""),
                                        float(c.get("percentualReducaoCbs") or 0), False, condicao))
        out = regras + out
        self._cand_cache[ncm] = out
        return list(out)

    # ---------------------------------------------------------------- execução
    def auditar(self, produtos: Iterable[Produto]) -> RelatorioAuditoria:
        rel = RelatorioAuditoria(self.data, getattr(self.fonte, "nome", None))
        for p in produtos:
            rel.resultados.append(self.auditar_produto(p))
        rel.avisos_fonte = sorted(set(getattr(self.fonte, "erros", []) or []))
        return rel

    def auditar_produto(self, p: Produto) -> ResultadoProduto:
        r = ResultadoProduto(p, ncm=p.ncm)
        self._gtin(p, r)
        self._ncm_regras(p, r)
        self._classificacao(p, r)
        self._sugerir(p, r)
        self._simples(p, r)
        self._variantes(p, r)
        return r

    def _gtin(self, p: Produto, r: ResultadoProduto) -> None:
        if not p.gtin:
            if not p.ncm:
                r.add(ERRO, "AC-002", "Produto sem GTIN e sem NCM: não há como classificar")
            return
        if not gtin_valido(p.gtin):
            r.add(ERRO, "AC-001", "GTIN com dígito verificador inválido", informado=p.gtin, esperado="GTIN válido")
            return
        if self.fonte is None:
            return
        info = r.info_gtin = self.fonte.consultar(p.gtin)
        if not info.encontrado:
            r.add(AVISO, "AC-003", f"GTIN não encontrado nas fontes ({info.motivo})")
            return
        if not p.descricao and info.descricao:
            p.descricao = info.descricao
        if info.ncm and not p.ncm:
            r.ncm = info.ncm
            r.add(INFO, "AC-004", f"NCM preenchida pela fonte {info.fonte}", esperado=info.ncm)
        elif info.ncm and p.ncm and info.ncm != p.ncm:
            r.add(AVISO, "AC-011", f"NCM do cadastro difere da NCM informada pelo dono da marca ({info.fonte})",
                  informado=p.ncm, esperado=info.ncm)

    def _ncm_regras(self, p: Produto, r: ResultadoProduto) -> None:
        if not r.ncm:
            if p.gtin:
                r.add(ERRO, "AC-010", "NCM ausente e não encontrada pelo GTIN")
            return
        if len(r.ncm) != 8:
            r.add(ERRO, "AC-010", "NCM deve ter 8 dígitos", informado=r.ncm, esperado="8 dígitos")
            r.ncm = None
            return
        dados = self._ncm(r.ncm)
        if dados is None:
            r.add(ERRO, "AC-010", "NCM inexistente na data de referência", informado=r.ncm)
            r.ncm = None
            return
        if dados.get("tributadoPeloImpostoSeletivo"):
            r.imposto_seletivo = True
            r.add(INFO, "AC-030", "NCM sujeita ao Imposto Seletivo: a nota precisa do grupo IS")

    def _classificacao(self, p: Produto, r: ResultadoProduto) -> None:
        ct = p.cclass_trib
        if not ct:
            r.add(ERRO, "AC-020", "cClassTrib não cadastrada (obrigatória em NF-e a partir de 2027)")
            return
        classif = self.classificacoes_nfe.get(ct)
        if classif is None:
            existe = ct in {c["codigo"] for c in self.calc.classificacoes_tributarias(self.data)}
            msg = "cClassTrib não permitida em NF-e" if existe else "cClassTrib inexistente na data"
            r.add(ERRO, "AC-021", msg, informado=ct)
            return
        if p.cst and p.cst != ct[:3]:
            r.add(ERRO, "AC-024", "CST incompatível com a cClassTrib (os 3 primeiros dígitos devem ser o CST)",
                  informado=p.cst, esperado=ct[:3])
        if r.ncm and not self.calc.ncm_aplicavel(ct, r.ncm, self.data):
            r.add(ERRO, "AC-022", f"NCM {r.ncm} não consta do anexo exigido pela cClassTrib {ct}", informado=ct)

    def _sugerir(self, p: Produto, r: ResultadoProduto) -> None:
        if not r.ncm:
            return
        r.candidatas = self.candidatas(r.ncm)
        incondicionais = [c for c in r.candidatas if not c.condicional]
        if incondicionais:
            melhor = incondicionais[0]
            r.sugestao = (melhor.cst, melhor.cclass_trib)
            r.precisa_confirmar = len(incondicionais) > 1 or melhor.condicao is not None
        else:
            r.sugestao = CLASSIF_PADRAO
            r.precisa_confirmar = bool(r.candidatas)  # só há benefícios condicionais
        ct = p.cclass_trib
        if not ct or any(a.codigo in ("AC-021", "AC-022") for a in r.achados):
            return
        if ct == "000001" and incondicionais:
            r.add(AVISO, "AC-023", "NCM tem benefício possível (anexo da LC 214 ou regra de produto), mas o "
                  "cadastro usa tributação integral: possível imposto pago a mais", informado=ct,
                  esperado=r.sugestao[1])
        elif ct != r.sugestao[1] and not r.precisa_confirmar and ct in self.classificacoes_com_anexo \
                and ct not in {c.cclass_trib for c in r.candidatas}:
            r.add(AVISO, "AC-025", "cClassTrib diferente da sugerida pela base oficial", informado=ct,
                  esperado=r.sugestao[1])

    # ---------------------------------------------------------------- Simples Nacional
    def _eh_simples(self, p: Produto) -> bool:
        if p.crt:
            return p.crt in ("1", "2")
        if self.simples is not None:
            return self.simples
        return bool(p.c_ativ_sn)

    def atividades_nfe(self, cclass_trib: str | None) -> dict[str, dict]:
        """Atividades do Simples admitidas em NF-e e compatíveis com a cClassTrib (cache por cClassTrib)."""
        cache = self.__dict__.setdefault("_ativ_cache", {})
        if cclass_trib not in cache:
            try:
                lista = self.calc.atividades_simples(self.data, "55", cclass_trib)
            except CalculadoraErro:
                lista = []
            cache[cclass_trib] = {a["codigo"]: a for a in lista if a.get("admissivelNoDocumento")
                                  and a.get("compativelComClassTrib", True) is not False}
        return cache[cclass_trib]

    def sugerir_cativsn(self, p: Produto, cclass_trib: str | None) -> tuple[str | None, str, bool]:
        """(cAtivSN, motivo, precisa_confirmar). Só considera as atividades que a calculadora admite em NF-e
        para a cClassTrib: 01 revenda/industrialização, 02 sem ICMS, 03/04 ZFM e 90 não tributável."""
        ok = self.atividades_nfe(cclass_trib)
        if not ok:
            return None, "nenhuma atividade do Simples admitida para a cClassTrib", True
        sem_icms = p.csosn in ("300", "400")  # imune / não tributada pelo Simples
        cfop = p.cfop or ""
        producao_propria = cfop[1:] in ("101", "103", "105", "109", "111", "116", "122", "124", "125", "401")
        uf = p.uf_emit or self.uf_emitente
        if "90" in ok and cclass_trib and cclass_trib[:3] in ("410", "620"):
            return "90", "cClassTrib de operação não tributável", True
        if uf == "AM" and producao_propria:
            cod = "04" if sem_icms else "03"
            if cod in ok:
                return cod, "industrialização própria no AM: só vale com incentivo da Zona Franca de Manaus", True
        if sem_icms and "02" in ok:
            return "02", f"CSOSN {p.csosn}: operação sem incidência de ICMS", True
        if "01" in ok:
            return "01", "revenda ou venda de mercadoria industrializada pelo contribuinte", False
        cod = sorted(ok)[0]
        return cod, ok[cod].get("descricao", ""), True

    def _simples(self, p: Produto, r: ResultadoProduto) -> None:
        r.simples = self._eh_simples(p)
        if not r.simples:
            return
        ct = p.cclass_trib if p.cclass_trib in self.classificacoes_nfe else (r.sugestao[1] if r.sugestao else None)
        r.sugestao_cativsn, r.cativsn_motivo, r.cativsn_confirmar = self.sugerir_cativsn(p, ct)
        if not p.c_ativ_sn:
            r.add(ERRO, "AC-041", "cAtivSN não cadastrado (obrigatório por item no Simples Nacional)",
                  esperado=r.sugestao_cativsn)
            return
        try:
            ok = self.calc.atividade_admitida(p.c_ativ_sn, self.data, "55", p.cclass_trib)
        except CalculadoraErro:
            ok = False
        if not ok:
            r.add(ERRO, "AC-040", "cAtivSN inexistente, não admitido em NF-e ou incompatível com a cClassTrib",
                  informado=p.c_ativ_sn, esperado=r.sugestao_cativsn)
        elif r.sugestao_cativsn and p.c_ativ_sn != r.sugestao_cativsn and not r.cativsn_confirmar:
            r.add(AVISO, "AC-042", f"cAtivSN diferente do sugerido ({r.cativsn_motivo})", informado=p.c_ativ_sn,
                  esperado=r.sugestao_cativsn)

    def _variantes(self, p: Produto, r: ResultadoProduto) -> None:
        ncms = {n for n, _, _ in p.variantes if n}
        classifs = {(c, t) for _, c, t in p.variantes if c or t}  # notas sem grupo IBSCBS não contam
        if len(ncms) > 1 or len(classifs) > 1:
            vs = ", ".join(f"NCM {n or '-'} CST {c or '-'} cClassTrib {t or '-'}" for n, c, t in sorted(
                p.variantes, key=lambda v: tuple(x or "" for x in v)))
            r.add(AVISO, "AC-050", f"Mesmo produto emitido com classificações diferentes nas notas: {vs}")


def auditar(entradas: Iterable[str | Path], calc: Calculadora | None = None, fonte_gtin: FonteGTIN | None = None,
            data_referencia: str | None = None, simples: bool | None = None,
            uf_emitente: str | None = None) -> RelatorioAuditoria:
    produtos = carregar(entradas)
    if calc is not None:
        return AuditorCadastro(calc, fonte_gtin, data_referencia, simples, uf_emitente).auditar(produtos)
    with Calculadora() as c:
        return AuditorCadastro(c, fonte_gtin, data_referencia, simples, uf_emitente).auditar(produtos)


# ------------------------------------------------------------------------------------------------ CLI
def main(argv=None) -> int:
    """python -m validador_nfe.auditoria notas/*.xml catalogo.csv [--cosmos] [--certificado c.pfx]"""
    import argparse
    import os
    import sys

    from .fontes_gtin import CacheGTIN, CosmosGTIN, FonteEmCadeia, SefazGTIN

    ap = argparse.ArgumentParser(prog="validador_nfe.auditoria", description="Auditoria de cadastro (IBS/CBS)")
    ap.add_argument("entradas", nargs="+", type=Path, help="XMLs de NF-e e/ou CSV/XLSX (ou lista de GTINs)")
    ap.add_argument("--data", help="data de referência AAAA-MM-DD (padrão: hoje, mínimo 2027-01-01)")
    ap.add_argument("--certificado", help="certificado A1 (.pfx/.p12 ou .pem) para a consulta GTIN da SEFAZ")
    ap.add_argument("--senha-certificado", default=os.getenv("CERT_SENHA"), help="ou variável CERT_SENHA")
    ap.add_argument("--cosmos", action="store_true", help="usar o Cosmos (COSMOS_TOKEN) como fonte reserva")
    ap.add_argument("--cache", type=Path, default=Path.home() / ".validador_nfe" / "gtin_cache.json")
    reg = ap.add_mutually_exclusive_group()
    reg.add_argument("--simples", dest="simples", action="store_true", default=None,
                     help="empresa do Simples Nacional (para planilhas; no XML vale o CRT)")
    reg.add_argument("--regime-normal", dest="simples", action="store_false", help="empresa fora do Simples")
    ap.add_argument("--uf", help="UF do emitente, quando a entrada é planilha (usada para a ZFM)")
    ap.add_argument("--json", action="store_true", help="relatório em JSON")
    ap.add_argument("--csv-saida", type=Path, help="grava o catálogo sugerido (CSV ;)")
    a = ap.parse_args(argv)

    fontes = []
    if a.certificado:
        if a.certificado.lower().endswith((".pfx", ".p12")):
            fontes.append(SefazGTIN.de_pfx(a.certificado, a.senha_certificado or ""))
        else:
            fontes.append(SefazGTIN(certificado=a.certificado))
    if a.cosmos:
        fontes.append(CosmosGTIN())
    fonte = None
    if fontes:
        cadeia = FonteEmCadeia(*fontes)
        fonte = CacheGTIN(cadeia, a.cache)
        fonte.erros = cadeia.erros  # type: ignore[attr-defined]

    rel = auditar(a.entradas, fonte_gtin=fonte, data_referencia=a.data, simples=a.simples, uf_emitente=a.uf)
    print(rel.to_json(indent=2) if a.json else rel.texto())
    if a.csv_saida:
        a.csv_saida.parent.mkdir(parents=True, exist_ok=True)
        a.csv_saida.write_text(rel.catalogo_csv(), encoding="utf-8-sig")
    return 0 if rel.aprovado else 1


if __name__ == "__main__":
    raise SystemExit(main())

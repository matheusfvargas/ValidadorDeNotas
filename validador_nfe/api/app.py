"""API FastAPI do validador de NF-e (IBS/CBS) e tela web em /.

Endpoints (documentação interativa em /docs):
  GET  /api/saude                  calculadoras oficiais no ar? (versão das bases)
  POST /api/prevalidacao           um ou mais XMLs de NF-e (multipart, campo "arquivos")
  POST /api/prevalidacao/xml       um XML no corpo (Content-Type: application/xml), pensado para o ERP
  POST /api/auditoria              XMLs, CSV/XLSX ou lista de GTINs (multipart, campo "arquivos")
  POST /api/auditoria/csv          mesmo que acima, devolve o catálogo sugerido em CSV (;)

Configuração por variáveis de ambiente:
  VALIDADOR_API_KEY   se definida, toda rota /api/* (menos /api/saude) exige o cabeçalho X-API-Key
  VALIDADOR_MAX_MB    limite total de upload por requisição (padrão 50)
  CALC_RG_URL / CALC_SN_URL   endereços das calculadoras (padrão localhost:8080 e :8082)
  COSMOS_TOKEN        liga o Cosmos como fonte de NCM por GTIN na auditoria
  CERT_ARQUIVO / CERT_SENHA   certificado A1 do cliente para a consulta GTIN da SEFAZ
"""
from __future__ import annotations

import json
import os
import re
import secrets
import tempfile
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any

import httpx
from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, Security, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.security import APIKeyHeader
from starlette.concurrency import run_in_threadpool

from .. import __doc__ as _doc_pacote
from ..auditoria import AuditorCadastro, RelatorioAuditoria, carregar
from ..calculadora import Calculadora, CalculadoraErro
from ..prevalidacao import Config, PreValidador

ESTATICO = Path(__file__).parent / "static"
EXTENSOES_AUDITORIA = {".xml", ".csv", ".txt", ".xlsx", ".xlsm"}
_DATA = re.compile(r"^\d{4}-\d{2}-\d{2}$")
D_DATA = "AAAA-MM-DD; padrão: hoje, mínimo 2027-01-01"
D_REGIME = "'simples', 'normal' ou vazio (vale o CRT do XML)"
D_UF = "UF do emitente para planilhas (Zona Franca de Manaus)"


# --------------------------------------------------------------------------------------- dependências
def _fonte_gtin_do_ambiente():
    """Monta a cadeia SEFAZ -> Cosmos a partir do ambiente do servidor (None se nada configurado)."""
    from ..fontes_gtin import CacheGTIN, CosmosGTIN, FonteEmCadeia, SefazGTIN

    fontes = []
    cert = os.getenv("CERT_ARQUIVO")
    if cert:
        if cert.lower().endswith((".pfx", ".p12")):
            fontes.append(SefazGTIN.de_pfx(cert, os.getenv("CERT_SENHA", "")))
        else:
            fontes.append(SefazGTIN(certificado=cert))
    if os.getenv("COSMOS_TOKEN"):
        fontes.append(CosmosGTIN())
    if not fontes:
        return None
    cadeia = FonteEmCadeia(*fontes)
    fonte = CacheGTIN(cadeia, Path.home() / ".validador_nfe" / "gtin_cache.json")
    fonte.erros = cadeia.erros  # type: ignore[attr-defined]
    return fonte


class Estado:
    """Recursos compartilhados entre requisições: cliente das calculadoras e auditores com cache da base."""

    def __init__(self, calc: Calculadora, fonte_gtin=None):
        self.calc = calc
        self.fonte_gtin = fonte_gtin
        self._auditores: dict[tuple, AuditorCadastro] = {}
        self._lock = threading.Lock()

    def auditor(self, data: str | None, simples: bool | None, uf: str | None) -> AuditorCadastro:
        """Reaproveita as consultas à base oficial (classificações, anexos, NCMs) feitas para a mesma data."""
        base = AuditorCadastro(self.calc, self.fonte_gtin, data)
        with self._lock:
            cache = self._auditores.setdefault((base.data,), base)
        a = AuditorCadastro(self.calc, self.fonte_gtin, base.data, simples, uf)
        # compartilha os caches da base (são só leitura depois de preenchidos)
        a._classif, a._com_anexo = cache.classificacoes_nfe, cache.classificacoes_com_anexo
        a._ncm_cache, a._cand_cache = cache._ncm_cache, cache._cand_cache
        return a


def estado(request: Request) -> Estado:
    return request.app.state.validador


def exigir_chave(chave: Annotated[str | None, Security(APIKeyHeader(name="X-API-Key", auto_error=False))]):
    esperada = os.getenv("VALIDADOR_API_KEY")
    if esperada and not (chave and secrets.compare_digest(chave, esperada)):
        raise HTTPException(401, "Cabeçalho X-API-Key ausente ou inválido")


def _limite_bytes() -> int:
    return int(float(os.getenv("VALIDADOR_MAX_MB", "50")) * 1024 * 1024)


def _validar_data(data: str | None) -> str | None:
    data = (data or "").strip() or None
    if data and not _DATA.match(data):
        raise HTTPException(422, "data deve estar no formato AAAA-MM-DD")
    return data


async def _ler_arquivos(arquivos: list[UploadFile]) -> list[tuple[str, bytes]]:
    if not arquivos:
        raise HTTPException(422, "Envie ao menos um arquivo no campo 'arquivos'")
    total, limite, out = 0, _limite_bytes(), []
    for f in arquivos:
        dados = await f.read()
        total += len(dados)
        if total > limite:
            raise HTTPException(413, f"Upload acima de {limite // (1024 * 1024)} MB")
        out.append((Path(f.filename or "arquivo").name, dados))
    return out


def _json(obj_json: str) -> Any:
    """Relatórios já sabem se serializar (Decimal, dataclasses); reaproveita o to_json deles."""
    return json.loads(obj_json)


def _calc_fora(e: Exception) -> HTTPException:
    return HTTPException(503, f"Calculadora oficial indisponível ou com erro: {e}")


# --------------------------------------------------------------------------------------------- app
def criar_app(calc: Calculadora | None = None, fonte_gtin=None) -> FastAPI:
    @asynccontextmanager
    async def ciclo(app: FastAPI):
        proprio = calc is None
        c = calc or Calculadora()
        fonte = _fonte_gtin_do_ambiente() if fonte_gtin is None else (fonte_gtin or None)  # False = sem fonte
        app.state.validador = Estado(c, fonte)
        try:
            yield
        finally:
            if proprio:
                c.close()

    app = FastAPI(title="Validador de NF-e (IBS/CBS)", version="0.4.0", lifespan=ciclo,
                  description=(_doc_pacote or "") + " Pré-validação de notas e auditoria de cadastro usando as "
                  "calculadoras oficiais da Receita (LC 214/2025).")
    protegido = [Depends(exigir_chave)]

    # ------------------------------------------------------------------ tela
    @app.get("/", include_in_schema=False)
    def tela():
        return FileResponse(ESTATICO / "index.html")

    # ------------------------------------------------------------------ saúde
    @app.get("/api/saude", tags=["geral"])
    def saude(est: Estado = Depends(estado)):
        try:
            versoes = est.calc.versao()
        except (CalculadoraErro, httpx.HTTPError) as e:
            return JSONResponse({"ok": False, "erro": str(e)}, status_code=503)
        return {"ok": True, "calculadoras": versoes, "fonte_gtin": getattr(est.fonte_gtin, "nome", None),
                "exige_chave": bool(os.getenv("VALIDADOR_API_KEY"))}

    # ------------------------------------------------------------------ pré-validação
    def _config(data, classificacao, aliquotas_sn) -> Config:
        cfg = Config(data_referencia=_validar_data(data))
        if classificacao:
            partes = classificacao.strip().split(":")
            if len(partes) != 2 or not all(p.isdigit() for p in partes):
                raise HTTPException(422, "classificacao deve ser CST:cClassTrib, ex.: 000:000001")
            cfg.classificacao_por_ncm["*"] = (partes[0], partes[1])
        if aliquotas_sn:
            partes = aliquotas_sn.strip().replace(",", ".").split(":")
            try:
                [float(p) for p in partes]
            except ValueError:
                partes = []
            if len(partes) != 2:
                raise HTTPException(422, "aliquotas_sn deve ser pIBSSN:pCBSSN, ex.: 0.10:2.50")
            cfg.aliquotas_sn = (partes[0], partes[1])
        return cfg

    def _validar_um(est: Estado, nome: str, dados: bytes, cfg: Config) -> dict[str, Any]:
        try:
            rel = PreValidador(est.calc, cfg).validar(dados)
        except (CalculadoraErro, httpx.HTTPError) as e:
            raise _calc_fora(e) from e
        except Exception as e:  # XML ilegível, sem <NFe>, etc.: erro só deste arquivo
            return {"arquivo": nome, "aprovada": False, "erro": f"Não foi possível ler a NF-e: {e}"}
        return {"arquivo": nome, **_json(rel.to_json())}

    @app.post("/api/prevalidacao", tags=["pré-validação"], dependencies=protegido)
    async def prevalidar(
        arquivos: Annotated[list[UploadFile], File(description="XMLs de NF-e (nfeProc ou NFe)")],
        data: Annotated[str | None, Form(description="AAAA-MM-DD; padrão: dhEmi da nota")] = None,
        classificacao: Annotated[str | None, Form(description="CST:cClassTrib para itens sem grupo IBSCBS")] = None,
        aliquotas_sn: Annotated[str | None, Form(description="pIBSSN:pCBSSN do optante do Simples")] = None,
        est: Estado = Depends(estado),
    ):
        cfg = _config(data, classificacao, aliquotas_sn)
        lidos = await _ler_arquivos(arquivos)
        notas = [await run_in_threadpool(_validar_um, est, nome, dados, cfg) for nome, dados in lidos]
        return {"total": len(notas), "aprovadas": sum(bool(n.get("aprovada")) for n in notas), "notas": notas}

    @app.post("/api/prevalidacao/xml", tags=["pré-validação"], dependencies=protegido,
              openapi_extra={"requestBody": {"required": True, "content": {"application/xml": {
                  "schema": {"type": "string"}}}}})
    async def prevalidar_xml(request: Request, data: str | None = None, classificacao: str | None = None,
                             aliquotas_sn: str | None = None, est: Estado = Depends(estado)):
        """Para o ERP: envia o XML no corpo e recebe o relatório. HTTP 200 sempre que a nota foi analisada;
        veja o campo `aprovada`. Use os parâmetros de query para data, classificação e alíquotas do Simples."""
        cfg = _config(data, classificacao, aliquotas_sn)
        dados = await request.body()
        if not dados.strip():
            raise HTTPException(422, "Corpo vazio: envie o XML da NF-e")
        if len(dados) > _limite_bytes():
            raise HTTPException(413, "XML grande demais")
        r = await run_in_threadpool(_validar_um, est, "corpo.xml", dados, cfg)
        if "erro" in r:
            raise HTTPException(422, r["erro"])
        r.pop("arquivo")
        return r

    # ------------------------------------------------------------------ auditoria
    def _auditar(est: Estado, lidos: list[tuple[str, bytes]], data, simples, uf) -> RelatorioAuditoria:
        with tempfile.TemporaryDirectory(prefix="auditoria-") as tmp:
            caminhos = []
            for i, (nome, dados) in enumerate(lidos):
                ext = Path(nome).suffix.lower()
                if ext not in EXTENSOES_AUDITORIA:
                    raise HTTPException(422, f"{nome}: formato não aceito (use XML, CSV, TXT ou XLSX)")
                destino = Path(tmp) / f"{i:04d}_{nome}"
                destino.write_bytes(dados)
                caminhos.append(destino)
            try:
                produtos = carregar(caminhos)
            except Exception as e:
                raise HTTPException(422, f"Não foi possível ler as entradas: {e}") from e
            for p in produtos:  # tira o prefixo usado para evitar colisão de nomes
                p.origem = re.sub(r"^\d{4}_", "", p.origem)
        if not produtos:
            raise HTTPException(422, "Nenhum produto encontrado nas entradas")
        try:
            return est.auditor(data, simples, uf).auditar(produtos)
        except (CalculadoraErro, httpx.HTTPError) as e:
            raise _calc_fora(e) from e

    async def _auditoria(arquivos, data, regime, uf, est) -> RelatorioAuditoria:
        simples = {"simples": True, "normal": False, "": None, None: None}.get(regime)
        if regime not in ("simples", "normal", "", None):
            raise HTTPException(422, "regime deve ser 'simples', 'normal' ou vazio (decide pelo CRT do XML)")
        uf = (uf or "").strip().upper() or None
        if uf and not re.fullmatch(r"[A-Z]{2}", uf):
            raise HTTPException(422, "uf deve ter duas letras, ex.: AM")
        data = _validar_data(data)
        lidos = await _ler_arquivos(arquivos)
        return await run_in_threadpool(_auditar, est, lidos, data, simples, uf)


    @app.post("/api/auditoria", tags=["auditoria"], dependencies=protegido)
    async def auditoria(
        arquivos: Annotated[list[UploadFile], File(description="XMLs de NF-e, CSV/XLSX ou lista de GTINs")],
        data: Annotated[str | None, Form(description=D_DATA)] = None,
        regime: Annotated[str | None, Form(description=D_REGIME)] = None,
        uf: Annotated[str | None, Form(description=D_UF)] = None,
        est: Estado = Depends(estado),
    ):
        rel = await _auditoria(arquivos, data, regime, uf, est)
        return _json(rel.to_json())

    @app.post("/api/auditoria/csv", tags=["auditoria"], dependencies=protegido,
              response_class=Response, responses={200: {"content": {"text/csv": {}}}})
    async def auditoria_csv(
        arquivos: Annotated[list[UploadFile], File(description="XMLs de NF-e, CSV/XLSX ou lista de GTINs")],
        data: Annotated[str | None, Form(description=D_DATA)] = None,
        regime: Annotated[str | None, Form(description=D_REGIME)] = None,
        uf: Annotated[str | None, Form(description=D_UF)] = None,
        est: Estado = Depends(estado),
    ):
        rel = await _auditoria(arquivos, data, regime, uf, est)
        return Response(("\ufeff" + rel.catalogo_csv()).encode("utf-8"), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": 'attachment; filename="catalogo_sugerido.csv"'})

    return app


app = criar_app()

# Validador de NF-e (IBS/CBS)

Ferramenta em Python que o cliente roda **antes de transmitir** a NF-e, usando as calculadoras
oficiais da Receita Federal (Reforma Tributária do Consumo, LC 214/2025) como motor de cálculo.

## Passo 1: calculadoras + cliente Python (pronto)

```bash
pip install -r requirements.txt
scripts/setup_calculadoras.sh --run      # Java 25; sobe :8080 (regime geral) e :8082 (Simples)
pytest -q                                # testes de integração contra as APIs locais
```

```python
from validador_nfe import Calculadora
with Calculadora() as c:
    r = c.calcular_regime_geral(operacao)          # erros por item, sem derrubar a nota
    for item in r.itens: print(item.numero_item, item.estado, item.erros)
    c.ncm_aplicavel("000001", "84151011", "2027-01-01")   # True/False
    c.validar_xml(xml_nfe, subtipo="nota")             # XSD oficial
```

Variáveis: `CALC_RG_URL` (padrão `http://localhost:8080/api`), `CALC_SN_URL` (padrão `http://localhost:8082/api`).

## Passo 2: pré-validação da NF-e (pronto)

```bash
python -m validador_nfe nota.xml                       # data = dhEmi da nota
python -m validador_nfe nota.xml --data 2027-03-10 --classificacao 000:000001 --xml-sugerido saida/
python -m validador_nfe nota.xml --json                # relatório em JSON; código de saída 1 se houver ERRO
```

| Código | Severidade | O que verifica |
|---|---|---|
| PV-001 | ERRO / INFO | XSD oficial da NF-e (nota sem assinatura vira INFO) |
| PV-003 | INFO | Nota anterior a 2026: IBS/CBS não se aplica |
| PV-010 | ERRO (2027+) / AVISO (2026) | Item sem grupo IBSCBS |
| PV-011 | ERRO | cClassTrib inexistente ou não permitida em NF-e na data |
| PV-012 | ERRO | NCM não vinculada à cClassTrib |
| PV-020 | ERRO | vBC, pCBS, vCBS, pIBSUF, vIBSUF, pIBSMun, vIBSMun ou vIBS diferente do cálculo oficial (tolerância R$ 0,01) |
| PV-031 | ERRO | IBSCBSTot diferente da soma dos itens |
| PV-040/041 | ERRO | Simples: cAtivSN ausente, inválido para NF-e ou incompatível com a cClassTrib do item |
| PV-042 | AVISO | Simples: sem pIBSSN/pCBSSN, item não recalculado |
| REG-xxx / VSN-xxx | ERRO | Erros devolvidos pela calculadora oficial |

A base de cálculo esperada vem do endpoint oficial de base unificada (vProd + frete + seguro + outras − desconto − ICMS − FCP; PIS/COFINS saem a partir de 2027).
Alíquotas nominais de 2027 usadas por padrão: CBS 8,8%, IBS UF 0,05%, IBS Mun 0,05% (ajustáveis em `Config.aliquotas_nominais`).

### O que aprendemos sobre as APIs
- Observabilidade responde HTTP 200 mesmo com itens errados; o estado fica em `estadoItem`
  (`CALCULADO`, `CALCULO_SIMULADO`, `INCONSISTENCIA_ENTRADA`, `NAO_IMPLEMENTADO`, `FALHA_TECNICA`; no Simples também `NAO_CALCULADO`).
- A partir de 2027 o regime geral exige `aliquotasNominais` no pedido (as de referência só existem para 2026).
- O Simples exige `cAtivSN`, `valorImpostoSeletivo` e as alíquotas efetivas `pIBSSN`/`pCBSSN` por item; estas dependem da faixa de receita da empresa e precisam vir do cadastro do cliente.
- `ncm-aplicavel` responde `{"valido": bool}`; base de dados offline V0074 (26/11/2026).
- `ncm-aplicavel` aceita qualquer NCM em classificações sem anexo (ex.: 000001). Por isso o auditor descobre
  quais cClassTrib têm anexo testando uma NCM inexistente (`99999999`): as que a rejeitam têm anexo (16 em NF-e na V0074).
- O build usa o Maven instalado quando existe: o `./mvnw` dos repositórios veio sem o jar do wrapper.

## Passo 3: auditoria de cadastro (pronto)

O cliente não precisa montar planilha fiscal. Entradas aceitas, combináveis:
- **XMLs de NF-e já emitidas**: o cadastro sai dos itens (cProd, xProd, GTIN, NCM, CST, cClassTrib);
- **CSV/XLSX** com qualquer subconjunto das colunas `codigo, descricao, gtin, ncm, cst, cclasstrib, cativsn`
  (nomes flexíveis: `ean`, `cEAN`, `xProd`, `sku`...). Uma lista só de GTINs, um por linha, também serve.

```bash
python -m validador_nfe.auditoria notas/*.xml catalogo.csv --csv-saida catalogo_sugerido.csv
python -m validador_nfe.auditoria gtins.csv --certificado empresa.pfx --cosmos     # completa NCM pelo GTIN
python -m validador_nfe.auditoria catalogo.xlsx --json --data 2027-03-01           # .xlsx precisa de openpyxl
```

Fontes de NCM por GTIN (opcionais, em cadeia, com cache em `~/.validador_nfe/gtin_cache.json`):
1. **SEFAZ, Consulta GTIN do CCG (NT 2022.001)**: oficial e gratuita, devolve descrição, NCM e CEST. Usa o certificado A1
   do próprio cliente (`--certificado`, senha em `CERT_SENHA`; `.pfx` precisa de `cryptography`). Só GTIN 789/790.
2. **Cosmos (Bluesoft)**: reserva paga, `COSMOS_TOKEN` (e `COSMOS_USER_AGENT` se o painel indicar outro).

Ainda não testadas contra os serviços reais (host bloqueado e sem certificado neste ambiente); os testes usam respostas
simuladas no formato da NT e da documentação do Cosmos.

A sugestão de cClassTrib vem da base da calculadora oficial: se a NCM consta de algum anexo da LC 214/2025, as
classificações do anexo viram candidatas (alíquota zero antes de redução de 60%); as que dependem do comprador ou da
operação (órgão público, diferimento) ficam marcadas e não viram sugestão. Medicamentos (capítulo 30) não têm anexo de
NCM na base; para eles há uma regra extra (200032/200009/200053, exige registro na Anvisa). Sem candidata: 000/000001.
Mais de uma candidata ou exigência de produto marca o item como **confirmar**.

| Código | Severidade | O que verifica |
|---|---|---|
| AC-001 | ERRO | GTIN com dígito verificador inválido |
| AC-002 | ERRO | Produto sem GTIN e sem NCM |
| AC-003 | AVISO | GTIN não encontrado nas fontes |
| AC-004 | INFO | NCM preenchida pela fonte do GTIN |
| AC-010 | ERRO | NCM ausente, com tamanho errado ou inexistente na data |
| AC-011 | AVISO | NCM do cadastro diferente da informada pelo dono da marca (SEFAZ/Cosmos) |
| AC-020 | ERRO | cClassTrib não cadastrada |
| AC-021 | ERRO | cClassTrib inexistente ou não permitida em NF-e |
| AC-022 | ERRO | NCM fora do anexo exigido pela cClassTrib |
| AC-023 | AVISO | NCM com benefício possível, mas cadastro em tributação integral (000001) |
| AC-024 | ERRO | CST diferente dos 3 primeiros dígitos da cClassTrib |
| AC-025 | AVISO | cClassTrib com anexo diferente da sugerida |
| AC-030 | INFO | NCM sujeita ao Imposto Seletivo |
| AC-040 | ERRO | Simples: cAtivSN inexistente, só de outro documento (ex.: 07 é NFS-e) ou incompatível com a cClassTrib |
| AC-041 | ERRO | Simples: cAtivSN não cadastrado (vem com o sugerido) |
| AC-042 | AVISO | Simples: cAtivSN diferente do sugerido, quando a sugestão é firme |
| AC-050 | AVISO | Mesmo produto emitido com NCM ou classificação diferentes nas notas |

### Simples Nacional: sugestão de cAtivSN

O regime sai do CRT do emitente no XML (1 ou 2 = Simples; MEI fica de fora, como na pré-validação). Para planilha, use
`--simples` (e `--uf AM` se for o caso); sem a opção, só quem já tem cAtivSN no cadastro é tratado como Simples.
A sugestão parte das atividades que a calculadora do Simples admite em NF-e para a cClassTrib (01, 02, 03, 04 e 90):

| Situação do item | cAtivSN sugerido | Confirmar? |
|---|---|---|
| cClassTrib de não tributação (410xxx, 620xxx) | 90 | sim |
| Emitente no AM e CFOP de produção própria (x101, x103...) | 03 (04 se CSOSN 300/400) | sim, depende do incentivo ZFM |
| CSOSN 300 ou 400 (sem incidência de ICMS) | 02 | sim |
| Demais casos | 01 (revenda ou industrialização própria) | não |

Colunas opcionais da planilha para isso: `cativsn`, `cfop`, `csosn`. A API do Simples responde 200 até para atividade de
outro documento; o que vale são os campos `admissivelNoDocumento` e `compativelComClassTrib`
(`Calculadora.atividade_admitida`). A pré-validação (PV-041) passou a usar a mesma regra.

Pendente: alíquotas efetivas `pIBSSN`/`pCBSSN` a partir do PGDAS de dois meses antes, enviado pelo cliente.

O CSV de saída (`;`, UTF-8 com BOM para abrir no Excel) traz NCM atual e sugerida, fonte, CEST, CST/cClassTrib atual e
sugerida, candidatas, Imposto Seletivo, cAtivSN atual e sugerido e os códigos de erro, pronto para revisar e importar no ERP.

## Passo 4: API FastAPI e tela web (pronto)

```bash
pip install -r requirements.txt
python -m validador_nfe.api --host 0.0.0.0 --port 8000    # tela em http://localhost:8000, docs em /docs
```

A tela web (para quem não integra) tem duas abas: **Pré-validação** (arrasta XMLs, mostra os achados por nota e
baixa o grupo IBSCBS sugerido) e **Auditoria de cadastro** (arrasta XMLs/CSV/XLSX/lista de GTINs, filtra por erro ou
"confirmar" e baixa o catálogo sugerido em CSV). O topo mostra se as calculadoras oficiais estão no ar.

| Método e rota | Entrada | Saída |
|---|---|---|
| `GET /api/saude` | | versão das bases das calculadoras; 503 se estiverem fora |
| `POST /api/prevalidacao` | multipart `arquivos` (1+ XMLs), `data`, `classificacao` (CST:cClassTrib), `aliquotas_sn` (pIBSSN:pCBSSN) | `{total, aprovadas, notas: [relatório por arquivo]}`; XML ilegível vira `erro` só daquele arquivo |
| `POST /api/prevalidacao/xml` | XML no corpo (`Content-Type: application/xml`), mesmas opções na query | relatório da nota; veja `aprovada` |
| `POST /api/auditoria` | multipart `arquivos` (XML, CSV, TXT, XLSX), `data`, `regime` (`simples`/`normal`/vazio), `uf` | relatório JSON com `resumo` e `resultados` |
| `POST /api/auditoria/csv` | igual à anterior | `catalogo_sugerido.csv` (`;`, UTF-8 com BOM) |

Exemplo para o ERP:

```bash
curl -X POST "http://localhost:8000/api/prevalidacao/xml?data=2027-03-10" \
     -H "Content-Type: application/xml" -H "X-API-Key: $VALIDADOR_API_KEY" --data-binary @nota.xml
```

Configuração (variáveis de ambiente): `VALIDADOR_API_KEY` (se definida, as rotas `/api/*` menos `/api/saude` exigem o
cabeçalho `X-API-Key`; a tela pede a chave e guarda no navegador), `VALIDADOR_MAX_MB` (upload por requisição, padrão 50),
`CALC_RG_URL`/`CALC_SN_URL`, e para NCM por GTIN na auditoria `COSMOS_TOKEN` e/ou `CERT_ARQUIVO` + `CERT_SENHA`
(certificado A1 do cliente, configurado no servidor, nunca enviado pela tela).
Calculadora fora do ar responde 503; parâmetros inválidos, 422. Os auditores reaproveitam o cache da base oficial
por data, então a segunda auditoria da mesma data é bem mais rápida.

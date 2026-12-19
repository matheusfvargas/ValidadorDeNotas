"""CLI: python -m validador_nfe nota.xml [--data 2027-03-10] [--classificacao 000:000001] [--json]"""
import argparse
import sys
from pathlib import Path

from .prevalidacao import Config, validar_nfe


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="validador_nfe", description="Pré-validação de NF-e (IBS/CBS)")
    p.add_argument("xml", nargs="+", type=Path)
    p.add_argument("--data", help="data de referência AAAA-MM-DD (simula outro ano)")
    p.add_argument("--classificacao", help="CST:cClassTrib padrão para itens sem grupo IBSCBS, ex.: 000:000001")
    p.add_argument("--aliquotas-sn", help="pIBSSN:pCBSSN do optante do Simples, ex.: 0.10:2.50")
    p.add_argument("--json", action="store_true", help="saída em JSON")
    p.add_argument("--xml-sugerido", type=Path, help="pasta para gravar o XML do grupo IBSCBS sugerido")
    a = p.parse_args(argv)

    cfg = Config(data_referencia=a.data)
    if a.classificacao:
        cfg.classificacao_por_ncm["*"] = tuple(a.classificacao.split(":"))
    if a.aliquotas_sn:
        cfg.aliquotas_sn = tuple(a.aliquotas_sn.split(":"))

    falhou = False
    for f in a.xml:
        rel = validar_nfe(f, cfg)
        falhou |= not rel.aprovada
        print(rel.to_json(indent=2) if a.json else rel.texto() + "\n")
        if a.xml_sugerido and rel.xml_grupo_sugerido:
            a.xml_sugerido.mkdir(parents=True, exist_ok=True)
            (a.xml_sugerido / f"{f.stem}.ibscbs.xml").write_text(rel.xml_grupo_sugerido, encoding="utf-8")
    return 1 if falhou else 0


if __name__ == "__main__":
    sys.exit(main())

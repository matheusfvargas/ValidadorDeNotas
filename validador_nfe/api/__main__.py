"""python -m validador_nfe.api [--host 0.0.0.0] [--port 8000]"""
import argparse
import os

import uvicorn


def main() -> None:
    p = argparse.ArgumentParser(prog="validador_nfe.api", description="API e tela web do validador de NF-e")
    p.add_argument("--host", default=os.getenv("VALIDADOR_HOST", "127.0.0.1"))
    p.add_argument("--port", type=int, default=int(os.getenv("VALIDADOR_PORT", "8000")))
    p.add_argument("--reload", action="store_true", help="recarrega ao editar o código (desenvolvimento)")
    a = p.parse_args()
    uvicorn.run("validador_nfe.api.app:app", host=a.host, port=a.port, reload=a.reload)


if __name__ == "__main__":
    main()

"""API HTTP (FastAPI) e tela web do validador. Rodar: python -m validador_nfe.api"""
from .app import criar_app

__all__ = ["criar_app"]

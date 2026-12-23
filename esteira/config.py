"""Caminhos, endereços e modelo usados pela esteira."""

import os
from pathlib import Path

from dotenv import load_dotenv

RAIZ = Path(__file__).resolve().parent.parent
load_dotenv(RAIZ / ".env")

POLITICA = RAIZ / "dados" / "politica.json"
ESTADO = RAIZ / "estado"
BANCO_ESTEIRA = ESTADO / "esteira.db"
BANCO_SESSOES = ESTADO / "sessoes.db"

URL_SISTEMAS = "http://localhost:8100"
URL_DIRETORIO = "http://localhost:8765/mcp"

APP_NAME = "esteira_nimbus"
USER_ID = "rh"

MODELO = os.getenv("ESTEIRA_MODELO") or "gemini-3.5-flash-lite"

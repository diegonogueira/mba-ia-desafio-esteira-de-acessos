"""Garantia 1: quem decide o acesso é dados/politica.json, aplicada aqui.

Nada neste módulo recebe texto do RH ou saída do modelo: a entrada é o id do
time e o id do nível, já conferidos no diretório.
"""

import json
import unicodedata
from typing import Any

from . import config

SISTEMAS = ("email", "github", "chat", "nuvem")

# Chave usada na política para cada sistema que concede uma lista de recursos.
CHAVES = {"github": "times_github", "chat": "canais", "nuvem": "papeis_nuvem"}

Acessos = dict[str, list[str]]


def carregar() -> dict[str, Any]:
    return json.loads(config.POLITICA.read_text(encoding="utf-8"))


def acessos_previstos(time: str, nivel: str, email: str) -> tuple[Acessos, Acessos]:
    """Soma os blocos `todos`, do time e do nível e separa (comuns, sensíveis)."""
    politica = carregar()
    blocos = [politica["todos"], politica["por_time"][time], politica["por_nivel"][nivel]]
    sensiveis = politica["sensiveis"]
    comuns: Acessos = {"email": [email] if any(b.get("email") for b in blocos) else []}
    pendentes: Acessos = {"email": []}
    for sistema, chave in CHAVES.items():
        recursos = list(dict.fromkeys(r for b in blocos for r in b.get(chave, [])))
        marcados = sensiveis.get(chave, [])
        comuns[sistema] = [r for r in recursos if r not in marcados]
        pendentes[sistema] = [r for r in recursos if r in marcados]
    return comuns, pendentes


def recursos_da_politica() -> Acessos:
    """Todos os recursos citados em qualquer bloco, para o desligamento varrer."""
    politica = carregar()
    blocos = [
        politica["todos"],
        *politica["por_time"].values(),
        *politica["por_nivel"].values(),
        politica["sensiveis"],
    ]
    return {
        sistema: sorted({r for b in blocos for r in b.get(chave, [])})
        for sistema, chave in CHAVES.items()
    }


def sem_acentos(texto: str) -> str:
    decomposto = unicodedata.normalize("NFKD", texto.casefold())
    return "".join(c for c in decomposto if not unicodedata.combining(c))


def email_corporativo(nome: str) -> str:
    """Primeiro nome e última palavra do nome, sem acentos: carla.mendes@nimbus.dev."""
    partes = ["".join(c for c in p if c.isalnum()) for p in sem_acentos(nome).split()]
    partes = [p for p in partes if p]
    return f"{partes[0]}.{partes[-1]}@nimbus.dev"

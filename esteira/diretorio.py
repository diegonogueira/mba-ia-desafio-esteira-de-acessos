"""Diretório da empresa, consultado somente pelo servidor MCP."""

import json
from typing import Any

from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from . import config, trilha


class DiretorioIndisponivel(Exception):
    """O servidor MCP não respondeu; o nó tenta de novo."""


async def consultar(pedido_id: str, *consultas: tuple[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """Chama as ferramentas do servidor MCP em uma única sessão, na ordem pedida."""
    respostas = []
    try:
        async with (
            streamable_http_client(config.URL_DIRETORIO) as (leitura, escrita, _),
            ClientSession(leitura, escrita) as sessao,
        ):
            await sessao.initialize()
            for ferramenta, argumentos in consultas:
                resultado = await sessao.call_tool(ferramenta, argumentos)
                if resultado.isError:
                    raise RuntimeError(f"{ferramenta} devolveu erro: {resultado.content}")
                respostas.append(resultado.structuredContent or json.loads(resultado.content[0].text))
    except Exception as erro:
        raise DiretorioIndisponivel(f"diretório em {config.URL_DIRETORIO}: {erro!r}") from erro
    for (ferramenta, argumentos), resposta in zip(consultas, respostas):
        trilha.registrar(
            pedido_id,
            "consulta_ao_diretorio",
            {"ferramenta": ferramenta, "argumentos": argumentos, "resultado": resposta},
        )
    return respostas

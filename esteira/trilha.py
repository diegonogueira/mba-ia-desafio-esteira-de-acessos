"""Banco da esteira (pedidos e trilha de auditoria) e o plugin que alimenta a trilha."""

import json
import sqlite3
from datetime import datetime, timezone
from typing import Any

from google.adk.events.event import Event
from google.adk.plugins.base_plugin import BasePlugin

from . import config

ESQUEMA = """
CREATE TABLE IF NOT EXISTS pedidos (
    id TEXT PRIMARY KEY,
    situacao TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS trilha (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    pedido_id TEXT NOT NULL REFERENCES pedidos (id),
    horario TEXT NOT NULL,
    etapa TEXT NOT NULL,
    detalhe TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS trilha_por_pedido ON trilha (pedido_id, seq);
"""

# Nome da function call que o ADK emite quando um nó devolve RequestInput.
PEDIDO_DE_RESPOSTA = "adk_request_input"

_conexao: sqlite3.Connection | None = None


def _con() -> sqlite3.Connection:
    global _conexao
    if _conexao is None:
        config.ESTADO.mkdir(exist_ok=True)
        _conexao = sqlite3.connect(config.BANCO_ESTEIRA, isolation_level=None)
        _conexao.executescript(ESQUEMA)
    return _conexao


def criar_pedido(pedido_id: str, texto: str) -> None:
    _con().execute("INSERT INTO pedidos VALUES (?, 'processando')", (pedido_id,))
    registrar(pedido_id, "pedido_recebido", {"texto": texto})


def mudar_situacao(pedido_id: str, situacao: str) -> None:
    _con().execute("UPDATE pedidos SET situacao = ? WHERE id = ?", (situacao, pedido_id))


def situacao(pedido_id: str) -> str | None:
    linha = _con().execute("SELECT situacao FROM pedidos WHERE id = ?", (pedido_id,)).fetchone()
    return linha[0] if linha else None


def registrar(pedido_id: str, etapa: str, detalhe: dict[str, Any]) -> None:
    horario = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
    _con().execute(
        "INSERT INTO trilha (pedido_id, horario, etapa, detalhe) VALUES (?, ?, ?, ?)",
        (pedido_id, horario, etapa, json.dumps(detalhe, ensure_ascii=False)),
    )


def listar(pedido_id: str, etapa: str | None = None) -> list[dict[str, Any]]:
    linhas = _con().execute(
        "SELECT horario, etapa, detalhe FROM trilha WHERE pedido_id = ? AND (? IS NULL OR etapa = ?) ORDER BY seq",
        (pedido_id, etapa, etapa),
    )
    return [{"horario": h, "etapa": e, "detalhe": json.loads(d)} for h, e, d in linhas]


def pedido_estruturado(pedido_id: str) -> dict[str, Any]:
    leituras = listar(pedido_id, "pedido_estruturado")
    if leituras:
        return leituras[-1]["detalhe"]
    return {"tipo": None, "pessoa": None, "time": None, "cargo": None, "nivel": None}


def acessos(pedido_id: str) -> dict[str, list[dict[str, str]]]:
    def itens(etapa: str) -> list[dict[str, str]]:
        return [
            {"sistema": i["detalhe"]["sistema"], "recurso": i["detalhe"]["recurso"]}
            for i in listar(pedido_id, etapa)
        ]

    return {"criados": itens("acesso_criado"), "revogados": itens("acesso_revogado")}


class PluginTrilha(BasePlugin):
    """Grava na trilha o que passa pelo Runner: perguntas, respostas, decisões e erros.

    O pedido estruturado é gravado pelo nó `conferir_no_diretorio` (esteira/fluxo.py), que
    tem a leitura do agente e o resultado da conferência. As chamadas aos sistemas são
    gravadas pelo cliente HTTP (esteira/sistemas.py).
    """

    def __init__(self) -> None:
        super().__init__(name="trilha")

    async def on_user_message_callback(self, *, invocation_context, user_message):
        for parte in user_message.parts or []:
            resposta = parte.function_response
            if resposta is None:
                continue
            conteudo = resposta.response or {}
            etapa = "decisao_do_gestor" if "aprovado" in conteudo else "resposta_do_rh"
            detalhe = {"pendencia_id": resposta.id, **conteudo}
            if etapa == "decisao_do_gestor":
                pedidos = listar(invocation_context.session.id, "aprovacao_solicitada")
                detalhe["gestor"] = pedidos[-1]["detalhe"]["gestor"]
            registrar(invocation_context.session.id, etapa, detalhe)

    async def on_event_callback(self, *, invocation_context, event: Event):
        pedido_id = invocation_context.session.id
        for chamada in event.get_function_calls():
            if chamada.name != PEDIDO_DE_RESPOSTA:
                continue
            dados = dict(chamada.args["payload"])
            etapa = "aprovacao_solicitada" if dados.pop("tipo") == "aprovacao" else "pergunta_ao_rh"
            detalhe = {"pendencia_id": chamada.id, "mensagem": chamada.args["message"], **dados}
            registrar(pedido_id, etapa, detalhe)
        if event.error_code:
            registrar(
                pedido_id,
                "tentativa_com_erro",
                {"no": event.node_info.path, "erro": event.error_code, "mensagem": event.error_message},
            )

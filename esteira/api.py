"""API da esteira de acessos, no contrato do enunciado."""

import asyncio
import logging
import uuid
from collections import defaultdict
from contextlib import asynccontextmanager
from typing import Annotated, Any

import uvicorn
from fastapi import FastAPI, HTTPException
from google.adk.apps import App
from google.adk.runners import Runner
from google.adk.sessions.sqlite_session_service import SqliteSessionService
from google.genai import types
from pydantic import BaseModel, StrictBool, StringConstraints, ValidationError

from . import config, trilha
from .fluxo import esteira

logger = logging.getLogger("esteira.api")

Texto = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class NovoPedido(BaseModel):
    texto: Texto


class RespostaDoRH(BaseModel):
    texto: Texto


class DecisaoDoGestor(BaseModel):
    aprovado: StrictBool


class Resposta(BaseModel):
    pendencia_id: str
    resposta: dict[str, Any]


FORMATO_DA_RESPOSTA = {"dado_faltante": RespostaDoRH, "aprovacao": DecisaoDoGestor}

config.ESTADO.mkdir(exist_ok=True)
sessoes = SqliteSessionService(str(config.BANCO_SESSOES))
runner = Runner(
    app=App(name=config.APP_NAME, root_agent=esteira, plugins=[trilha.PluginTrilha()]),
    session_service=sessoes,
)

# Uma execução por pedido de cada vez: conferir a pendência e responder a ela é atômico.
_travas: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)


@asynccontextmanager
async def ciclo_de_vida(_: FastAPI):
    yield
    await runner.close()


api = FastAPI(title="Esteira de acessos da Nimbus", lifespan=ciclo_de_vida)


async def _pendencia(pedido_id: str) -> dict[str, Any] | None:
    """O RequestInput da sessão que ainda não tem resposta. A fonte são os eventos persistidos."""
    if trilha.situacao(pedido_id) != "processando":
        return None
    sessao = await sessoes.get_session(app_name=config.APP_NAME, user_id=config.USER_ID, session_id=pedido_id)
    eventos = sessao.events if sessao else []
    respondidas = {r.id for e in eventos for r in e.get_function_responses()}
    for evento in eventos:
        for chamada in evento.get_function_calls():
            if chamada.name == trilha.PEDIDO_DE_RESPOSTA and chamada.id not in respondidas:
                return {"id": chamada.id, "mensagem": chamada.args["message"], **chamada.args["payload"]}
    return None


async def _retrato(pedido_id: str) -> dict[str, Any]:
    """O objeto que as três rotas de pedido devolvem."""
    pendencia = await _pendencia(pedido_id)
    situacao = trilha.situacao(pedido_id)
    if situacao == "processando":
        # Sem pendência e sem conclusão, a execução foi interrompida no meio.
        situacao = "aguardando_resposta" if pendencia else "falhou"
    return {
        "pedido_id": pedido_id,
        "situacao": situacao,
        "pendencia": pendencia,
        "pedido": trilha.pedido_estruturado(pedido_id),
        "acessos": trilha.acessos(pedido_id),
    }


async def _executar(pedido_id: str, parte: types.Part) -> dict[str, Any]:
    """Roda o workflow até concluir ou parar esperando uma pessoa."""
    mensagem = types.Content(role="user", parts=[parte])
    try:
        async for _ in runner.run_async(user_id=config.USER_ID, session_id=pedido_id, new_message=mensagem):
            pass
    except Exception as erro:
        logger.exception("O pedido %s falhou", pedido_id)
        trilha.registrar(pedido_id, "pedido_falhou", {"erro": type(erro).__name__, "mensagem": str(erro)})
        trilha.mudar_situacao(pedido_id, "falhou")
    return await _retrato(pedido_id)


def _exigir_pedido(pedido_id: str) -> None:
    if trilha.situacao(pedido_id) is None:
        raise HTTPException(status_code=404, detail="Pedido não encontrado.")


@api.post("/pedidos", status_code=201)
async def abrir_pedido(corpo: NovoPedido) -> dict[str, Any]:
    pedido_id = str(uuid.uuid4())
    async with _travas[pedido_id]:
        await sessoes.create_session(app_name=config.APP_NAME, user_id=config.USER_ID, session_id=pedido_id)
        trilha.criar_pedido(pedido_id, corpo.texto)
        return await _executar(pedido_id, types.Part(text=corpo.texto))


@api.post("/pedidos/{pedido_id}/respostas")
async def responder_pendencia(pedido_id: str, corpo: Resposta) -> dict[str, Any]:
    _exigir_pedido(pedido_id)
    async with _travas[pedido_id]:
        pendencia = await _pendencia(pedido_id)
        if pendencia is None or pendencia["id"] != corpo.pendencia_id:
            raise HTTPException(status_code=409, detail="Não existe pendência com esse id nesse pedido.")
        try:
            resposta = FORMATO_DA_RESPOSTA[pendencia["tipo"]].model_validate(corpo.resposta)
        except ValidationError as erro:
            raise HTTPException(status_code=422, detail=erro.errors(include_url=False)) from erro
        retorno = types.FunctionResponse(
            id=pendencia["id"], name=trilha.PEDIDO_DE_RESPOSTA, response=resposta.model_dump()
        )
        return await _executar(pedido_id, types.Part(function_response=retorno))


@api.get("/pedidos/{pedido_id}")
async def consultar_pedido(pedido_id: str) -> dict[str, Any]:
    _exigir_pedido(pedido_id)
    async with _travas[pedido_id]:
        return await _retrato(pedido_id)


@api.get("/pedidos/{pedido_id}/trilha")
async def consultar_trilha(pedido_id: str) -> list[dict[str, Any]]:
    _exigir_pedido(pedido_id)
    return trilha.listar(pedido_id)


def main() -> None:
    uvicorn.run(api, host="127.0.0.1", port=8000)


if __name__ == "__main__":
    main()

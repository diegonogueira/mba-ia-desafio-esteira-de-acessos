"""Cliente dos quatro sistemas da Nimbus, idempotente por construção (Garantias 3 e 5).

Cada nó do grafo chama `criar` ou `revogar` para um sistema. As duas funções podem
rodar quantas vezes for preciso: antes de cada escrita elas consultam o sistema e
só escrevem o que ainda falta. Uma falha transitória vira `FalhaTransitoria`, e a
retentativa do nó (RetryConfig, em esteira/fluxo.py) recomeça pela consulta. É a
consulta que descobre o efeito de uma chamada que gravou e respondeu erro.
"""

from typing import Any
from urllib.parse import quote

import httpx

from . import config, trilha

# As escritas levam cerca de 800 ms; a folga cobre um sistema lento.
TEMPO_LIMITE_S = 30


class FalhaTransitoria(Exception):
    """Sistema fora do ar, lento demais ou com resposta 5xx: vale tentar de novo."""


class RespostaInesperada(Exception):
    """O sistema recusou a chamada; repetir não resolve."""


def _cliente() -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url=config.URL_SISTEMAS, timeout=TEMPO_LIMITE_S)


async def _chamar(
    http: httpx.AsyncClient,
    pedido_id: str,
    sistema: str,
    operacao: str,
    recurso: str,
    metodo: str,
    caminho: str,
    *,
    aceitos: tuple[int, ...],
    **opcoes: Any,
) -> httpx.Response:
    """Faz uma chamada e grava na trilha o resultado, qualquer que seja ele."""
    detalhe = {
        "sistema": sistema,
        "operacao": operacao,
        "recurso": recurso,
        "chamada": f"{metodo} {caminho}",
    }
    try:
        resposta = await http.request(metodo, caminho, **opcoes)
    except httpx.TransportError as erro:
        trilha.registrar(
            pedido_id, "chamada_a_sistema", {**detalhe, "status": None, "resultado": "sem_resposta", "erro": repr(erro)}
        )
        raise FalhaTransitoria(f"{sistema}: {metodo} {caminho} sem resposta ({erro!r})") from erro
    resultado = "ok" if resposta.status_code in aceitos else "falhou"
    trilha.registrar(
        pedido_id, "chamada_a_sistema", {**detalhe, "status": resposta.status_code, "resultado": resultado}
    )
    if resultado == "ok":
        return resposta
    mensagem = f"{sistema}: {metodo} {caminho} respondeu {resposta.status_code}"
    if resposta.status_code >= 500 or resposta.status_code == 429:
        raise FalhaTransitoria(mensagem)
    raise RespostaInesperada(f"{mensagem}: {resposta.text}")


async def _existentes(
    http: httpx.AsyncClient, pedido_id: str, sistema: str, recurso: str, email: str
) -> list[dict[str, str]]:
    """Registros que a pessoa já tem no recurso. Na nuvem, `recurso` "*" lista todos os papéis."""
    caminho, parametros = {
        "email": ("/email/contas", None),
        "github": (f"/github/times/{quote(recurso, safe='')}/membros", None),
        "chat": (f"/chat/canais/{quote(recurso, safe='')}/membros", None),
        "nuvem": ("/nuvem/papeis", {"email": email}),
    }[sistema]
    resposta = await _chamar(
        http, pedido_id, sistema, "consultar", recurso, "GET", caminho, aceitos=(200,), params=parametros
    )
    corpo = resposta.json()
    if sistema == "email":
        return [{"recurso": recurso}] if email in corpo["contas"] else []
    if sistema == "github":
        return [{"recurso": recurso}] if email in corpo["membros"] else []
    if sistema == "chat":
        return [{"recurso": recurso}] if any(r["email"] == email for r in corpo["registros"]) else []
    return [
        {"recurso": a["papel"], "atribuicao": a["id"]}
        for a in corpo["atribuicoes"]
        if a["email"] == email and recurso in ("*", a["papel"])
    ]


def _sem_confirmacao(pedido_id: str, sistema: str, operacao: str, etapa: str) -> list[dict[str, str]]:
    """Escritas deste pedido que terminaram em erro e ainda não foram confirmadas por consulta."""
    confirmados = [
        i["detalhe"]["recurso"] for i in trilha.listar(pedido_id, etapa) if i["detalhe"]["sistema"] == sistema
    ]
    falhas = {}
    for item in trilha.listar(pedido_id, "chamada_a_sistema"):
        d = item["detalhe"]
        if d["sistema"] == sistema and d["operacao"] == operacao and d["resultado"] != "ok":
            if d["recurso"] not in confirmados:
                falhas[d["recurso"]] = d
    return list(falhas.values())


def _efeito(pedido_id: str, etapa: str, sistema: str, recurso: str, confirmado_por: str) -> None:
    trilha.registrar(pedido_id, etapa, {"sistema": sistema, "recurso": recurso, "confirmado_por": confirmado_por})


async def criar(pedido_id: str, sistema: str, email: str, recursos: list[str]) -> None:
    """Deixa a pessoa com um registro em cada recurso, sem nunca criar o repetido."""
    async with _cliente() as http:
        for recurso in recursos:
            if await _existentes(http, pedido_id, sistema, recurso, email):
                # Já existe: ou é anterior ao pedido, ou uma tentativa nossa gravou e respondeu erro.
                incertas = _sem_confirmacao(pedido_id, sistema, "criar", "acesso_criado")
                if any(f["recurso"] == recurso for f in incertas):
                    _efeito(pedido_id, "acesso_criado", sistema, recurso, "consulta")
                continue
            if await _escrever_criacao(http, pedido_id, sistema, recurso, email):
                _efeito(pedido_id, "acesso_criado", sistema, recurso, "resposta")


async def _escrever_criacao(
    http: httpx.AsyncClient, pedido_id: str, sistema: str, recurso: str, email: str
) -> bool:
    """Escreve um acesso e diz se foi esta chamada que o criou."""
    alvo, pessoa = quote(recurso, safe=""), quote(email, safe="@")
    metodo, caminho, aceitos, opcoes = {
        "email": ("POST", "/email/contas", (201, 409), {"json": {"email": email}}),
        "github": ("PUT", f"/github/times/{alvo}/membros/{pessoa}", (200,), {}),
        "chat": (
            "POST",
            f"/chat/canais/{alvo}/membros",
            (200, 201),
            # Chave estável por pessoa e canal: a chamada repetida devolve o registro anterior.
            {"json": {"email": email}, "headers": {"Idempotency-Key": f"acesso:{recurso}:{email}"}},
        ),
        "nuvem": ("POST", "/nuvem/papeis", (201,), {"json": {"email": email, "papel": recurso}}),
    }[sistema]
    resposta = await _chamar(
        http, pedido_id, sistema, "criar", recurso, metodo, caminho, aceitos=aceitos, **opcoes
    )
    if sistema == "github":
        return not resposta.json()["ja_era_membro"]
    return resposta.status_code == 201


async def revogar(pedido_id: str, sistema: str, email: str, recursos: list[str]) -> None:
    """Remove a pessoa de cada recurso em que ela ainda aparece. Só usa o e-mail dela."""
    async with _cliente() as http:
        for recurso in recursos:
            existentes = await _existentes(http, pedido_id, sistema, recurso, email)
            for registro in existentes:
                await _escrever_remocao(http, pedido_id, sistema, registro, email)
                _efeito(pedido_id, "acesso_revogado", sistema, registro["recurso"], "resposta")
            # O que uma tentativa anterior removeu antes de responder erro não aparece mais na consulta.
            presentes = {r["recurso"] for r in existentes}
            for falha in _sem_confirmacao(pedido_id, sistema, "revogar", "acesso_revogado"):
                if recurso in ("*", falha["recurso"]) and falha["recurso"] not in presentes:
                    _efeito(pedido_id, "acesso_revogado", sistema, falha["recurso"], "consulta")


async def _escrever_remocao(
    http: httpx.AsyncClient, pedido_id: str, sistema: str, registro: dict[str, str], email: str
) -> None:
    alvo, pessoa = quote(registro["recurso"], safe=""), quote(email, safe="@")
    caminho = {
        "email": f"/email/contas/{pessoa}",
        "github": f"/github/times/{alvo}/membros/{pessoa}",
        "chat": f"/chat/canais/{alvo}/membros/{pessoa}",
        "nuvem": f"/nuvem/papeis/{registro.get('atribuicao')}",
    }[sistema]
    await _chamar(
        http, pedido_id, sistema, "revogar", registro["recurso"], "DELETE", caminho, aceitos=(204, 404)
    )

"""O workflow: nós de código, o agente leitor e o grafo que liga tudo."""

from typing import Any

from google.adk.agents.context import Context
from google.adk.events.event import Event
from google.adk.events.request_input import RequestInput
from google.adk.workflow import START, FunctionNode, JoinNode, RetryConfig, Workflow

from . import conferencia, politica, sistemas, trilha
from .agente import leitor_do_pedido
from .diretorio import DiretorioIndisponivel

# Um sistema fora do ar segura só o próprio ramo, que insiste por alguns minutos.
INSISTENCIA = RetryConfig(
    max_attempts=100,
    initial_delay=0.5,
    backoff_factor=2,
    max_delay=3,
    jitter=0.2,
    exceptions=[sistemas.FalhaTransitoria],
)


# Leitura e conferência


def preparar_leitura(ctx: Context, node_input: Any) -> str:
    """Junta o pedido original e as respostas do RH na mensagem que o agente lê."""
    if isinstance(node_input, dict):  # resposta do RH vinda de perguntar_ao_rh
        rodada = {"campos": ctx.state["campos_perguntados"], "resposta": node_input["texto"]}
        ctx.state["respostas"] = [*ctx.state["respostas"], rodada]
    else:
        ctx.state["texto"] = "".join(p.text or "" for p in node_input.parts)
        ctx.state["respostas"] = []
    linhas = [f"Pedido do RH: {ctx.state['texto']}"]
    for rodada in ctx.state["respostas"]:
        linhas.append(f"Perguntamos ao RH: {', '.join(rodada['campos'])}")
        linhas.append(f"Resposta do RH: {rodada['resposta']}")
    return "\n".join(linhas)


async def conferir_no_diretorio(ctx: Context, node_input: Any) -> Event:
    """Confere a leitura do agente pelo MCP e decide a rota do pedido."""
    pedido_id = ctx.session.id
    lido = dict(node_input or {})
    trilha.registrar(pedido_id, "leitura_do_agente", lido)
    respostas = ctx.state["respostas"]
    textos = [ctx.state["texto"], *(r["resposta"] for r in respostas)]
    sobre_cargo = [r["resposta"] for r in respostas if "cargo" in r["campos"]]
    resultado = await conferencia.conferir(pedido_id, lido, textos, sobre_cargo)
    trilha.registrar(pedido_id, "pedido_estruturado", resultado.pedido)
    ctx.state["campos_perguntados"] = list(resultado.perguntas)
    saida = {
        **resultado.pedido,
        "email": resultado.email,
        "gestor": resultado.gestor,
        "perguntas": resultado.perguntas,
    }
    return Event(output=saida, route="perguntar" if resultado.perguntas else resultado.pedido["tipo"])


async def perguntar_ao_rh(node_input: dict):
    """Pausa o pedido. A resposta do RH vira a saída do nó e volta para a leitura."""
    perguntas = node_input["perguntas"]
    yield RequestInput(
        message=" ".join(perguntas.values()),
        payload={"tipo": "dado_faltante", "campos": list(perguntas)},
    )


# Admissão


def aplicar_politica(ctx: Context, node_input: dict) -> dict:
    """Garantia 1: a lista de acessos sai da política, em código."""
    email = politica.email_corporativo(node_input["pessoa"])
    comuns, sensiveis = politica.acessos_previstos(node_input["time"], node_input["nivel"], email)
    trilha.registrar(
        ctx.session.id, "acessos_previstos", {"email": email, "comuns": comuns, "sensiveis": sensiveis}
    )
    return {
        "email": email,
        "pessoa": node_input["pessoa"],
        "gestor": node_input["gestor"],
        "acessos": comuns,
        "sensiveis": sensiveis,
    }


async def aprovacao_do_gestor(ctx: Context, node_input: dict):
    """Garantia 2: pausa só este ramo até o gestor responder. Sem sensíveis, passa direto."""
    sensiveis = node_input["sensiveis"]
    itens = [{"sistema": s, "recurso": r} for s in politica.SISTEMAS for r in sensiveis[s]]
    liberacao = {"email": node_input["email"], "acessos": sensiveis}
    if not itens:
        yield {**liberacao, "liberado": False}
        return
    if not ctx.resume_inputs:
        gestor = node_input["gestor"]
        lista = ", ".join(f"{i['recurso']} ({i['sistema']})" for i in itens)
        yield RequestInput(
            message=f"{gestor['nome']}, você aprova para {node_input['pessoa']} os acessos sensíveis: {lista}?",
            payload={"tipo": "aprovacao", "gestor": gestor, "acessos": itens},
        )
        return
    [resposta] = ctx.resume_inputs.values()
    yield {**liberacao, "liberado": resposta["aprovado"] is True}


def decidir_sensiveis(node_input: dict) -> Event:
    """Depois da junção, só segue para os sensíveis o que o gestor liberou."""
    liberacao = node_input["aprovacao_do_gestor"]
    return Event(output=liberacao, route="liberados" if liberacao["liberado"] else "nada_a_liberar")


# Desligamento


def listar_revogacoes(node_input: dict) -> dict:
    """Garantia 5: varre tudo o que a política cita, e na nuvem tudo o que a pessoa tiver."""
    recursos = politica.recursos_da_politica()
    email = node_input["email"]
    acessos = {"email": [email], "github": recursos["github"], "chat": recursos["chat"], "nuvem": ["*"]}
    return {"email": email, "acessos": acessos}


# Ramos por sistema


def _ramos(prefixo: str, acao) -> tuple[FunctionNode, ...]:
    """Um nó por sistema, com a mesma ação idempotente e a mesma política de repetição."""

    def ramo(sistema: str) -> FunctionNode:
        async def executar(ctx: Context, node_input: dict) -> dict:
            recursos = node_input["acessos"][sistema]
            await acao(ctx.session.id, sistema, node_input["email"], recursos)
            return {"sistema": sistema, "recursos": recursos}

        return FunctionNode(func=executar, name=f"{prefixo}_{sistema}", retry_config=INSISTENCIA)

    return tuple(ramo(s) for s in politica.SISTEMAS)


def concluir(ctx: Context) -> dict:
    trilha.registrar(ctx.session.id, "pedido_concluido", trilha.acessos(ctx.session.id))
    trilha.mudar_situacao(ctx.session.id, "concluido")
    return {"situacao": "concluido"}


# Grafo

_preparar = FunctionNode(func=preparar_leitura)
_conferir = FunctionNode(
    func=conferir_no_diretorio,
    retry_config=RetryConfig(max_attempts=10, initial_delay=0.5, max_delay=3, exceptions=[DiretorioIndisponivel]),
)
_perguntar = FunctionNode(func=perguntar_ao_rh)
_politica = FunctionNode(func=aplicar_politica)
_aprovacao = FunctionNode(func=aprovacao_do_gestor, rerun_on_resume=True)
_decidir = FunctionNode(func=decidir_sensiveis)
_revogacoes = FunctionNode(func=listar_revogacoes)
_concluir = FunctionNode(func=concluir)

esteira = Workflow(
    name="esteira_de_acessos",
    edges=[
        (START, _preparar, leitor_do_pedido, _conferir),
        (_conferir, {"perguntar": _perguntar, "admissao": _politica, "desligamento": _revogacoes}),
        (_perguntar, _preparar),
        # Admissão: quatro sistemas e a aprovação em paralelo, depois a junção.
        (_politica, (*_ramos("criar", sistemas.criar), _aprovacao), JoinNode(name="juncao_admissao"), _decidir),
        (_decidir, {"liberados": (liberar := _ramos("liberar", sistemas.criar)), "nada_a_liberar": _concluir}),
        (liberar, JoinNode(name="juncao_sensiveis"), _concluir),
        # Desligamento: quatro sistemas em paralelo, depois a junção.
        (_revogacoes, _ramos("revogar", sistemas.revogar), JoinNode(name="juncao_desligamento"), _concluir),
    ],
)

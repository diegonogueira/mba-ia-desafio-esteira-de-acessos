"""Confere no diretório (MCP) o que o modelo leu e exige que o valor esteja no texto do RH.

O modelo pode errar ou inventar. Aqui um time, cargo ou nível só é aceito quando
existe no diretório e aparece no que o RH escreveu. Na dúvida, o fluxo pergunta.
"""

import re
from dataclasses import dataclass, field
from typing import Any

from . import diretorio
from .politica import sem_acentos

ABREVIACOES = {"junior": "jr", "pleno": "pl", "senior": "sr"}


@dataclass
class Conferencia:
    """Resultado da conferência: valores aceitos e o que ainda precisa ser perguntado."""

    pedido: dict[str, str | None]
    perguntas: dict[str, str] = field(default_factory=dict)
    email: str | None = None
    gestor: dict[str, str] | None = None


def _normalizar(texto: str | None) -> str:
    """Minúsculas, sem acentos e sem pontuação, com um espaço entre as palavras."""
    return " ".join(re.findall(r"[a-z0-9]+", sem_acentos(texto or "")))


def _padrao_cargo(cargo: str) -> str:
    """Aceita gênero, plural e abreviação da primeira palavra: `engenheira de software`, `eng software`."""
    palavras = [p for p in _normalizar(cargo).split() if p not in ("de", "do", "da")]
    inicio, resto = palavras[0], palavras[1:]
    return r"\b" + re.escape(inicio[:3]) + r"[a-z]*" + "".join(
        rf"\s+(?:d[eoa]\s+)?{re.escape(p)}s?" for p in resto
    ) + r"\b"


def _cargo_no_texto(cargo: str, texto: str, respostas: list[str]) -> bool:
    """O cargo está escrito por inteiro ou foi completado na resposta: `engenheira` e depois `software`."""
    if re.search(_padrao_cargo(cargo), texto):
        return True
    inicio, *resto = [p for p in _normalizar(cargo).split() if p not in ("de", "do", "da")]
    # "time de Dados" na resposta fala do time, não do cargo.
    sem_time = [re.sub(r"\b(?:time|equipe|squad|area)\s+(?:d[eoa]\s+)?\w+", "|", _normalizar(r)) for r in respostas]
    return bool(re.search(rf"\b{re.escape(inicio[:3])}[a-z]*", texto)) and any(
        all(re.search(rf"\b{re.escape(p)}s?\b", r) for p in resto) for r in sem_time
    )


def _padrao_nivel(nivel: str) -> str:
    """Aceita gênero, plural e abreviação: `pleno`, `plena`, `pl`."""
    base = _normalizar(nivel)
    abreviacao = ABREVIACOES.get(base)
    return rf"\b(?:{base[:-1]}[a-z]{{1,2}}" + (rf"|{abreviacao}" if abreviacao else "") + r")\b"


def _unico(valor: str, opcoes: dict[str, str]) -> str | None:
    """Id da única opção cujo padrão aparece no valor lido, ou None."""
    achados = [id_ for id_, padrao in opcoes.items() if re.search(padrao, valor)]
    return achados[0] if len(achados) == 1 else None


async def conferir(
    pedido_id: str, lido: dict[str, Any], textos_rh: list[str], respostas_de_cargo: list[str]
) -> Conferencia:
    """`textos_rh` traz tudo o que o RH escreveu; `respostas_de_cargo`, só o que respondeu sobre o cargo."""
    texto = " | ".join(_normalizar(t) for t in textos_rh)
    pessoa = " ".join((lido.get("pessoa") or "").split())
    if not set(_normalizar(pessoa).split()) <= set(texto.replace("|", " ").split()):
        pessoa = ""  # nome que o RH não escreveu
    tipo = lido.get("tipo")
    conferencia = Conferencia({"tipo": tipo, "pessoa": pessoa or None, "time": None, "cargo": None, "nivel": None})

    if tipo == "desligamento":
        await _conferir_colaborador(pedido_id, conferencia)
        return conferencia
    if tipo != "admissao":
        conferencia.perguntas["tipo"] = "O pedido é de admissão ou de desligamento?"
    if len(_normalizar(pessoa).split()) < 2:
        conferencia.perguntas["pessoa"] = "Qual é o nome completo da pessoa?"
    if tipo == "admissao":
        await _conferir_perfil(pedido_id, conferencia, lido, texto, respostas_de_cargo)
    return conferencia


async def _conferir_colaborador(pedido_id: str, conferencia: Conferencia) -> None:
    pessoa = conferencia.pedido["pessoa"]
    if not pessoa:
        conferencia.perguntas["pessoa"] = "Qual é o nome completo da pessoa que está saindo?"
        return
    [colaborador] = await diretorio.consultar(pedido_id, ("consultar_colaborador", {"nome_ou_email": pessoa}))
    if not colaborador["encontrado"]:
        conferencia.perguntas["pessoa"] = (
            f"Não encontrei {pessoa} no diretório. Qual é o nome completo ou o e-mail da pessoa que está saindo?"
        )
        return
    conferencia.pedido["pessoa"] = colaborador["nome"]
    conferencia.email = colaborador["email"]


async def _conferir_perfil(
    pedido_id: str, conferencia: Conferencia, lido: dict[str, Any], texto: str, respostas_de_cargo: list[str]
) -> None:
    time_lido = re.sub(r"^(?:(?:time|equipe|squad|area)\s+)?(?:d[eoa]\s+)?", "", _normalizar(lido.get("time")))
    consultas = [("listar_times", {}), ("listar_cargos", {})]
    if time_lido:
        consultas.append(("consultar_time", {"nome_ou_id": time_lido}))
    times, cargos, *consulta_time = await diretorio.consultar(pedido_id, *consultas)

    # O nome da pessoa sai do texto antes de procurar evidência: "Silva Júnior" não é nível.
    nome = _normalizar(conferencia.pedido["pessoa"])
    if nome:
        texto = re.sub(rf"\b{re.escape(nome)}\b", "|", texto)

    cargo_lido, nivel_lido = _normalizar(lido.get("cargo")), _normalizar(lido.get("nivel"))

    padroes_cargo = {c["id"]: _padrao_cargo(c["nome"]) for c in cargos["cargos"]}
    cargo = _unico(cargo_lido, padroes_cargo)
    nome_cargo = next((c["nome"] for c in cargos["cargos"] if c["id"] == cargo), None)
    if nome_cargo and _cargo_no_texto(nome_cargo, texto, respostas_de_cargo):
        conferencia.pedido["cargo"] = cargo
    else:
        nomes = ", ".join(c["nome"] for c in cargos["cargos"])
        conferencia.perguntas["cargo"] = _pergunta("o cargo", lido.get("cargo") if not cargo else None, nomes)

    padroes_nivel = {n: _padrao_nivel(n) for n in cargos["niveis"]}
    nivel = _unico(nivel_lido, padroes_nivel)
    if nivel and re.search(padroes_nivel[nivel], texto):
        conferencia.pedido["nivel"] = nivel
    else:
        nomes = ", ".join(cargos["niveis"])
        conferencia.perguntas["nivel"] = _pergunta("o nível", lido.get("nivel") if not nivel else None, nomes)

    # Os cargos saem do texto antes de procurar o time: "engenheira de dados" não é o time Dados.
    sem_cargos = texto
    for padrao in [*padroes_cargo.values(), *([_padrao_cargo(cargo_lido)] if cargo_lido else [])]:
        sem_cargos = re.sub(padrao, "|", sem_cargos)
    time = consulta_time[0] if consulta_time and consulta_time[0]["encontrado"] else None
    if time and re.search(rf"\b{re.escape(_normalizar(time['nome']))}\b", sem_cargos):
        conferencia.pedido["time"] = time["id"]
        conferencia.gestor = time["gestor"]
    else:
        nomes = ", ".join(t["nome"] for t in times["times"])
        conferencia.perguntas["time"] = _pergunta("o time", lido.get("time") if not time else None, nomes)


def _pergunta(campo: str, desconhecido: str | None, opcoes: str) -> str:
    aviso = f"Não encontrei \"{desconhecido}\" no diretório. " if desconhecido else ""
    return f"{aviso}Qual é {campo} da pessoa? Opções: {opcoes}."

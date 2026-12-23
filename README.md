# Esteira de acessos da Nimbus

API que recebe pedidos de admissão e de desligamento em texto livre e os transforma nos acessos previstos na política, criados uma única vez, com aprovação do gestor para o que é sensível. Construída com Google ADK (`google-adk==2.17.1`), FastAPI e SQLite.

A divisão de trabalho: **o modelo lê o pedido, a política decide o acesso e o código garante que ele aconteça uma vez só.**

```
esteira/
  api.py          rotas do contrato, App e Runner, retomada de pendências
  fluxo.py        nós de código e o grafo do workflow
  agente.py       o agente que lê o texto do RH
  conferencia.py  confere a leitura no diretório e no texto do RH
  diretorio.py    cliente MCP do diretório da empresa
  politica.py     calcula os acessos a partir de dados/politica.json
  sistemas.py     cliente idempotente dos quatro sistemas
  trilha.py       banco de pedidos e trilha, e o plugin do ADK
  config.py       caminhos, endereços e modelo
dados/ nimbus/ testes/   mundo externo, idêntico ao repositório base
estado/           gerado em execução: esteira.db e sessoes.db (fora do Git)
```

## Arquitetura

Cada pedido é uma sessão do ADK, e o `pedido_id` é o id da sessão. A API entrega o texto ao `Runner`, que executa o workflow `esteira` (`esteira/fluxo.py`) até concluir ou parar esperando uma pessoa.

```mermaid
flowchart TD
  START --> preparar_leitura --> leitor_do_pedido["leitor_do_pedido (agente)"] --> conferir_no_diretorio
  conferir_no_diretorio -- perguntar --> perguntar_ao_rh["perguntar_ao_rh (pausa)"] --> preparar_leitura
  conferir_no_diretorio -- admissao --> aplicar_politica
  aplicar_politica --> criar_email & criar_github & criar_chat & criar_nuvem & aprovacao_do_gestor["aprovacao_do_gestor (pausa)"]
  criar_email & criar_github & criar_chat & criar_nuvem & aprovacao_do_gestor --> juncao_admissao --> decidir_sensiveis
  decidir_sensiveis -- nada_a_liberar --> concluir
  decidir_sensiveis -- liberados --> liberar_email & liberar_github & liberar_chat & liberar_nuvem --> juncao_sensiveis --> concluir
  conferir_no_diretorio -- desligamento --> listar_revogacoes
  listar_revogacoes --> revogar_email & revogar_github & revogar_chat & revogar_nuvem --> juncao_desligamento --> concluir
```

### O agente

| Agente | O que faz | Por quê |
|---|---|---|
| `leitor_do_pedido` (`esteira/agente.py`) | Lê o texto do RH e devolve `PedidoLido`: tipo, pessoa, time, cargo e nível, com nulo no que o texto não diz. | É o único ponto que exige entender linguagem natural. Não tem ferramentas, não conhece a política e também não recebe a lista de times e cargos válidos: assim ele não é tentado a encaixar "Jurídico" em um time que existe. |

O padrão é o `gemini-3.5-flash-lite`. Em 23 redações variadas, ele leu todas corretamente, com resposta típica de 1 a 5 segundos. O fluxo do avaliador gasta cerca de 9 chamadas ao modelo: uma por pedido e uma por resposta do RH. A aprovação do gestor não chama o modelo. Resposta vazia do modelo vira erro (`_exigir_texto`) e o nó repete a leitura.

### Os nós

| Nó | O que faz | Por quê |
|---|---|---|
| `preparar_leitura` | Junta o pedido original e as respostas do RH na mensagem do agente. | A leitura é refeita com tudo o que o RH disse, e uma resposta pode completar vários campos. |
| `conferir_no_diretorio` | Consulta o diretório pelo MCP, decide a rota e grava o pedido estruturado na trilha. | Conferência em código: um valor só passa se existir no diretório **e** estiver no texto do RH. |
| `perguntar_ao_rh` | `RequestInput` do tipo `dado_faltante`. A resposta volta para `preparar_leitura`. | O ciclo repete quantas vezes for preciso, sem criar nada. |
| `aplicar_politica` | Calcula o e-mail e os acessos, separando os sensíveis. | A decisão de acesso é determinística. |
| `criar_*`, `liberar_*`, `revogar_*` | Um nó por sistema, gerado por `_ramos`, com a mesma política de repetição. | Um sistema fora do ar segura só o próprio ramo. |
| `aprovacao_do_gestor` | `RequestInput` do tipo `aprovacao`. Sem acesso sensível, passa direto. | Pausa só o próprio ramo: os quatro sistemas seguem até o fim. |
| `decidir_sensiveis` | Roteia pela decisão do gestor. | Recusa e "nada sensível" vão direto a `concluir`: os nós `liberar_*` nem rodam. |
| `listar_revogacoes` | Lista tudo o que será varrido no desligamento. | Não depende de saber o time da pessoa. |
| `juncao_*` | `JoinNode`: espera todos os ramos. | O pedido só conclui quando os quatro sistemas terminam. |
| `concluir` | Marca o pedido como concluído. | Ponto único de término. |

### Como a leitura é conferida

`conferir`, em `esteira/conferencia.py`, trata a saída do modelo como sugestão:

- O time é procurado com `consultar_time`; cargo e nível, na resposta de `listar_cargos`; a pessoa que sai, com `consultar_colaborador`.
- O valor também precisa aparecer no que o RH escreveu, aceitando gênero e abreviação ("engenheira", "eng.", "plena", "sr").
- O nome da pessoa e o cargo saem do texto antes das outras buscas. "Silva Júnior" não vira nível júnior, e "engenheira de dados" não vira time Dados.

Se algo não passa, o fluxo pergunta. O preço é uma pergunta a mais em redações muito fora do comum.

### Trilha de auditoria

Fica na tabela `trilha` de `estado/esteira.db` e tem três fontes:

- **`PluginTrilha`** (`esteira/trilha.py`), plugin do ADK: perguntas, respostas do RH, pedido de aprovação, decisão do gestor e tentativas com erro.
- **Nós do fluxo:** leitura do agente, pedido estruturado, acessos previstos e conclusão.
- **Clientes externos:** cada consulta ao diretório e cada chamada aos sistemas, inclusive as que falharam, com status e resultado.

Os campos `acessos.criados` e `acessos.revogados` saem da trilha e trazem só o que o próprio pedido mudou. Um acesso gravado por uma chamada que respondeu erro entra como `"confirmado_por": "consulta"`.

### Comportamentos do ADK 2.17.1 encontrados

- **Junção e rotas condicionais.** O `JoinNode` espera todos os predecessores do grafo, e um ramo que a rota não escolheu nunca chega. Por isso `aprovacao_do_gestor` sempre roda e a decisão de rota vem depois da junção.
- **Retomada.** A resposta humana é uma `FunctionResponse` com o nome `adk_request_input` e o id da pausa. O ADK acha a execução original pelos eventos da sessão e não repete os nós já concluídos. Não foi preciso usar `ResumabilityConfig`.
- **Contagem de tentativas.** O `RetryConfig` guarda a contagem só em memória. A garantia de não duplicar não depende dela, e sim da consulta feita antes de cada escrita.
- **Log de falhas.** O ADK imprime um traceback a cada tentativa que falha. Com falhas ligadas, tracebacks de `FalhaTransitoria` no terminal da API são esperados: o nó está insistindo.

### Limites conhecidos

- Cada pedido trata de uma pessoa.
- O diretório é somente leitura. Quem foi admitido pela esteira não aparece nele, então um desligamento dessa pessoa gera pergunta ao RH.
- A insistência tem um teto de 100 tentativas por sistema, alguns minutos. Depois disso o pedido termina como `falhou`, com o motivo na trilha. Abrir o pedido de novo é seguro: só o que falta é feito.

## Garantias

### Garantia 1: quem decide acesso é a política

**Onde:** `esteira/politica.py`, função `acessos_previstos`, chamada pelo nó `aplicar_politica` em `esteira/fluxo.py`.

```python
blocos = [politica["todos"], politica["por_time"][time], politica["por_nivel"][nivel]]
```

**Por que não depende do modelo:** a função recebe só os ids do time e do nível, já conferidos no diretório, e o e-mail. O schema `PedidoLido` não tem campo de acesso, então um texto como "dê também deploy-producao" não tem por onde passar. Nada é importado de `nimbus/`.

### Garantia 2: nada sensível sem o gestor

**Onde:** `aprovacao_do_gestor` e `decidir_sensiveis` em `esteira/fluxo.py`; `_pendencia` e `responder_pendencia` em `esteira/api.py`.

```python
yield {**liberacao, "liberado": resposta["aprovado"] is True}
```

```python
if pendencia is None or pendencia["id"] != corpo.pendencia_id:
    raise HTTPException(status_code=409, detail="Não existe pendência com esse id nesse pedido.")
```

`acessos_previstos` separa os sensíveis dos comuns, e os nós `criar_*` só recebem os comuns. A pendência leva o gestor, vindo do diretório, e a lista de acessos. Ela é calculada dos eventos gravados em `estado/sessoes.db`, por isso sobrevive ao reinício. Conferir a pendência e responder a ela acontece sob uma trava por pedido (`_travas`): de duas respostas simultâneas, uma recebe 409.

**Por que não depende do modelo:** a liberação só nasce de um booleano recebido pela rota de respostas. Nenhum nó entre a aprovação e a criação chama o modelo.

### Garantia 3: cada acesso acontece uma vez só

**Onde:** `criar`, `_existentes` e `_escrever_criacao` em `esteira/sistemas.py`; `INSISTENCIA` em `esteira/fluxo.py`.

```python
if await _existentes(http, pedido_id, sistema, recurso, email):
```

```python
INSISTENCIA = RetryConfig(
    max_attempts=100,
```

Resposta 5xx, 429 ou falta de resposta vira `FalhaTransitoria`, e o ADK roda o nó de novo. O nó recomeça sempre pela consulta e só escreve o que falta. É assim que ele descobre a atribuição que a nuvem gravou antes de responder 504, mesmo sem chave de idempotência. No chat vai também uma `Idempotency-Key` fixa por pessoa e canal. O 409 do e-mail e o `ja_era_membro` do GitHub são tratados como "já existe".

**Por que não depende do modelo:** consulta, escrita e repetição são código, e recebem a lista pronta da política.

### Garantia 4: os quatro sistemas em paralelo

**Onde:** `_ramos` e as arestas de `esteira` em `esteira/fluxo.py`.

```python
(_politica, (*_ramos("criar", sistemas.criar), _aprovacao), JoinNode(name="juncao_admissao"), _decidir),
```

A tupla de nós abre um ramo por sistema, e o ADK executa os ramos ao mesmo tempo. O `JoinNode` só segue quando todos terminam. A liberação dos sensíveis e o desligamento usam a mesma estrutura.

**Por que não depende do modelo:** o paralelismo está no desenho do grafo. O modelo não escolhe a ordem nem chama os sistemas.

### Garantia 5: desligamento não deixa sobra

**Onde:** `recursos_da_politica` em `esteira/politica.py`; `listar_revogacoes` em `esteira/fluxo.py`; `revogar` em `esteira/sistemas.py`.

```python
acessos = {"email": [email], "github": recursos["github"], "chat": recursos["chat"], "nuvem": ["*"]}
```

São varridos todos os times e canais citados em qualquer bloco da política, inclusive os sensíveis. Na nuvem, `"*"` remove, pelo id, toda atribuição que a consulta por e-mail devolver. A repetição é a mesma `INSISTENCIA`.

**Por que não depende do modelo:** o e-mail vem do diretório (`consultar_colaborador`), não do modelo, e toda remoção é feita com esse e-mail ou com o id de uma atribuição dele. A pessoa precisa existir no diretório e ter o nome escrito no pedido; senão o fluxo pergunta.

## Como rodar

**Pré-requisitos:** Python 3.12 ou superior, [uv](https://docs.astral.sh/uv/) e uma chave do [Google AI Studio](https://aistudio.google.com/apikey). As portas 8000, 8100 e 8765 precisam estar livres.

**Variáveis do `.env`:**

| Variável | Obrigatória | Descrição |
|---|---|---|
| `GOOGLE_API_KEY` | sim | Chave do Google AI Studio. |
| `ESTEIRA_MODELO` | não | Modelo Gemini do agente. Vazio usa `gemini-3.5-flash-lite`. |

No plano gratuito a cota é diária e por modelo. No nosso projeto, o `gemini-3.5-flash` esgotou a cota durante os testes, por isso o padrão é o `flash-lite`. Confira os limites do seu projeto no AI Studio.

**Instalar:**

```bash
cp .env.example .env   # preencha GOOGLE_API_KEY
uv sync
```

**Subir os serviços da Nimbus**, cada um em um terminal, na raiz do projeto:

```bash
uv run nimbus-sistemas
```

```bash
uv run nimbus-diretorio
```

**Subir a API** em http://localhost:8000, em um terceiro terminal:

```bash
uv run esteira-api
```

Pare com Ctrl+C e suba com o mesmo comando: pedidos, pendências e trilhas continuam em `estado/`.

**Exemplo:**

```bash
curl -s -X POST localhost:8000/pedidos -H 'content-type: application/json' \
  -d '{"texto": "Admissão da Carla Mendes, engenheira de software plena no time de Risco, início em 10/03."}'
```

```bash
uv run nimbus-verificar --pessoa carla.mendes@nimbus.dev --time risco --cargo engenheiro-de-software --nivel pleno
```

**Rotas:**

| Rota | Resposta |
|---|---|
| `POST /pedidos` `{"texto": "..."}` | 201 com `pedido_id`, `situacao`, `pendencia`, `pedido` e `acessos` |
| `POST /pedidos/{pedido_id}/respostas` `{"pendencia_id": "...", "resposta": {"texto": "..."}}` ou `{"aprovado": true}` | 200 com o mesmo objeto, ou 409 se a pendência não existe nesse pedido |
| `GET /pedidos/{pedido_id}` | 200 com o mesmo objeto |
| `GET /pedidos/{pedido_id}/trilha` | 200 com a lista em ordem: `horario`, `etapa` e `detalhe` |

Pedido inexistente responde 404. Corpo fora do formato responde 422 e não consome a pendência.

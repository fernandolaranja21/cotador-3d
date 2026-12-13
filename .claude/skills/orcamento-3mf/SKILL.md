---
name: orcamento-3mf
description: Orça uma impressão 3D a partir de um arquivo enviado na conversa (.3mf, .stl ou .gcode) — fatia o modelo, descobre gramas e horas e calcula o preço com a precificação do Cotador 3D do Fernando (impressoras X2D, Qidi Max 4, Hi Combo, Creator 5 Pro; filamentos e custos cadastrados). Use sempre que chegar um arquivo 3D com pedidos como "quanto fica", "orça isso", "fatia esse 3mf", "quanto pesa/quanto tempo", ou quando o cliente mandar um modelo para cotação.
---

# Orçamento de arquivo 3D

Quem usa: o Fernando, geralmente pelo celular, encaminhando um arquivo que um cliente mandou. Responda em português, curto, com o preço logo no começo.

## Passo a passo

1. **Ache o arquivo.** Em conversas do claude.ai os anexos ficam em `/mnt/user-data/uploads/`; no Claude Code, use o caminho do anexo. Aceita `.3mf` (inclusive projetos do Bambu Studio/OrcaSlicer/PrusaSlicer e arquivos `.gcode.3mf` já fatiados), `.stl` e `.gcode`. Se vier `.zip`, extraia numa pasta nova e use o `.3mf`/`.stl` de dentro. Outros formatos (`.obj`, `.step`): diga que precisa de `.3mf` ou `.stl`.

2. **Garanta o fatiador** (só se o arquivo não for `.gcode` nem `.gcode.3mf`):
   - `command -v prusa-slicer` — se existir, siga.
   - Se não existir, tente uma vez instalar: `sudo apt-get install -y prusa-slicer` (ou sem `sudo`, se já for root), com limite de uns 4 minutos (`timeout 240`). Se falhar (sem rede, sem permissão), siga mesmo assim: o script cai sozinho no modo estimativa e avisa.

3. **Dados de preço atualizados (se der).** O arquivo `dados/cotador.json` é um retrato da configuração do cotador (ele não vai para o GitHub; sem ele, o script usa `dados/cotador.exemplo.json` e avisa com "ATENÇÃO" — nesse caso diga ao usuário que o preço não vale). Se houver ferramentas da Cloudflare nesta conversa, leia os dados atuais do banco D1 `cotador` (id `60237f19-6d18-40a2-8a6c-ac2a358e76b4`) com
   `SELECT col, id, data FROM docs WHERE col IN ('config','filamentos')`
   e grave um JSON `{"config": <data de config/geral>, "filamentos": [{"id": id, ...data}, ...]}` num arquivo temporário para passar em `--config`. Se não houver, use o retrato e não comente sobre isso, a menos que o preço pareça estranho.

4. **Rode o orçamento** (a partir da pasta desta skill):
   ```
   python3 scripts/orcar.py ARQUIVO [opções] --json /tmp/orcamento.json
   ```
   Opções úteis — use só o que o pedido disser:
   - `--impressora x2d|qidi|hicombo|c5pro` (padrão: X2D; aceita apelidos como "bambu", "creality", "flashforge")
   - `--filamento "esun branco"` ou `--filamento 3` (número do cadastro); `--preco-kg 120`; `--material PETG`
   - `--qtd 10` (cópias do arquivo inteiro — o script calcula quantas cabem por mesa)
   - `--preenchimento 20`, `--paredes 3`, `--camada 0.16`, `--suporte` / `--sem-suporte`
   - `--embalagem 5 --insumos 2 --licenca 0` (R$ do pedido)
   - `--acrescimo 80` (qual opção de acréscimo destacar na mensagem; padrão é o 2º da lista)
   - `--refatiar` (ignorar o fatiamento que veio salvo no arquivo)
   - `--listar` mostra impressoras e filamentos cadastrados.

   Se o usuário não disser impressora ou filamento, **não pergunte antes**: use o padrão e diga no final qual foi usado, oferecendo refazer com outro.

5. **Responda** com base na saída do script (ele já imprime um relatório em Markdown):
   - Primeira linha: preço destacado e por peça, gramas e tempo total.
   - A tabela das 4 opções de acréscimo.
   - O modo usado, em uma linha: **exato** (arquivo já fatiado), **fatiado com PrusaSlicer** (perfil aproximado da impressora, ±10–15% no tempo) ou **estimativa pela geometria** (±20–30%, recomendar conferir no fatiador antes de fechar).
   - As observações do script que importam (não cabe na mesa, várias cores/purga, suporte).
   - A mensagem pronta para o cliente, num bloco de código para copiar.
   Não invente números: tudo vem da saída do script.

## Depois do orçamento (só se o usuário pedir)

- **Outro cenário:** rode de novo com as opções novas (outra impressora, filamento, quantidade, acréscimo).
- **Salvar no histórico do cotador** (precisa das ferramentas da Cloudflare): insira em `docs` uma linha com `col = 'orcamentos'`, `id` = 16 letras/números aleatórios, `updated_at` = agora (ISO), e `data` = JSON:
  ```json
  {"orc": {"nome": "<nome>", "cliente": "<cliente>", "mesas": [{"g": <paraCotador.g>, "h": <paraCotador.h>, "q": <paraCotador.q>}],
           "impId": "<id da impressora nos custos>", "filId": "<id do filamento ou ''>", "embalagem": "", "insumos": "", "licenca": "",
           "setupMin": "", "acabMin": "", "atendMin": "", "margemIdx": <índice do acréscimo>, "exemplo": false},
   "criadoEm": "<ISO>", "nome": "<nome>", "cliente": "<cliente>", "impressora": "<nome>", "filamento": "<nome>",
   "gramas": <totais.gramas>, "horas": <totais.horas>, "pecas": <totais.pecas>, "mesas": <totais.mesas>,
   "custo": <custos.custo>, "margem": <acréscimo>, "preco": <preço>, "porPeca": <preço/peças>}
  ```
  Use os valores do `--json`. Para mais de uma mesa, repita `{"g","h","q"}` em `orc.mesas` com `paraCotador`. Mostre o que vai gravar e peça confirmação antes.

## Ajustar a precisão

`dados/impressoras.json` tem um perfil por impressora (mesa, velocidades, acelerações) e dois fatores. Se o usuário contar que uma impressão real levou X horas e o orçamento dizia Y, ajuste `fatorTempo` da impressora para `X/Y` (o mesmo para peso com `fatorPeso`) e diga o que mudou. No claude.ai, a mudança só vale para esta conversa — para ficar, o arquivo precisa ser atualizado no pacote da skill (repositório `cotador-3d`, pasta `.claude/skills/orcamento-3mf`).

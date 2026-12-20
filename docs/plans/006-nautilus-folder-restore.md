# 006 — Nautilus volta no workspace certo, mas sempre em `Home`

**Status:** aberto. Sintoma medido no host (restore real depois de um freeze,
2026-09-28) e reproduzido no lab (2026-09-29). Nenhum código escrito ainda.

## O que foi medido

**No host, restore de 2026-09-28 17:00** (depois de um freeze), trecho do
`last-restore.log`:

```
[7/12] org.gnome.Nautilus: restored → ws3
```

A janela voltou no workspace certo, com o título `Home`. Para o usuário, o
Nautilus "não abriu", porque a pasta que ele tinha aberta não voltou.

**No lab, 2026-09-29**, com o `main` em `6c6620e` sincronizado no guest:

| etapa | resultado |
|---|---|
| `nautilus --new-window ~/Documents/teste-oma` | na tela: ws8, título `'teste-oma'` |
| `omasession save` | `title = "teste-oma"`, `launch_cmd = "nautilus --new-window"` |
| `pkill nautilus`, depois `omasession restore` | `[1/1] org.gnome.Nautilus: restored → ws8` |
| na tela depois do restore | ws8, título `'Home'` |

Mesmo quando o Nautilus foi lançado com o caminho explícito, o caminho não
chega ao snapshot.

Isso não é regressão. A restauração de pasta do Nautilus nunca existiu. O
teste de reboot de 2026-09-09 (`docs/plans/004`) só conferia se a janela
voltava, não onde ela abria.

## Por que acontece

- `lib/resolve.py` resolve o Nautilus pelo `.desktop` (`org.gnome.Nautilus`
  está na lista de `resolve.py:70`), e o `Exec=` sem os field codes vira
  `nautilus --new-window`. Nenhuma pasta entra no `launch_cmd`
  (`lib/capture.py:96`).
- O Nautilus é instância única. Um processo serve todas as janelas, e o
  `/proc/<pid>/cmdline` dele reflete só o primeiro lançamento. No host, as três
  janelas abertas (`Home`, `Downloads`, `diagnosticos`) pertencem ao mesmo pid,
  e o cmdline é `/usr/bin/nautilus --new-window`. Então o cmdline não serve de
  fonte.
- `child_cwd()` também não ajuda. O Nautilus não tem um shell filho cujo cwd
  seja a pasta exibida.
- O que sobra no snapshot é o título, e o título traz só o **nome** da pasta
  (`teste-oma`, `Downloads`), não o caminho.

## Como restaurar, uma vez que o caminho seja conhecido

`nautilus --new-window <caminho>` abre a pasta certa. Isso foi medido no lab: o
título ficou `'teste-oma'`. Resolver o caminho é a parte difícil. Relançar
com o caminho é trivial.

## Opções para descobrir o caminho, da mais forte para a mais fraca

### A. Perguntar ao próprio Nautilus (não verificado)

O Nautilus implementa `org.freedesktop.FileManager1` no D-Bus. **Hipótese a
confirmar antes de qualquer código:** que ele exponha uma propriedade com as
localizações abertas por janela. Se existir, dá o caminho exato sem
heurística.

Primeira checagem, no lab e no host:

```sh
busctl --user introspect org.freedesktop.FileManager1 /org/freedesktop/FileManager1
```

Mesmo que exista, sobra um problema: casar cada localização com a janela
certa do Hyprland (`address`). Se a propriedade trouxer só localizações, sem
identificador de janela, o título continua sendo a chave. Nesse caso, a A
elimina a ambiguidade de caminho, mas não a de duas janelas com o mesmo nome
de pasta.

### B. Título, mais busca em lugares conhecidos, só com resposta única

Com o nome da pasta, procurar candidatos em um conjunto pequeno e explícito:

- os diretórios XDG do usuário (`Documents`, `Downloads`, ...), mais `$HOME`
- os bookmarks do GTK (`~/.config/gtk-3.0/bookmarks`)
- um nível abaixo de cada um desses

Restaurar a pasta **só se houver exatamente um candidato**. Com zero ou mais
de um, volta em `Home` como hoje, com o motivo no log
(`folder 'Downloads' ambiguous: 2 candidates`). É o mesmo princípio do
fallback por título que `child_cwd(allow_title=...)` já aplica: usar o título
só quando ele identifica uma única resposta.

Custo: não cobre pasta fora desse conjunto, e busca em disco durante o
snapshot precisa de teto de tempo (o timer roda a cada 30s).

### C. Descartada: cmdline do processo

Descartada pelo motivo acima. Instância única, cmdline congelado no primeiro
lançamento.

## Casos que não são pasta

Títulos como `Recent`, `Trash`, `Starred`, `Other Locations` e locais de rede
não são caminhos. Precisam ser reconhecidos e restaurados como `Home` (ou pela
URI equivalente, `recent:///`, `trash:///`, se o Nautilus aceitar na linha de
comando). Não devem ser tratados como "pasta não encontrada".

## Plano proposto

1. **Medir a opção A** no lab e no host. Se a propriedade existir, registrar
   aqui o formato exato antes de decidir.
2. Escolher A, B, ou A com B como fallback, com base na medição.
3. **Regressão primeiro** (fluxo do projeto): um caso em `test/` com um
   snapshot de Nautilus cujo título é uma pasta única. Ele deve falhar hoje
   (o `launch_cmd` sai sem caminho) e passar com o fix. Outro caso para
   ambiguidade, que deve continuar voltando em `Home`, com o motivo no log.
4. No `resolve`/`capture`: quando a pasta for resolvida, o `launch_cmd` vira
   `nautilus --new-window <caminho citado>`.
5. **Lab**: repetir o cenário da tabela acima, esperando o título
   `'teste-oma'` depois do restore. Depois, um cenário com duas janelas de
   pastas diferentes e um com nome ambíguo.

## Fora do escopo deste plano

- **Religar o que rodava nos terminais.** Foi pedido na mesma conversa, mas
  ainda depende de uma decisão do usuário: Herdr (panes e agents) ou programa
  em primeiro plano de terminal comum. Vira plano próprio (007) quando isso
  estiver decidido. Ver a fronteira já registrada no `005`: o plugin reanexa,
  mas não reconstrói o conteúdo de um multiplexador.
- **Remmina**: no mesmo restore de 2026-09-28, uma das duas janelas falhou
  (`[6/12] org.remmina.Remmina: no window after 15s`). É um sintoma separado,
  que não foi investigado.

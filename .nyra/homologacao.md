# Homologação

gate: desktop/** __init__.py commands.py quota_cache.py plugin.yaml

## Subir o sistema

- App real: clone do hermes-agent no commit que o usuário roda (`python3 hermes.py runtime info`), com os patches de `hermes-kubernetes`, numa bancada própria. Nunca em `~/.hermes`.
- Build: Node e pnpm nas versões fixadas pelo clone, venv Python 3.14, `pnpm run build` em `apps/desktop`. Sem `g++`, usar o prebuild `@lydell/node-pty-linux-x64`.
- Electron sem servidor X: `--ozone-platform=headless`.
- Base do teste: `apps/desktop/e2e/fixtures.ts` (`mockBackend`), com HERMES_HOME descartável.
- Widget: `<HERMES_HOME>/desktop-plugins/quota/plugin.js`.
- CLI: plugin sintético que responde `quota status|refresh|monitor` sem rede, controlado por arquivo e por perfil.

## Armadilhas

- O painel lateral exige `hermes.plugin.quota.showDockedPane=true`, a barra lateral direita aberta e janela larga (1600x1000).
- Perfil novo só tem `quota` depois de instalar o plugin nele e incluí-lo em `plugins.enabled`.
- Notificação do sistema só sai com a janela sem foco. Provar primeiro que uma leitura acima de 80% notifica.
- Chat sem dono pelo caminho real: rotina com `--deliver inbox`, aberta com clique na Caixa de entrada.
- Variar a duração do `quota refresh` (0, 1, 2 e 8 s) e a falha dele: o aviso de erro depende disso.

## Cenários

Mesmos dados em base e alvo, com captura:

1. Leitura boa, depois resposta ilegível.
2. Leitura boa, depois leitura vazia.
3. Chat sem dono com leitura gravada.
4. Dono some com leitura em andamento.
5. Fechar e reabrir o painel durante o erro.
6. Leitura normal: painel, barra `all` e `worst`, cartão e configurações.
7. Primeiro uso, sem leitura gravada.
8. Troca para perfil sem leitura.
9. Notificações com dados guardados.
10. Reversão: repor o `plugin.js` da base e recarregar.

## Medir

- Tempo com números, com aviso e vazio durante a falha.
- Tempo de abertura da página Quota (20 aberturas, p50 e p95).
- Erros, avisos e exceções no console.

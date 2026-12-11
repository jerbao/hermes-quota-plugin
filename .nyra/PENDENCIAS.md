# Pendências

- [x] 2026-12-11 (aceito pelo usuário como limite permanente, opção A) commands.py:519: `quota login --callback` recebe a URL OAuth de retorno (code/state) em argv, visível no ps/cmdline do pod enquanto roda. limite: código de uso único, expira com o stage, pod de um usuário só. gatilho: pod com outros usuários ou argv gravado em log. origem: 0514e16 (revisor-6, achado 2). card: t_992db4da

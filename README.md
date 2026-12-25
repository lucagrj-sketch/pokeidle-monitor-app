# PokeIdle Monitor

Programa desktop de janela única para acompanhar as gemas das contas
as 4 contas no PokeIdle, lendo a tela do IdleDeck.
Somente leitura: não joga, não compra, não vende e não saca.

- Um executável só (`PokeIdleMonitor.exe`), nada abre no navegador.
- Calibração e memória ficam em `%APPDATA%\PokeIdleMonitor`, então fechar
  e abrir não apaga nada e não precisa recalibrar.
- A média de gemas/dia é calculada desde a primeira coleta de cada conta,
  descontando saques e transferências registrados no próprio programa.
- Leitura estranha (queda ou salto grande) fica pendente de confirmação.

O executável é gerado pelo GitHub Actions (`.github/workflows/build-exe.yml`)
a cada push na `main` e publicado como release deste repositório.

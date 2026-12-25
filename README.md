# Coletor Cinemark

O código contém adaptadores para as cinco famílias de fontes documentadas nos 14 mercados. Salva respostas brutas compactadas, o estado mais recente de cada sessão, observações de disponibilidade e preços por categoria em SQLite. A cobertura real depende de acesso e validação por fonte.

Para executar e agendar a coleta no Databricks sem GitHub Actions, veja [databricks/README.md](databricks/README.md).

## GitHub Actions

O workflow `Coleta Cinemark` é agendado a cada hora cheia (UTC) e também aceita acionamento manual em **Actions → Coleta Cinemark → Run workflow**. A partir de 04:00 no horário local de cada país, a primeira execução ainda sem cadastro do dia busca as sessões de hoje; as seguintes atualizam assentos livres. O GitHub pode atrasar o início, e os países são processados em sequência, portanto 04:00 é a hora mínima para o cadastro, não uma garantia de início exato. Cada execução restaura o SQLite do artefato mais recente, coleta e publica três artefatos: `cinemark-sqlite` (banco), `cinemark-exports` (CSVs por país e consolidado) e `cinemark-log` (erros). Baixe-os pela página da execução em **Actions**. A retenção é de sete dias; copie os arquivos para armazenamento duradouro antes desse prazo se precisar guardar o histórico.

Para coletar sessões dos EUA, configure a variável de repositório `US_MOVIE_IDS` em **Settings → Secrets and variables → Actions → Variables**, com IDs separados por vírgula. Sem essa variável, o workflow cadastra apenas os cinemas americanos. Os demais países não precisam de credenciais no teste atual. O agendamento do GitHub pode atrasar ou perder ciclos sob carga, e execuções simultâneas são serializadas. O SQLite permanece nos artefatos, não no repositório. Se o artefato for removido ou expirar, a execução seguinte inicia um banco novo.

## Executar

Requer Python 3.12 ou superior; não há dependências externas.

```sh
python -m cinemark_collector --countries BR,AR,BO,CL,PY,PE,CR,SV,GT,HN,NI,PA,CO --db data/cinemark.db
```

Para executar continuamente a cada hora, acrescente `--loop`. O modo padrão `--mode auto` cadastra as sessões da data local de cada país a partir de 04:00 uma vez ao dia e, nos ciclos seguintes, atualiza somente `available` e o horário da observação nas sessões já cadastradas. Não reconsulta preços nesses ciclos. Uma coleta pontual de datas futuras exige `--mode full --days-ahead N`. `--per-host-per-minute 8` limita cada domínio a oito requisições por minuto; `--global-per-minute 80` limita o total. O processo deve ficar ativo em uma máquina ou serviço com armazenamento persistente.

O gatilho de uma hora é o próprio `--loop`: o processo executa um ciclo, espera até completar o intervalo contado desde o início do ciclo e executa outro. Se um ciclo durar mais de uma hora, o próximo começa logo após o anterior. Fechar o processo ou desligar a máquina interrompe a coleta. Para manter isso permanentemente, execute em um servidor ou serviço agendado com disco persistente.

Erros de requisição são registrados em `data/cinemark.log` (ou no caminho definido por `--log`) e na tabela `requests`. Falhas inesperadas de um país são registradas com traceback e os demais países do ciclo continuam. O arquivo gira ao atingir 5 MB e mantém três versões anteriores. A tabela `runs` mostra quantos erros ocorreram em cada ciclo.

Para EUA, passe os IDs atuais dos filmes com `--us-movie-ids 110907,...`. Sem eles, o coletor só atualiza o cadastro dos cinemas americanos. A documentação informa a rota de sessões por `movieId`, mas não uma rota de catálogo completa que permita descobrir todos os IDs automaticamente.

## Banco

- `requests`: resposta bruta compactada e resultado HTTP; inclui falhas.
- `theaters`: cadastro atual de cinemas.
- `sessions`: linha atual por país, cinema e sessão. O cadastro diário registra os dados da sessão; os ciclos seguintes alteram apenas assentos livres e o horário da observação.
- `session_observations`: histórico de disponibilidade, útil para auditoria e treinamento.
- `prices`: tarifa ofertada por sessão e categoria, sem estimar o mix efetivamente vendido.
- `runs`: contagem de requisições, erros e sessões em cada execução.
- `daily_collections`: país e data local cuja descoberta diária foi concluída.

Preço e ocupação ficam nulos onde não foram confirmados. No Brasil, preços por sessão são extraídos da tabela pública. As rotas brasileiras exigiram cabeçalhos de origem, referência e navegador no runner do GitHub para responder com JSON; o workflow de diagnóstico verifica essa condição. Nos EUA, `--us-movie-ids` permite extrair preços e disponibilidade do HTML da sessão; a taxa online exibida à parte não é calculada. Na Colômbia, o mapa é arquivado, mas os códigos de assento não são convertidos em bloqueado/comprado sem legenda validada. A página de preço colombiana é renderizada no cliente e a extração do valor ainda não foi implementada. Preços gerais por cinema não são atribuídos a sessões. O campo `occupied` do Brasil reproduz o status 3 da fonte e não prova uma venda.

O encerramento automático ocorre quatro horas após o horário de início registrado. Ajuste com `--end-grace-hours` se necessário. Sessões ausentes de uma resposta não são apagadas. As rotas de origem podem mudar; verifique os erros em `requests` e `runs`.

## Consulta rápida

```sh
python -m sqlite3 data/cinemark.db 'SELECT country, count(*) FROM sessions GROUP BY country;'
```

É possível executar e consultar o SQLite pelo terminal deste workspace, inclusive com ajuda do Codex no chat. Uma IDE como VS Code é opcional. Para abrir o `.db` visualmente, qualquer visualizador SQLite serve; ele não é necessário para a automação funcionar.

Uma coleta piloto real de um filme em um cinema argentino completou dois ciclos: 24 sessões no estado atual e 48 observações no histórico. Respostas públicas de BR, EUA e CO foram inspecionadas para corrigir parsers. O catálogo regional da América Central respondeu HTTP 403 neste ambiente; seu adaptador foi testado com resposta simulada e ainda precisa de validação ao vivo. O cliente pausa um domínio após 403 e respeita `Retry-After` em 429. A primeira execução geral deve ser monitorada para identificar outras diferenças de formato. O ambiente de execução precisa permitir conexões HTTPS de saída; no sandbox padrão deste workspace elas foram bloqueadas.

## Exportar por país e consolidar

```sh
python -m cinemark_collector.export --db data/all_countries.db --output-dir exports/consolidado
```

O comando cria um CSV por país, `consolidado.csv` com as mesmas colunas e `cobertura.csv` com contagens de cinemas, sessões, observações, tarifas e erros. Cada linha de sessão inclui `prices_json` com todas as categorias ofertadas. No Brasil, `preco_inteira_total` e `preco_meia_total` correspondem às tarifas Inteira e Meia. Nos EUA, `preco_inteira_total` usa General Admission quando existe, ou Matinee; `preco_meia_total` usa a tarifa Child como referência solicitada, não uma meia-entrada legal. Os totais refletem apenas as parcelas incluídas pela fonte. Países sem sessões confirmadas recebem apenas o cabeçalho e aparecem com zero na cobertura.

Quando a coleta roda em bancos separados por mercado, use `python -m cinemark_collector.combine --source-dir data --db data/consolidado.db --output-dir exports/consolidado`. Esse comando também cria `cinemark-consolidado.zip` com o SQLite consolidado e todos os CSVs. Os bancos de origem preservam o vínculo completo entre requisições brutas e observações.

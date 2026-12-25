# Executar a coleta no Databricks

O Job usa o código Python deste repositório. As requisições HTTP saem do compute do Databricks. O SQLite é copiado do Volume para o disco local do driver durante a execução e devolvido ao Volume ao final; isso evita executar transações SQLite diretamente sobre o armazenamento do Volume. As tabelas Delta servem para consulta e modelagem.

## 1. Criar o Volume e importar o histórico

Primeiro, descubra o catálogo ativo no SQL Editor:

```sql
SELECT current_catalog() AS catalogo, current_schema() AS esquema;
```

Se `default.cinemark` já foi criado com sucesso, ele é o Volume `cinemark` no esquema `default` do catálogo ativo. Caso contrário, execute `CREATE VOLUME IF NOT EXISTS default.cinemark;` com o catálogo correto selecionado. Substitua `<catalogo>` abaixo pelo valor retornado por `current_catalog()`.

Em **Catalog Explorer → <catalogo> → default → Volumes → cinemark**, use **Upload files** para enviar o `cinemark.db` mais recente, baixado do artefato `cinemark-sqlite` da última execução do GitHub Actions. O destino precisa ser `/Volumes/<catalogo>/default/cinemark/cinemark.db`. O arquivo deve ficar na raiz do Volume, não dentro de uma pasta adicional. Sem ele, o Job inicia uma base vazia. O disparo automático do GitHub Actions foi desativado para evitar duas coletas independentes; ele continua disponível para acionamento manual.

## 2. Criar um Job

Em **Workflows → Jobs → Create Job**, configure:

| Campo | Valor |
|---|---|
| Nome | `Coleta Cinemark Databricks` |
| Fonte | Git |
| Provedor | GitHub |
| URL | `https://github.com/Dsilvertorr3/Cinemark-Stock-Prediction.git` |
| Branch | `main` |
| Tipo de tarefa | Python script |
| Arquivo | `databricks/collect_job.py` |
| Parâmetros | Pode deixar vazio se o Volume for `/Volumes/workspace/default/cinemark`; caso contrário, use `--volume-path` e o caminho correto como dois argumentos da tarefa Python |
| Compute | Serverless Jobs, se disponível; caso contrário, um cluster com Unity Catalog, PySpark e Delta |
| Máximo de execuções simultâneas | `1` |
| Timeout | pelo menos `6 horas` para a primeira coleta completa |

Configure o agendamento a cada quatro horas, ancorado às 05:00 no fuso `America/Sao_Paulo`: 01:00, 05:00, 09:00, 13:00, 17:00 e 21:00. A expressão Quartz é `0 0 1,5,9,13,17,21 * * ?`. O modo `auto` cadastra as sessões de cada país na primeira execução após as 04:00 no horário local e atualiza os assentos livres nas seguintes. A atualização consulta todas as sessões cadastradas para o dia local, mesmo após o horário de início; a fonte pode deixar de retornar dados. Um ciclo que ultrapasse o próximo horário atrasa ou pula a execução conforme a configuração do Job. Às 01:00, o Brasil já está no dia seguinte e não revisita sessões do dia anterior.

Nos EUA, o Job descobre filmes e sessões pela programação de cada cinema, sem parâmetros adicionais. `--us-movie-ids` só é necessário como alternativa se essa rota falhar. Para uma coleta pontual de diagnóstico, acrescente `--countries BR --mode full --skip-seatmaps` e retire esses parâmetros após o teste. O parâmetro `--skip-seatmaps` não consulta a disponibilidade brasileira nessa execução.

## 3. Conferir o resultado

Execute **Run now** uma vez, confira o log e consulte:

```sql
SELECT country, count(*) AS sessoes
FROM default.cinemark_consolidado
GROUP BY country
ORDER BY country;

SELECT category, count(*) AS tarifas
FROM default.cinemark_prices
WHERE country = 'BR'
GROUP BY category
ORDER BY category;
```

O Job cria `cinemark_theaters`, `cinemark_theater_movies`, `cinemark_sessions`, `cinemark_session_observations`, `cinemark_prices`, `cinemark_requests`, `cinemark_runs`, `cinemark_daily_collections` e `cinemark_consolidado` em `<catalogo>.default`. No Volume, mantém `cinemark.db`, `cinemark.previous.db`, `cinemark.log` e `exports/` com CSVs por país, `consolidado.csv` e `cobertura.csv`.

O primeiro teste deve confirmar acesso HTTPS às fontes a partir do compute do Databricks. O HTTP 200 observado no ambiente Codex e no runner do GitHub com cabeçalhos ajustados não garante o mesmo resultado no Databricks. Se uma fonte responder 403 ou 429, a falha aparece no log e na tabela `cinemark_requests`.

O Job sincroniza com Delta apenas os registros alterados desde a última sincronização concluída. Mantém o SQLite e os CSVs no Volume como cópias de recuperação e inspeção. As requisições brutas ficam compactadas na coluna `body_gzip` de `cinemark_requests`.


Se a coleta terminar e a primeira sincronização Delta falhar, o SQLite já terá sido salvo no Volume. Na execução seguinte, enquanto `delta_sync_state.json` não existir, o Job sincroniza esse banco sem repetir as requisições. Depois da sincronização bem-sucedida, volta ao modo de coleta normal.

O limite padrão é de sessenta requisições por minuto por domínio, exceto `www.cinemark.com`, que começa em vinte por minuto após respostas 429 observadas no Databricks. O teto global é oitenta por minuto. `--us-per-minute` altera o limite inicial dos EUA; um 429 reduz automaticamente a taxa pela metade e respeita `Retry-After`. O cadastro americano consulta primeiro a programação de todos os cinemas e só depois tenta os mapas. Um 404 de mapa não impede a consulta dos demais cinemas. O limite padrão `--us-seatmap-max 1000` evita que milhares de páginas de mapa façam o Job ultrapassar o próximo agendamento; por isso algumas sessões podem ficar apenas com a disponibilidade básica, sem preço. Respostas HTTP 200 com a página `Showtime Not Found` também não fornecem assentos nem preços. Monitore `cinemark_requests`, `cinemark_runs` e a linha `US: programação consultada em ... cinemas` no log.

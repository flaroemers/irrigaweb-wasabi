# IrrigaWeb Wasabi

Trabalho acadêmico de Integração de Sistemas para Automação (CAC3024/UFSC). Simula o controle térmico de água para um cultivo teórico de wasabi em Urupema/SC. Não aciona hardware real. A condição meteorológica vem de modelo do Open-Meteo, não de uma estação no cultivo.

```mermaid
flowchart LR
  W[Navegador / SCADA-LTS] --> A[API Flask / Gunicorn]
  S[Simulador Python / SciPy] --> A
  R[Referência automática opcional] --> A
  A --> M[MySQL e volume Docker]
  A --> O[Open-Meteo]
```

## Executar localmente

1. Instale Docker com Compose v2. Copie `.env.example` para `.env` e substitua **as duas senhas** e **os dois tokens** por quatro valores fortes e distintos. Um gerenciador de senhas pode gerar valores hexadecimais de 32 bytes. Não edite o exemplo com os valores reais e nunca envie `.env` ao Git.
2. Rode `docker compose up -d --build --wait`. Abra <http://localhost:5000/>. O padrão de publicação no host é loopback; a porta MySQL também fica no loopback. Se a porta estiver ocupada, use `API_PORTA` ou ajuste o mapeamento no ambiente local.
3. Aguarde a primeira gravação (~40 s após a partida do simulador em 1×). Rode `python ferramentas/verificar_lotes_online.py` para checar a API, dois lotes consecutivos, clima, UTC, XML e bloqueio de escrita anônima.
4. Opcional: para a referência automática, acrescente `-f docker-compose.yml -f docker-compose.referencia.yml` entre `compose` e `up`. Para o SCADA-LTS, rode `python scada/gerar_configuracao.py <URL-DO-CONTROLADOR-ALCANCAVEL-PELO-SCADA>` e importe o JSON gerado; a fonte HTTP Retriever lê `/api/v1/controladores/1` a cada 10 s. O SCADA roda separadamente e não precisa do token para consultas. Ajuste alarmes ao modo usado; `No change` em `tin_c` não é heartbeat.
5. Pare com `docker compose stop`. O volume `dados_mysql` preserva os dados; não use `down -v` quando quiser mantê-los.

## Publicar na Internet (túnel da Cloudflare)

Opcional: dá um endereço HTTPS público para a API local, sem conta e sem abrir portas no roteador.

1. Com a API rodando (passo 2 acima), instale o [cloudflared](https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/) (no Windows: `winget install --id Cloudflare.cloudflared`).
2. Rode e deixe o terminal aberto, pois fechá-lo derruba o endereço:

   ```
   cloudflared tunnel --protocol http2 --url http://localhost:5000
   ```

   Use `--protocol http2`: muitas redes bloqueiam o QUIC (UDP 7844), protocolo padrão do cloudflared, e o túnel sobe sem conexão (`tls: no application protocol`).
3. Copie o endereço `https://<nome>.trycloudflare.com` que aparece no quadro "Your quick Tunnel has been created" (ou consulte `http://127.0.0.1:20241/quicktunnel`). Ele pode levar até 1 minuto para responder.
4. Confira com `python ferramentas/verificar_lotes_online.py https://<nome>.trycloudflare.com`. Para o SCADA-LTS, gere a configuração com `<endereço>/api/v1/controladores/1` (passo 4 acima).

O endereço muda a cada execução do túnel. Se a Cloudflare responder `429`, espere alguns minutos antes de tentar de novo. Leituras (GET) ficam públicas; escritas continuam exigindo os tokens do `.env`.

## API, dados e controle

| Método e rota, sob `/api/v1` | Uso |
|---|---|
| `GET /health` | Verifica API e banco. |
| `GET /controladores/1` | Estado atual e idade da telemetria. |
| `GET /controladores/1/telemetrias/lote` | Último lote confirmado (`lote_id` e cinco passos em ordem); vazio até confirmar o primeiro lote da revisão. |
| `GET /controladores/1/telemetrias?ordem=recentes&limite=5` | Histórico recente; também aceita `inicio`, `fim`, `sentido` e `offset`. |
| `GET /controladores/1/ambiente` / `GET /previsao` | Condição atual modelada de Urupema e previsão horária. |
| `POST /controladores/1/comandos` / `GET /comandos/{id}` | Envia comando com token do operador e acompanha estado. |
| `GET /controladores/1/comandos?estado=aplicado` | Lista filtrada. |
| `POST /controladores/1/telemetrias/lote` | Ingestão: `{"quadros": [...]}` de cinco passos consecutivos, token do simulador. |

Use `Accept: application/xml` para a resposta XML. Comandos aceitam JSON ou XML. Um lote novo retorna `201`; um reenvio idêntico retorna `200` com os mesmos IDs; mesma chave com conteúdo diferente ou sobreposição de passos retorna `409` sem gravar parte do lote. A API usa uma transação para os cinco quadros e a identidade do lote. As chaves únicas são `(controlador_id, sessao_id, sequencia)` no quadro e `(controlador_id, sessao_id, primeira_sequencia)` no lote, cujo conteúdo é verificado por SHA-256. `db/init.sql` cria seis tabelas: controladores, lotes, telemetrias, comandos, eventos e previsões. Telemetrias anteriores continuam consultáveis no histórico, mas não são agrupadas retroativamente.

`simulador/modelo_pi.py` porta planta, discretização ZOH, observador e ganhos a partir do controlador MATLAB de origem. A variante com referência automática usa também um perfil diário em `referencia_auto/perfil_urupema.py`. A condição atual do Open-Meteo, o ruído uniforme independente de `[-1,+1] °C` e o pulso manual opcional formam a entrada ambiente. A telemetria distingue clima `atual`, `retida` ou `base` e registra UTC de clima, coleta e recepção, além do tempo simulado. Os arquivos originais MATLAB e dados do Projeto Integrador não fazem parte deste pacote.

Em 1×, o intervalo nominal é 50 s entre lotes; em 60× é 0,83 s. Não use 60× continuamente sem retenção, backup e monitoramento de disco. A fila repete falhas transitórias com atraso crescente, sinaliza problemas de conexão/configuração e descarta com registro o lote definitivamente rejeitado para liberar o próximo. É volátil e limitada a 12 lotes: uma queda longa ou reinício pode perder dados ainda não confirmados. A idade da telemetria conta desde `medido_em`, não da chegada do lote. O término de um pulso só é inferido de amostras do seu comando, não de lotes históricos de outro pulso.

## Publicação e segurança


- O Compose local restringe as portas ao loopback por padrão. API e simuladores usam usuário sem privilégios, sem capabilities e sistema de arquivos raiz somente leitura. POSTs falham fechados com token vazio. Não cole tokens em páginas HTTP acessadas pela LAN ou pela Internet.
- O token de operador e o de simulador têm funções distintas; não reutilize valores entre ambientes. Ao fazer teste de escrita, use uma cópia descartável (o verificador legado `ferramentas/verificar_api.py` cria comandos e linhas de teste; não é a checagem somente leitura).
- Antes do primeiro envio ao GitHub, faça revisão dos arquivos que o Git adicionará e combine titularidade/licença com a equipe. Não importe o histórico do vault nem inclua capturas da rede privada.

Fonte meteorológica: [Open-Meteo](https://open-meteo.com/en/docs) (dados CC BY 4.0).

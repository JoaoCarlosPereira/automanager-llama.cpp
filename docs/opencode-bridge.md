# Ponte experimental para OpenCode

A ponte fornece `/v1/models` e `/v1/chat/completions` para modelos gratuitos dos provedores conectados no cliente oficial. É um processo separado: ainda não há card nem integração com o proxy inteligente do AutoManager.

É necessário instalar e autenticar o OpenCode para o usuário que executará o servidor. Execute o servidor e a ponte apenas em loopback. Defina senhas fortes diferentes para os dois serviços; o servidor OpenCode usa autenticação HTTP básica e a ponte usa bearer token. Não compartilhe essas senhas.

Em um terminal, no diretório de trabalho que deseja usar para as sessões do OpenCode:

```bash
export OPENCODE_SERVER_PASSWORD='escolha-uma-senha-forte'
/path/to/opencode serve --hostname 127.0.0.1 --port 14096
```

Em outro terminal, no diretório do AutoManager:

```bash
export OPENCODE_SERVER_PASSWORD='a-mesma-senha-do-servidor'
export OPENCODE_BRIDGE_KEY='escolha-outra-chave-forte'
.venv/bin/uvicorn opencode_bridge:app --host 127.0.0.1 --port 14097
```

`GET http://127.0.0.1:14097/v1/models` e `POST http://127.0.0.1:14097/v1/chat/completions` exigem `Authorization: Bearer <OPENCODE_BRIDGE_KEY>`. Use um ID devolvido por `/v1/models`, por exemplo `opencode/deepseek-v4.1-flash-free`.

A ponte aceita somente uma mensagem de texto do usuário, sem streaming, ferramentas, imagens, parâmetros de amostragem ou histórico. Requisições com recursos não suportados são rejeitadas. Cada chamada cria e apaga uma sessão própria; pedidos de permissão para ferramentas locais cancelam a chamada. Isso não constitui uma sandbox de processos: use apenas instalação e configuração do OpenCode confiáveis. O resultado é a resposta do agente OpenCode, e não uma chamada bruta ao modelo. Limites e disponibilidade são determinados pelo OpenCode; a ponte não verifica a cobrança.

## Experimento: ferramenta externa

Em 30/10/2026, com o OpenCode 1.19.5 e o modelo `opencode/deepseek-v4.1-flash-free`, foi testado um plugin local em um diretório temporário. Ele registrou a ferramenta `external_double`, com um argumento numérico, e sua função `execute` aguardou um resultado externo. A sessão foi criada com todas as permissões configuradas como `ask`.

O modelo chamou `external_double` com `{"number": 21}`. O plugin disponibilizou nome, argumentos, ID da sessão e ID da chamada; o cliente de teste forneceu `42`; o OpenCode retomou a execução e respondeu `42`. O servidor de teste foi encerrado e a sessão apagada. A função de teste não executou comandos no sistema.

Isso demonstra uma chamada e retomada dentro da mesma sessão OpenCode. Ainda não implementa o protocolo de ferramentas de `/v1/chat/completions`: um cliente OpenAI recebe `tool_calls` em uma resposta e envia os resultados numa requisição posterior. Para suportar esse protocolo, é necessário correlacionar as requisições com a sessão suspensa, definir expiração e cancelamento, lidar com chamadas simultâneas, registrar os schemas e nomes das ferramentas fornecidas pelo cliente e controlar permissões. Também faltam streaming e suporte a históricos existentes. O experimento não valida essas situações nem demonstra que nomes e schemas de ferramentas possam ser atualizados dinamicamente sem reiniciar a instância.

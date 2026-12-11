# nebuly-backend

Dois serviços para o plano **gratuito** do Render + um PostgreSQL gratuito (`render.yaml`):

| Serviço | Pasta | Faz |
|---|---|---|
| **nebuly-social** | `social/` | contas (login Google, sem senhas), perfis, busca de usuários, amizades, bloqueio/denúncia, presença online/offline e notificações em **tempo real (SSE)**, tudo no PostgreSQL |
| **nebuly-media** | `media/` | pesquisa, metadados e downloads autorizados via yt-dlp, gallery-dl, Instaloader, Cobalt e universalDownloader (Docker); os auxiliares ficam internos ao container |

## Publicar (uma vez)
1. Crie um repositório vazio no GitHub (ex.: `nebuly-backend`) e envie esta pasta:
   ```bash
   cd nebuly-backend && git init && git add . && git commit -m "backend nebuly" && git branch -M main
   git remote add origin https://github.com/SEU_USUARIO/nebuly-backend.git && git push -u origin main
   ```
2. Render > **New > Blueprint** > escolha o repositório. Preencha quando pedir:
   - `NEBULY_GOOGLE_CLIENT_IDS` (nos dois serviços): o **mesmo** Client ID do Google que está em `nebuly.googleClientId` no app;
   - `AUTHORIZED_DOMAINS` (mídia): sites que **você** autoriza para download (ex.: `archive.org`). Vazio = só conteúdo Creative Commons;
   - `AUTHORIZED_CHANNELS` (mídia, opcional): `extrator:id`.
3. Quando os dois estiverem "Live": `https://nebuly-social.onrender.com/v1/health` e `https://nebuly-media.onrender.com/v1/health` (os endereços reais aparecem no painel).
4. No app (`local.properties`): `nebuly.backendUrl=https://<nebuly-social>.onrender.com` e `nebuly.mediaBackendUrl=https://<nebuly-media>.onrender.com`.

## API social (`/v1`, `Authorization: Bearer <ID token do Google>`)
`POST /me` (cria/atualiza o perfil = cadastro) · `GET /me` · `GET /usernames/{u}` · `GET /users?q=` · `GET /users/{u}` · `GET /friends` · `GET /friends/requests/incoming|outgoing` · `POST /friends/{u}/request|accept|decline|cancel|remove` ·
`GET /blocks` · `POST /blocks/{u}` · `POST /blocks/{u}/remove` · `POST /reports` · `GET /notifications?unread=1` · `POST /notifications/read` · `GET /events` (SSE: `hello`, `notification`, `presence`, `: ping`) · `GET /health` (público).
Compatível com o `BackendClient` já existente no app.

## API de mídia
`GET /health` (público) · `GET /capabilities` · `GET /search?q=&source=youtube|soundcloud&limit=` · `GET /analyze?url=` · `POST /download {url, kind: audio|video, audioFormat, bitrateKbps, height, container}`.
**Não há endpoint de streaming ao vivo**: o servidor não extrai fluxos para tocar fora do player oficial. Baixar é permitido só com base de direito (licença Creative Commons ou fonte autorizada por você); ao vivo, playlists, DRM e acesso restrito são sempre recusados.

## Segurança
Sem segredos no app/repositório (tudo em variáveis de ambiente) · tokens verificados no endpoint do Google (audiência conferida) · limite de requisições por usuário e por IP · corpo ≤ 16 KB/8 KB · CORS só para origens listadas em `CORS_ORIGINS` (o app Android não precisa) · SSRF: só http(s) público, nome resolvido e qualquer IP interno bloqueado · downloads só em pasta temporária apagada ao fim, 1 por vez, limites de duração/tamanho · logs sem tokens.

## Limites reais do plano gratuito (leia)
- Serviços gratuitos **dormem após ~15 min sem uso** e a primeira chamada demora (cold start); presença/SSE não serve para "manter acordado".
- As horas gratuitas (750/mês) são **compartilhadas** pelos serviços web gratuitos do mesmo workspace.
- O PostgreSQL gratuito do Render **expira** (segundo a documentação do Render que conheço: 30 dias, com um período de carência); para dados permanentes use um plano pago ou um Postgres gratuito externo (Neon, Supabase): basta trocar `DATABASE_URL`. Confirme os prazos no painel.
- Disco efêmero: nada é guardado em arquivo (por isso o download é entregue na resposta).
- yt-dlp a partir de IPs de datacenter costuma receber "confirme que você não é um robô" no YouTube; o servidor **não** usa cookies nem contorna isso. Fontes como archive.org e conteúdo Creative Commons funcionam melhor.
- `GET /v1/capabilities` informa os motores ativos. Downloads de provedores continuam limitados a `AUTHORIZED_DOMAINS`; a API exige o Bearer token Google.
- Presença e entrega SSE são em memória de **uma** instância (1 worker). Notificações ficam salvas no banco, então nada se perde se reiniciar.

## Testes
`./run_tests.sh` (43 testes: 21 sociais, 22 de mídia). Banco SQLite nos testes; **o caminho PostgreSQL só roda no Render** (mesmo SQL, parâmetros convertidos).

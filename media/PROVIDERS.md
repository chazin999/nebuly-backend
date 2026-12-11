# Provedores de mídia

O container `nebuly-media` executa yt-dlp, gallery-dl, Instaloader, Cobalt e universalDownloader. Os dois serviços Node escutam somente em `127.0.0.1`; chamadas públicas passam pelo backend com o Bearer token Google.

`GET /v1/capabilities` lista os provedores. `POST /v1/providers/{id}/download` recebe `{"url":"https://..."}`. gallery-dl e Instaloader entregam ZIPs temporários; Cobalt transmite o arquivo; universalDownloader devolve a resposta JSON da rota de plataforma.

`AUTHORIZED_DOMAINS` continua exigido para as rotas de download dos provedores. O endereço público configurado no Cobalt só serve para gerar túneis; o backend reescreve esses links para localhost antes de transmiti-los.
